import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth.org import require_company_access
from internal.memory.database import get_db
from internal.memory.repos import (
    get_active_question_run,
    get_company,
    get_latest_question_run,
    get_latest_questions,
)
from internal.perception.live_questions import resolve_live_questions
from internal.perception.question_graph.runner import (
    TRIGGER_GET_MISS,
    TRIGGER_REFRESH,
    enqueue_or_join_run,
)
from schemas.perception import (
    RecommendedQuestionItem,
    RecommendedQuestionsGenerating,
    RecommendedQuestionsResponse,
)

router = APIRouter(prefix="/companies", tags=["questions"])
logger = logging.getLogger(__name__)


def _generating_response(
    company_id: uuid.UUID, *, run_id: uuid.UUID | None, status: str
) -> JSONResponse:
    body = RecommendedQuestionsGenerating(
        company_id=company_id, run_id=run_id, status=status
    )
    return JSONResponse(status_code=202, content=body.model_dump(mode="json"))


async def _run_status_for_cache(
    db: AsyncSession, company_id: uuid.UUID, generated_at: datetime
) -> Literal["idle", "running", "failed"]:
    active = await get_active_question_run(db, company_id)
    if active is not None:
        return "running"
    latest = await get_latest_question_run(db, company_id)
    if latest is None or latest.status != "failed":
        return "idle"
    finished = latest.finished_at or latest.started_at
    if finished >= generated_at:
        return "failed"
    return "idle"


def _merge_signal_ids(
    live_items: list[RecommendedQuestionItem],
    scheduled_signal_ids: list[str],
) -> list[str]:
    merged: list[str] = []
    live_sids = [sid for item in live_items for sid in item.source_signal_ids]
    for sid in [*live_sids, *scheduled_signal_ids]:
        if sid and sid not in merged:
            merged.append(sid)
    return merged


def _merge_live_and_scheduled(
    live_items: list[RecommendedQuestionItem],
    scheduled_raw: list[dict],
    scheduled_signal_ids: list[str],
) -> tuple[list[RecommendedQuestionItem], list[str]]:
    if not live_items:
        return [RecommendedQuestionItem(**q) for q in scheduled_raw], list(scheduled_signal_ids)

    seen_ids = {item.id for item in live_items}
    live_signals = {sid for item in live_items for sid in item.source_signal_ids}
    merged_questions = list(live_items)
    for raw in scheduled_raw:
        item = RecommendedQuestionItem(**raw)
        if item.id in seen_ids or (live_signals and set(item.source_signal_ids) & live_signals):
            continue
        seen_ids.add(item.id)
        merged_questions.append(item)

    return merged_questions, _merge_signal_ids(live_items, scheduled_signal_ids)


@router.get(
    "/{company_id}/recommended-questions",
    response_model=RecommendedQuestionsResponse,
    responses={202: {"model": RecommendedQuestionsGenerating}},
)
async def recommended_questions(
    company_id: Annotated[uuid.UUID, Depends(require_company_access)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RecommendedQuestionsResponse | JSONResponse:
    company = await get_company(db, company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    row = await get_latest_questions(db, company_id)
    if row:
        is_stale = row.expires_at <= datetime.now(UTC)
        # audit-allow(ERR-01): ADR 0078 locks live-question soft-fail to the cached scheduled list
        try:
            live_items = await resolve_live_questions(db, company)
        except Exception:
            logger.warning("live_questions soft-failed for company=%s", company_id, exc_info=True)
            live_items = []
        questions, source_signal_ids = _merge_live_and_scheduled(
            live_items, row.questions, row.source_signal_ids
        )
        # Stale cache still serves (ADR 0018: no surprise-cost auto-run).
        # Landing does not force-run; the scheduler replaces the row.
        return RecommendedQuestionsResponse(
            company_id=company_id,
            questions=questions,
            source_signal_ids=source_signal_ids,
            generated_at=row.generated_at,
            expires_at=row.expires_at,
            is_stale=is_stale,
            run_status=await _run_status_for_cache(db, company_id, row.generated_at),
        )

    # No cache — the GET miss is the fill trigger (ADR 0018). A terminal failed
    # run is surfaced, not auto-retried on every poll (avoids a cost loop); the
    # SPA retry CTA calls POST refresh.
    latest_run = await get_latest_question_run(db, company_id)
    if latest_run is not None and latest_run.status == "failed":
        return _generating_response(company_id, run_id=latest_run.id, status="failed")
    run = await enqueue_or_join_run(db, company_id=company_id, trigger=TRIGGER_GET_MISS)
    await db.commit()
    return _generating_response(
        company_id, run_id=run.id if run else None, status=run.status if run else "running"
    )


@router.post(
    "/{company_id}/recommended-questions/refresh",
    status_code=202,
    response_model=RecommendedQuestionsGenerating,
)
async def refresh_recommended_questions(
    company_id: Annotated[uuid.UUID, Depends(require_company_access)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RecommendedQuestionsGenerating:
    """Force a new run even if the cache is valid. Landing uses this only after a failed empty fill."""
    company = await get_company(db, company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    run = await enqueue_or_join_run(db, company_id=company_id, trigger=TRIGGER_REFRESH)
    await db.commit()
    return RecommendedQuestionsGenerating(
        company_id=company_id,
        run_id=run.id if run else None,
        status=run.status if run else "running",
    )
