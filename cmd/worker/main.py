"""Worker CLI + service: job queue serve mode, official/RSS ingest, question
generation, admin grants."""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import uvicorn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth.roles import parse_platform_level
from internal.config import settings
from internal.jobs import JobQueue, QueuedJob, get_job_queue
from internal.llm.keys import ByokEncryptionError, encrypt_key, mask_key
from internal.llm.recorder import drain as drain_llm_records
from internal.memory.database import SessionLocal, open_session
from internal.memory.models import User
from internal.memory.repos import (
    get_company,
    list_top_signals,
    reset_market_signals,
    upsert_social_account,
)
from internal.memory.wake import ListenLane
from internal.perception.official_ingest import (
    ingest_official_breaking,
    ingest_official_calendar,
)
from internal.perception.question_generator import (
    generate_questions_all_companies,
    generate_questions_for_company,
)
from internal.perception.rss_news import ingest_rss_news

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)


# --- serve: job queue service mode (ADR 0039 + 0068) ------------------------

_RECLAIM_INTERVAL_SECONDS = 60
_IDLE_BACKOFF_MAX_SECONDS = 30


class _WakeFanout:
    """``wake.WakeTarget`` shim — ``.set()`` nudges every drain loop's event."""

    def __init__(self, events: list[asyncio.Event]) -> None:
        self._events = events

    def set(self) -> None:
        for ev in self._events:
            ev.set()


async def _job_hot_search(db: AsyncSession, job: QueuedJob) -> None:
    rss = await ingest_rss_news(db)
    logger.info("job %s hot_search: rss=%s", job.id, rss)


async def _job_official_breaking(db: AsyncSession, job: QueuedJob) -> None:
    counts = await ingest_official_breaking(db)
    logger.info("job %s official_breaking: %s", job.id, counts)


async def _job_official_calendar(db: AsyncSession, job: QueuedJob) -> None:
    counts = await ingest_official_calendar(db)
    logger.info("job %s official_calendar: %s", job.id, counts)


async def _job_attachment_ingest(db: AsyncSession, job: QueuedJob) -> None:
    raw = job.payload.get("attachment_id")
    if not raw:
        raise RuntimeError("attachment_ingest job missing payload.attachment_id")
    from internal.memory.document_ingest import run_attachment_ingest

    await run_attachment_ingest(db, attachment_id=uuid.UUID(str(raw)))
    logger.info("job %s attachment_ingest: attachment=%s", job.id, raw)


async def _job_attachment_embed(db: AsyncSession, job: QueuedJob) -> None:
    raw = job.payload.get("attachment_id")
    if not raw:
        raise RuntimeError("attachment_embed job missing payload.attachment_id")
    from internal.memory.document_ingest import run_attachment_embed

    embed_round = int((job.payload or {}).get("embed_round") or 0)
    await run_attachment_embed(db, attachment_id=uuid.UUID(str(raw)), embed_round=embed_round)
    logger.info("job %s attachment_embed: attachment=%s", job.id, raw)


def _parse_job_uuid(raw_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw_id)
    except ValueError:
        return None


async def _job_questions(db: AsyncSession, job: QueuedJob) -> None:
    company_id = job.payload.get("company_id")
    if not company_id:
        raise RuntimeError("questions job missing payload.company_id")
    company = await get_company(db, uuid.UUID(company_id))
    if company is None:
        raise RuntimeError(f"company {company_id} not found")
    result = await generate_questions_for_company(
        db,
        company,
        trigger=job.payload.get("trigger"),
        serving_job_id=_parse_job_uuid(job.id),
    )
    logger.info("job %s questions: company=%s status=%s", job.id, company_id, result["status"])


_JOB_HANDLERS: dict[str, Callable[[AsyncSession, QueuedJob], Awaitable[None]]] = {
    "hot_search": _job_hot_search,
    "official_breaking": _job_official_breaking,
    "official_calendar": _job_official_calendar,
    "questions": _job_questions,
    "attachment_ingest": _job_attachment_ingest,
    "attachment_embed": _job_attachment_embed,
}


async def _commit_wake_hints_best_effort(db: AsyncSession, job: QueuedJob) -> None:
    try:
        await db.commit()
    except Exception:
        logger.warning(
            "job %s (%s) wake-hint commit failed; sweep backstop covers it",
            job.id,
            job.kind,
            exc_info=True,
        )


async def _nack_claimed_job(
    db: AsyncSession, queue: JobQueue, job: QueuedJob, exc: BaseException
) -> None:
    logger.exception("job %s (%s) raised", job.id, job.kind)
    await db.rollback()
    await queue.nack(db, job, error=str(exc))
    if queue.completion_in_db:
        await db.commit()
    else:
        await _commit_wake_hints_best_effort(db, job)


def _log_claimed_failure(job: QueuedJob) -> None:
    if job.status == "failed":
        logger.error("job %s (%s) failed: %s", job.id, job.kind, job.error)
    else:
        logger.warning(
            "job %s (%s) retry %d/%d",
            job.id,
            job.kind,
            job.attempts,
            job.max_attempts,
        )


async def _ack_claimed_job(db: AsyncSession, queue: JobQueue, job: QueuedJob) -> None:
    if queue.completion_in_db:
        await queue.ack(db, job)
        await db.commit()
    else:
        await db.commit()
        await queue.ack(db, job)
        await _commit_wake_hints_best_effort(db, job)
    logger.info("job %s (%s) succeeded", job.id, job.kind)


async def _refresh_worker_snapshots(db: AsyncSession) -> None:
    from internal.instance import config as instance_config
    from internal.media import config as media_config

    await instance_config.refresh_if_stale(db)
    await media_config.refresh_if_stale(db)


async def _dispatch_claimed(db: AsyncSession, job: QueuedJob) -> None:
    queue = get_job_queue()
    handler = _JOB_HANDLERS.get(job.kind)
    try:
        if handler is None:
            raise RuntimeError(f"unknown job kind {job.kind!r}")
        await _refresh_worker_snapshots(db)
        await handler(db, job)
    except BaseException as exc:
        await _nack_claimed_job(db, queue, job, exc)
        if isinstance(exc, asyncio.CancelledError):
            # Shutdown/cancel mid-job — back to pending, no lease left behind.
            raise
        _log_claimed_failure(job)
    else:
        await _ack_claimed_job(db, queue, job)


async def _claim_and_run(worker_id: str) -> tuple[bool, float | None]:
    """One drain tick: claim → dispatch → ack/nack (ADR 0039 + 0068 semantics).

    Returns ``(ran, seconds_until_next_due)``. The due-time hint is computed
    on the DB clock reusing the claim's session, so arming the timer costs
    no extra query. It covers deferred jobs that carry no wake hint
    (``finish_job`` retries are UPDATEs — ADR 0058 §8).
    """
    queue = get_job_queue()
    if queue.claims_via_db:
        # Postgres claim owns the session — claim, dispatch and ack share it.
        async with open_session() as db:
            job, due_in = await queue.claim_next(db, worker_id=worker_id)
            if job is None:
                await db.commit()
                return False, due_in
            await db.commit()
            logger.info(
                "claimed job %s kind=%s attempt %d/%d",
                job.id,
                job.kind,
                job.attempts,
                job.max_attempts,
            )
            await _dispatch_claimed(db, job)
            return True, None
    # Broker backends claim without a session — an idle worker never touches
    # the DB; a session opens only around handler dispatch + ack/nack.
    job, due_in = await queue.claim_next(None, worker_id=worker_id)
    if job is None:
        return False, due_in
    logger.info(
        "claimed job %s kind=%s attempt %d/%d",
        job.id,
        job.kind,
        job.attempts,
        job.max_attempts,
    )
    async with open_session() as db:
        await _dispatch_claimed(db, job)
    return True, None


async def _reclaim_sweep() -> None:
    try:
        queue = get_job_queue()
        if queue.claims_via_db:
            async with open_session() as db:
                reclaimed = await queue.reclaim_stale(db)
                await db.commit()
        else:
            reclaimed = await queue.reclaim_stale(None)
        if reclaimed:
            logger.info("reclaimed %d stale job(s)", reclaimed)
    except Exception:
        logger.exception("reclaim sweep failed")


def _lane_delay(due_in: float | None, sweep_seconds: int) -> float:
    if due_in is None:
        return float(sweep_seconds)
    return min(max(due_in, 1.0), float(sweep_seconds))


async def _run_sweep(
    *,
    maintain_lane: Callable[[], Awaitable[None]] | None,
    allow_reclaim: bool,
    lane_active: Callable[[], bool],
    last_reclaim: float,
) -> float:
    if maintain_lane is not None:
        await maintain_lane()
    if allow_reclaim and (
        lane_active() or time.monotonic() - last_reclaim >= _RECLAIM_INTERVAL_SECONDS
    ):
        last_reclaim = time.monotonic()
        await _reclaim_sweep()
    return last_reclaim


class _LaneMaintainer:
    def __init__(self, lane: ListenLane | None) -> None:
        self.lane = lane
        self.last_maintain = 0.0
        self.lock = asyncio.Lock()

    async def __call__(self) -> None:
        if self.lane is None:
            return
        if self.lane.alive or time.monotonic() - self.last_maintain >= _RECLAIM_INTERVAL_SECONDS:
            async with self.lock:
                if self.lane.alive or time.monotonic() - self.last_maintain >= _RECLAIM_INTERVAL_SECONDS:
                    self.last_maintain = time.monotonic()
                    await self.lane.maintain()


async def _start_listen_lane(wake_evs: list[asyncio.Event]) -> ListenLane | None:
    from internal.memory import wake as wake_lib

    if not settings.worker_listen_enabled:
        return None
    lane = wake_lib.ListenLane(
        wake_lib.database_url_to_dsn(settings.database_url),
        _WakeFanout(wake_evs),
    )
    await lane.start()
    return lane


async def _start_kick(
    wake_all: Callable[[], None],
) -> tuple[uvicorn.Server | None, asyncio.Task | None]:
    from internal.memory import wake as wake_lib

    if not settings.kick_port:
        return None, None
    return await wake_lib.serve_kick(settings.kick_port, wake_all)


async def _stop_worker_sidecars(
    lane: ListenLane | None,
    kick_server: uvicorn.Server | None,
    kick_task: asyncio.Task | None,
) -> None:
    if lane is not None:
        await lane.stop()
    if kick_server is not None:
        kick_server.should_exit = True
        if kick_task is not None:
            # audit-allow(ERR-01): sidecar kick task cancellation during shutdown is expected
            with contextlib.suppress(Exception):
                await kick_task


async def _claim_or_idle(
    claim: Callable[[str], Awaitable[tuple[bool, float | None]]],
    worker_id: str,
) -> tuple[bool, float | None]:
    try:
        ran, due_in = await claim(worker_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("worker tick failed")
        return False, None
    else:
        return ran, due_in


def _idle_drain_delay(
    lane_active: Callable[[], bool],
    due_in: float | None,
    sweep_seconds: int,
    idle_streak: int,
) -> tuple[float, int]:
    if lane_active():
        return _lane_delay(due_in, sweep_seconds), idle_streak
    idle_streak += 1
    delay = min(
        settings.worker_poll_seconds * 2 ** min(idle_streak - 1, 3),
        _IDLE_BACKOFF_MAX_SECONDS,
    )
    return delay, idle_streak


async def _wait_drain_idle(
    stop: asyncio.Event,
    wake_ev: asyncio.Event,
    delay: float,
    wait_for_trigger: Callable[[asyncio.Event, asyncio.Event, float], Awaitable[str]],
    *,
    lane_active: Callable[[], bool],
    hint_gap_seconds: float,
    last_reclaim: float,
    last_claim_at: float,
    maintain_lane: Callable[[], Awaitable[None]] | None,
    allow_reclaim: bool,
) -> tuple[bool, float, float]:
    reason = await wait_for_trigger(stop, wake_ev, delay)
    if reason == "stop":
        return True, last_reclaim, last_claim_at
    if reason == "sweep":
        last_reclaim = await _run_sweep(
            maintain_lane=maintain_lane,
            allow_reclaim=allow_reclaim,
            lane_active=lane_active,
            last_reclaim=last_reclaim,
        )
    elif lane_active():
        gap = hint_gap_seconds - (time.monotonic() - last_claim_at)
        if gap > 0:
            await asyncio.sleep(gap)
    return False, last_reclaim, time.monotonic()


async def _drain_loop(
    worker_id: str,
    stop: asyncio.Event,
    wake_ev: asyncio.Event,
    *,
    lane_active: Callable[[], bool],
    maintain_lane: Callable[[], Awaitable[None]] | None = None,
    claim: Callable[[str], Awaitable[tuple[bool, float | None]]] | None = None,
    hint_gap_seconds: float = 1.0,
    allow_reclaim: bool = True,
) -> None:
    """Wake-driven drain (ADR 0058): wake = NOTIFY | kick | due timer | sweep.

    With no lane wired this is exactly the old cadence — ``worker_poll_seconds``
    backoff to 30s with a 60s reclaim. Under ``WORKER_CONCURRENCY`` only the
    first loop owns the reclaim sweep (``allow_reclaim``); the rest drain.
    """
    from internal.memory import wake as wake_lib

    claim = claim or _claim_and_run
    sweep_seconds = settings.worker_sweep_seconds
    last_reclaim = 0.0
    idle_streak = 0
    last_claim_at = 0.0
    while not stop.is_set():
        # Fallback mode keeps the old 60s reclaim cadence — including during
        # busy drains (loop-top check, same as before).
        if allow_reclaim and not lane_active() and (
            time.monotonic() - last_reclaim >= _RECLAIM_INTERVAL_SECONDS
        ):
            last_reclaim = time.monotonic()
            await _reclaim_sweep()

        # Lost-wakeup rule: clear BEFORE each claim attempt — a hint that
        # lands mid-claim must trigger one more pass.
        wake_ev.clear()
        ran, due_in = await _claim_or_idle(claim, worker_id)
        if ran:
            idle_streak = 0
            continue

        delay, idle_streak = _idle_drain_delay(
            lane_active, due_in, sweep_seconds, idle_streak
        )
        stopped, last_reclaim, last_claim_at = await _wait_drain_idle(
            stop,
            wake_ev,
            delay,
            wake_lib.wait_for_trigger,
            lane_active=lane_active,
            hint_gap_seconds=hint_gap_seconds,
            last_reclaim=last_reclaim,
            last_claim_at=last_claim_at,
            maintain_lane=maintain_lane,
            allow_reclaim=allow_reclaim,
        )
        if stopped:
            break


async def _cmd_serve() -> int:
    """Long-running queue consumer (ADR 0039 claim semantics + ADR 0058 hints).

    SIGTERM/SIGINT stop claiming new work; the in-flight job finishes first,
    then the loop exits 0. A hard kill leaves a ``running`` lease that the
    reclaim sweep returns to ``pending`` after 15 minutes.
    """
    stop = asyncio.Event()
    wake_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    concurrency = max(1, settings.worker_concurrency)
    # Each drain loop gets its own wake event; lanes fan out to all of them.
    wake_evs = [wake_ev] + [asyncio.Event() for _ in range(concurrency - 1)]

    def wake_all() -> None:
        for ev in wake_evs:
            ev.set()

    lane = await _start_listen_lane(wake_evs)
    kick_server, kick_task = await _start_kick(wake_all)

    logger.info(
        "Worker %s started (poll %ss, reclaim every %ss; concurrency=%s listen=%s kick=%s sweep=%ss)",
        worker_id,
        settings.worker_poll_seconds,
        _RECLAIM_INTERVAL_SECONDS,
        concurrency,
        lane.alive if lane else "disabled",
        settings.kick_port or "disabled",
        settings.worker_sweep_seconds,
    )
    # Warm the FastEmbed singleton up front — otherwise the first
    # attachment_ingest sees a cold model and lands ready_lexical, waiting
    # on the embed reschedule loop for no reason.
    from internal.memory.embeddings import start_product_embedder_warmup

    start_product_embedder_warmup()

    def lane_active() -> bool:
        return kick_server is not None or (lane is not None and lane.alive)

    maintain_lane = _LaneMaintainer(lane)

    try:
        loops = [
            asyncio.create_task(
                _drain_loop(
                    worker_id if i == 0 else f"{worker_id}#{i}",
                    stop,
                    ev,
                    lane_active=lane_active,
                    maintain_lane=maintain_lane,
                    allow_reclaim=(i == 0),
                )
            )
            for i, ev in enumerate(wake_evs)
        ]
        await asyncio.gather(*loops)
    finally:
        await _stop_worker_sidecars(lane, kick_server, kick_task)

    await drain_llm_records()
    logger.info("Worker %s stopped", worker_id)
    return 0


async def _cmd_hot_search() -> int:
    async with SessionLocal() as db:
        rss = await ingest_rss_news(db)
    print(json.dumps({"rss": rss}, indent=2))
    errors = rss.get("errors", 0)
    ingested = sum(v for k, v in rss.items() if k not in {"errors", "blocked"})
    return 0 if errors == 0 or ingested else 1


async def _cmd_official_breaking() -> int:
    async with SessionLocal() as db:
        counts = await ingest_official_breaking(db)
    print(json.dumps(counts, indent=2))
    return 0 if counts.get("errors", 0) == 0 else 1


async def _cmd_official_calendar() -> int:
    async with SessionLocal() as db:
        counts = await ingest_official_calendar(db)
    print(json.dumps(counts, indent=2))
    return 0 if counts.get("errors", 0) == 0 else 1


async def _cmd_questions(force: bool, company_id: str | None) -> int:
    async with SessionLocal() as db:
        if company_id:
            company = await get_company(db, uuid.UUID(company_id))
            if not company:
                logger.error("Company not found: %s", company_id)
                return 1
            result = await generate_questions_for_company(db, company, force=force)
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            results = await generate_questions_all_companies(db, force=force)
            print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


async def _cmd_signals(limit: int) -> int:
    async with SessionLocal() as db:
        rows = await list_top_signals(db, limit=limit, region="HK")
    if not rows:
        print("No HK signals found. Run: python -m cmd.worker hot-search")
        return 1
    for i, s in enumerate(rows, 1):
        rank = (s.metrics or {}).get("rank")
        rank_str = f" #{rank}" if rank else ""
        print(f"{i:2}. [{s.source}]{rank_str} {s.title}")
        if s.excerpt:
            print(f"    {s.excerpt[:120]}")
    return 0


async def _cmd_all(force: bool) -> int:
    await _cmd_official_breaking()
    await _cmd_official_calendar()
    rc = await _cmd_hot_search()
    if rc != 0:
        logger.warning("hot-search had errors; continuing")
    await _cmd_questions(force=force, company_id=None)
    return 0


async def _cmd_reset_signals(reingest: bool) -> int:
    async with SessionLocal() as db:
        counts = await reset_market_signals(db)
    print(json.dumps({"deleted": counts}, indent=2))
    if not reingest:
        return 0
    logger.info("Re-ingesting HK official & RSS signal pipeline")
    await _cmd_official_breaking()
    await _cmd_official_calendar()
    rc = await _cmd_hot_search()
    if rc != 0:
        logger.warning("hot-search had errors during reingest")
    await _cmd_questions(force=True, company_id=None)
    return rc


async def _cmd_set_platform_role(email: str, level: str) -> int:
    """Grant a platform privilege level (ADR 0005) — the only admin bootstrap path."""
    try:
        lvl = parse_platform_level(level)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.email == email.strip().lower()))
        if not user:
            logger.error("User not found: %s", email)
            return 1
        before = user.platform_level
        user.platform_level = int(lvl)
        await db.commit()
    print(
        json.dumps(
            {
                "email": email.strip().lower(),
                "platform_level": {"from": before, "to": int(lvl), "name": lvl.name},
            },
            indent=2,
        )
    )
    return 0


def _parse_expires_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp


async def _cmd_connect_social_account(
    *,
    company_id: str,
    ig_user_id: str,
    token: str,
    expires_at: str | None,
    platform: str,
) -> int:
    """Store an org Instagram token for Confirm (ADR 0022). Never prints the raw token."""
    platform = (platform or "instagram").strip().lower()
    if platform != "instagram":
        logger.error("Unsupported platform %r (only instagram)", platform)
        return 2
    try:
        cid = uuid.UUID(company_id)
    except ValueError:
        logger.error("Invalid company UUID: %s", company_id)
        return 2
    try:
        expires = _parse_expires_at(expires_at)
    except ValueError:
        logger.error("Invalid --expires-at (use ISO-8601)")
        return 2
    try:
        encrypted = encrypt_key(token)
    except (ByokEncryptionError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    last4 = mask_key(token)
    async with SessionLocal() as db:
        company = await get_company(db, cid)
        if not company:
            logger.error("Company not found: %s", company_id)
            return 1
        row = await upsert_social_account(
            db,
            company_id=cid,
            platform=platform,
            ig_user_id=ig_user_id.strip(),
            access_token_encrypted=encrypted,
            token_last4=last4,
            expires_at=expires,
            created_by=None,
        )
        await db.commit()
        payload = {
            "id": str(row.id),
            "company_id": str(cid),
            "platform": platform,
            "ig_user_id": ig_user_id.strip(),
            "token_last4": last4,
            "expires_at": expires.isoformat() if expires else None,
        }
    print(json.dumps(payload, indent=2))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Unhinted workers")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run the job-queue worker service (ADR 0039)")
    sub.add_parser("hot-search", help="Ingest HK RSS news (brand-safety gated)")
    sub.add_parser("official-breaking", help="Ingest HKO + TD official breaking signals")
    sub.add_parser("official-calendar", help="Ingest 1823 holidays + lunar/western festivals")
    q = sub.add_parser("questions", help="Generate recommended questions (12h cache)")
    q.add_argument("--force", action="store_true", help="Ignore cache TTL")
    q.add_argument("--company-id", help="Single company UUID")
    s = sub.add_parser("signals", help="Print top HK signals (CLI)")
    s.add_argument("--limit", type=int, default=20)
    a = sub.add_parser("all", help="Run official ingest + RSS + questions")
    a.add_argument("--force", action="store_true")
    rs = sub.add_parser(
        "reset-signals",
        help="Wipe all market signal data (keeps auth, companies, personas)",
    )
    rs.add_argument(
        "--reingest",
        action="store_true",
        help="After reset, run official ingest + RSS + questions --force",
    )
    pr = sub.add_parser("set-platform-role", help="Set a user's platform level (ADR 0005)")
    pr.add_argument("--email", required=True, help="Account email")
    pr.add_argument(
        "--level",
        required=True,
        help="Rung name (member / admin / superadmin) or number (3 / 6 / 9)",
    )
    cs = sub.add_parser(
        "connect-social-account",
        help="Store an org Instagram token for Confirm (ADR 0022)",
    )
    cs.add_argument("--company", required=True, help="Company UUID")
    cs.add_argument("--ig-user-id", required=True, help="Instagram professional account id")
    cs.add_argument("--token", required=True, help="Long-lived Graph access token")
    cs.add_argument("--expires-at", help="ISO-8601 expiry (optional)")
    cs.add_argument("--platform", default="instagram")

    args = parser.parse_args()
    commands = {
        "serve": lambda: _cmd_serve(),
        "hot-search": lambda: _cmd_hot_search(),
        "official-breaking": lambda: _cmd_official_breaking(),
        "official-calendar": lambda: _cmd_official_calendar(),
        "questions": lambda: _cmd_questions(args.force, getattr(args, "company_id", None)),
        "signals": lambda: _cmd_signals(args.limit),
        "all": lambda: _cmd_all(args.force),
        "reset-signals": lambda: _cmd_reset_signals(getattr(args, "reingest", False)),
        "set-platform-role": lambda: _cmd_set_platform_role(args.email, args.level),
        "connect-social-account": lambda: _cmd_connect_social_account(
            company_id=args.company,
            ig_user_id=args.ig_user_id,
            token=args.token,
            expires_at=getattr(args, "expires_at", None),
            platform=args.platform,
        ),
    }

    async def _run() -> int:
        rc = await commands[args.command]()
        # Flush pending LLM call records before the loop closes (ADR 0005).
        await drain_llm_records()
        return rc

    rc = asyncio.run(_run())
    sys.exit(rc)


if __name__ == "__main__":
    main()
