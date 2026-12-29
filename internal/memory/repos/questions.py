import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    and_,
    desc,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    LiveQuestion,
    QuestionNodeStep,
    QuestionRun,
    RecommendedQuestions,
)


async def save_recommended_questions(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    questions: list[dict],
    source_signal_ids: list[str],
    ttl_hours: int = 12,
) -> RecommendedQuestions:
    now = datetime.now(UTC)
    row = RecommendedQuestions(
        company_id=company_id,
        questions=questions,
        source_signal_ids=source_signal_ids,
        generated_at=now,
        expires_at=now + timedelta(hours=ttl_hours),
    )
    db.add(row)
    await db.flush()
    return row

async def get_latest_questions(
    db: AsyncSession, company_id: uuid.UUID
) -> RecommendedQuestions | None:
    return await db.scalar(
        select(RecommendedQuestions)
        .where(RecommendedQuestions.company_id == company_id)
        .order_by(desc(RecommendedQuestions.generated_at))
        .limit(1)
    )

def _append_history_signals(signal_ids: list[str], question: dict[str, Any]) -> None:
    for sid in question.get("source_signal_ids") or []:
        if sid and str(sid) not in signal_ids:
            signal_ids.append(str(sid))

def _question_history_lists(batches: list[Any]) -> dict[str, list[str]]:
    texts: list[str] = []
    signal_ids: list[str] = []
    for batch in batches:
        for q in batch or []:
            if not isinstance(q, dict):
                continue
            text = (q.get("text") or "").strip()
            if text:
                texts.append(text)
            _append_history_signals(signal_ids, q)
    return {"texts": texts, "signal_ids": signal_ids}

async def list_recent_question_history(
    db: AsyncSession, company_id: uuid.UUID, *, days: int, skip_latest: bool = False
) -> dict[str, list[str]]:
    """Recently served question texts + signal ids (text + trend-combo dedupe)."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    result = await db.scalars(
        select(RecommendedQuestions.questions)
        .where(
            RecommendedQuestions.company_id == company_id,
            RecommendedQuestions.generated_at >= cutoff,
        )
        .order_by(desc(RecommendedQuestions.generated_at))
        .limit(20)
    )
    batches = list(result.all())
    if skip_latest and batches:
        batches = batches[1:]
    return _question_history_lists(batches)

def _find_question_in_batches(batches: Sequence[Any], question_id: str) -> dict | None:
    for batch in batches:
        for q in batch or []:
            if isinstance(q, dict) and str(q.get("id") or "") == question_id:
                return q
    return None


async def get_question_item(
    db: AsyncSession, company_id: uuid.UUID, question_id: str
) -> dict | None:
    """Look up one landing-card question in scheduled or active live caches (handoff)."""
    row = await get_latest_questions(db, company_id)
    if row is not None:
        found = _find_question_in_batches([row.questions], question_id)
        if found is not None:
            return found
    live_rows = await db.scalars(
        select(LiveQuestion.questions)
        .where(
            LiveQuestion.company_id == company_id,
            LiveQuestion.expires_at > datetime.now(UTC),
        )
        .order_by(desc(LiveQuestion.created_at))
        .limit(10)
    )
    return _find_question_in_batches(list(live_rows.all()), question_id)

async def create_question_run(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    trigger: str,
) -> QuestionRun:
    run = QuestionRun(company_id=company_id, status="running", trigger=trigger)
    db.add(run)
    await db.flush()
    return run

async def finish_question_run(
    db: AsyncSession,
    run: QuestionRun,
    *,
    status: str,
    quality_flags: list[str] | None = None,
    error: str | None = None,
) -> QuestionRun:
    run.status = status
    run.quality_flags = quality_flags or []
    run.error = error
    run.finished_at = datetime.now(UTC)
    await db.flush()
    return run

async def get_active_question_run(db: AsyncSession, company_id: uuid.UUID) -> QuestionRun | None:
    return await db.scalar(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id, QuestionRun.status == "running")
        .order_by(desc(QuestionRun.started_at))
        .limit(1)
    )

async def get_latest_question_run(db: AsyncSession, company_id: uuid.UUID) -> QuestionRun | None:
    return await db.scalar(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id)
        .order_by(desc(QuestionRun.started_at))
        .limit(1)
    )

async def list_question_runs(
    db: AsyncSession, company_id: uuid.UUID, *, limit: int = 20
) -> list[QuestionRun]:
    result = await db.scalars(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id)
        .order_by(desc(QuestionRun.started_at))
        .limit(limit)
    )
    return list(result.all())

async def save_question_node_step(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    seq: int,
    node: str,
    input: dict,
    output: dict,
) -> QuestionNodeStep:
    step = QuestionNodeStep(run_id=run_id, seq=seq, node=node, input=input, output=output)
    db.add(step)
    await db.flush()
    return step

async def list_question_node_steps(db: AsyncSession, run_id: uuid.UUID) -> list[QuestionNodeStep]:
    result = await db.scalars(
        select(QuestionNodeStep)
        .where(QuestionNodeStep.run_id == run_id)
        .order_by(QuestionNodeStep.seq)
    )
    return list(result.all())


async def get_live_questions_map(
    db: AsyncSession,
    company_id: uuid.UUID,
    keys: Sequence[tuple[str, str]],
    *,
    now: datetime | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    if not keys:
        return {}
    cutoff = now or datetime.now(UTC)
    pairs = [
        and_(LiveQuestion.signal_id == sig_id, LiveQuestion.state_hash == state_hash)
        for sig_id, state_hash in keys
    ]
    result = await db.scalars(
        select(LiveQuestion).where(
            LiveQuestion.company_id == company_id,
            LiveQuestion.expires_at > cutoff,
            or_(*pairs),
        )
    )
    return {
        (row.signal_id, row.state_hash): list(row.questions or [])
        for row in result.all()
    }


async def upsert_live_questions(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    signal_id: str,
    state_hash: str,
    questions: list[dict[str, Any]],
    expires_at: datetime,
) -> LiveQuestion:
    stmt = (
        insert(LiveQuestion)
        .values(
            id=uuid.uuid4(),
            company_id=company_id,
            signal_id=signal_id,
            state_hash=state_hash,
            questions=questions,
            expires_at=expires_at,
        )
        .on_conflict_do_update(
            constraint="uq_live_questions_company_signal_hash",
            set_={
                "questions": questions,
                "expires_at": expires_at,
            },
        )
        .returning(LiveQuestion)
    )
    row = await db.scalar(stmt)
    assert row is not None
    return row
