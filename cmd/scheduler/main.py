"""Periodic scheduler: enqueues pipeline jobs onto the Postgres queue (ADR 0039).

The scheduler no longer runs pipelines itself — each tick inserts deduped rows
into ``jobs`` and a ``cmd.worker serve`` process claims them.
"""

import argparse
import asyncio
import contextlib
import hashlib
import logging
import signal
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from internal.config import settings
from internal.instance.config import InstanceSnapshot, load_snapshot
from internal.jobs import JobSpec, get_job_queue
from internal.memory.database import open_session
from internal.memory.repos import list_companies

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

_stop = False
_stop_event: asyncio.Event | None = None


@dataclass
class _ElapsedTimers:
    hot: int
    breaking: int
    calendar: int
    questions: int


@dataclass
class _FiredTimers:
    hot: float
    breaking: float
    calendar: float
    questions: float


def _handle_sigterm(*_args) -> None:
    global _stop
    _stop = True
    if _stop_event is not None:
        _stop_event.set()


def _tick_bucket(interval_seconds: int) -> str:
    """Dedupe scope per tick window — a restart mid-window cannot double-enqueue."""
    return str(int(time.time() // interval_seconds))


async def _enqueue_single_kind(kind: str, interval_seconds: int) -> None:
    bucket = _tick_bucket(interval_seconds)
    queue = get_job_queue()
    async with open_session() as db:
        job = await queue.enqueue(db, JobSpec(kind=kind, dedupe_key=f"{kind}:{bucket}"))
        if job is not None:
            logger.info("enqueued %s job %s (bucket %s)", kind, job.id, bucket)
        await db.commit()


async def _enqueue_hot_search_cycle(snap: InstanceSnapshot) -> None:
    """Hot tick: one brand-safety-gated RSS ingest job per interval bucket."""
    await _enqueue_single_kind("hot_search", snap.scheduler_hot_search_interval_minutes * 60)


async def _enqueue_official_breaking_cycle() -> None:
    await _enqueue_single_kind(
        "official_breaking", settings.scheduler_official_breaking_interval_minutes * 60
    )


async def _enqueue_official_calendar_cycle() -> None:
    await _enqueue_single_kind(
        "official_calendar", settings.scheduler_official_calendar_interval_hours * 3600
    )


def _company_jitter_seconds(company_id) -> int:
    """Stable per-company stagger so the 12h tick does not fire all runs at once."""
    digest = hashlib.sha256(f"question-jitter:{company_id}".encode()).hexdigest()
    return int(digest, 16) % 1800


async def _enqueue_questions_cycle(snap: InstanceSnapshot, force: bool = False) -> None:
    """Questions tick: one job per company; the jitter becomes ``run_after``."""
    bucket = _tick_bucket(snap.scheduler_questions_interval_hours * 3600)
    now = datetime.now(UTC)
    queue = get_job_queue()
    async with open_session() as db:
        companies = await list_companies(db)
        queued = 0
        for company in companies:
            jitter = 0 if force else _company_jitter_seconds(company.id)
            job = await queue.enqueue(
                db,
                JobSpec(
                    kind="questions",
                    payload={"company_id": str(company.id)},
                    dedupe_key=f"questions:{company.id}:{bucket}",
                    run_after=now + timedelta(seconds=jitter),
                ),
            )
            if job is not None:
                queued += 1
        await db.commit()
    logger.info("questions: enqueued %d/%d jobs (bucket %s)", queued, len(companies), bucket)


async def _current_snapshot() -> InstanceSnapshot:
    """ADR 0050 — re-read instance settings each tick so portal edits apply
    within ~1 minute without a scheduler restart."""
    async with open_session() as db:
        return await load_snapshot(db)


async def _reload_snapshot_safe(snap: InstanceSnapshot) -> InstanceSnapshot:
    try:
        return await _current_snapshot()
    except Exception:
        # audit-allow(ERR-01): scheduler daemon keeps last known snapshot across transient DB errors
        logger.exception("instance snapshot reload failed; keeping last values")
        return snap


async def _run_enqueue_safe(name: str, coro) -> None:
    try:
        await coro
    except Exception:
        # audit-allow(ERR-03): isolate per-track enqueue errors so other scheduler tracks keep running
        logger.exception("%s enqueue failed", name)


async def _poll_scheduler_tick(snap: InstanceSnapshot, timers: _ElapsedTimers) -> InstanceSnapshot:
    snap = await _reload_snapshot_safe(snap)
    if timers.breaking >= settings.scheduler_official_breaking_interval_minutes * 60:
        timers.breaking = 0
        await _run_enqueue_safe("official-breaking", _enqueue_official_breaking_cycle())
    if timers.calendar >= settings.scheduler_official_calendar_interval_hours * 3600:
        timers.calendar = 0
        await _run_enqueue_safe("official-calendar", _enqueue_official_calendar_cycle())
    if (
        snap.scheduler_hot_search_enabled
        and timers.hot >= snap.scheduler_hot_search_interval_minutes * 60
    ):
        timers.hot = 0
        await _run_enqueue_safe("hot-search", _enqueue_hot_search_cycle(snap))
    if timers.questions >= snap.scheduler_questions_interval_hours * 3600:
        timers.questions = 0
        await _run_enqueue_safe("questions", _enqueue_questions_cycle(snap))
    return snap


async def _run_polling(snap: InstanceSnapshot) -> None:
    """Legacy cadence — 60s loop with a snapshot reload per tick (ADR 0050)."""
    timers = _ElapsedTimers(
        hot=snap.scheduler_hot_search_interval_minutes * 60,
        breaking=settings.scheduler_official_breaking_interval_minutes * 60,
        calendar=settings.scheduler_official_calendar_interval_hours * 3600,
        questions=snap.scheduler_questions_interval_hours * 3600,
    )
    while not _stop:
        await asyncio.sleep(60)
        timers.hot += 60
        timers.breaking += 60
        timers.calendar += 60
        timers.questions += 60
        snap = await _poll_scheduler_tick(snap, timers)


def _quiet_due_delay(snap: InstanceSnapshot, fired: _FiredTimers) -> float:
    due_in = [
        fired.breaking + settings.scheduler_official_breaking_interval_minutes * 60,
        fired.calendar + settings.scheduler_official_calendar_interval_hours * 3600,
        fired.questions + snap.scheduler_questions_interval_hours * 3600,
    ]
    if snap.scheduler_hot_search_enabled:
        due_in.append(fired.hot + snap.scheduler_hot_search_interval_minutes * 60)
    return max(1.0, min(due_in) - time.monotonic())


async def _quiet_fire_due(snap: InstanceSnapshot, fired: _FiredTimers) -> InstanceSnapshot:
    snap = await _reload_snapshot_safe(snap)
    now = time.monotonic()
    if now >= fired.breaking + settings.scheduler_official_breaking_interval_minutes * 60:
        fired.breaking = now
        await _run_enqueue_safe("official-breaking", _enqueue_official_breaking_cycle())
    if now >= fired.calendar + settings.scheduler_official_calendar_interval_hours * 3600:
        fired.calendar = now
        await _run_enqueue_safe("official-calendar", _enqueue_official_calendar_cycle())
    if snap.scheduler_hot_search_enabled and now >= (
        fired.hot + snap.scheduler_hot_search_interval_minutes * 60
    ):
        fired.hot = now
        await _run_enqueue_safe("hot-search", _enqueue_hot_search_cycle(snap))
    if now >= fired.questions + snap.scheduler_questions_interval_hours * 3600:
        fired.questions = now
        await _run_enqueue_safe("questions", _enqueue_questions_cycle(snap))
    return snap


async def _run_quiet(snap: InstanceSnapshot, stop_event: asyncio.Event, kick_port: int) -> None:
    """ADR 0058 §9 — resident but silent: sleep until a tick is due or a kick
    arrives; reload the snapshot on every wake so portal edits keep ADR 0050's
    ~1-minute apply without a 60s DB read."""
    from internal.memory import wake as wake_lib

    kick_ev = asyncio.Event()
    server, task = await wake_lib.serve_kick(kick_port, kick_ev.set)
    logger.info("Scheduler quiet mode (kick port %s)", kick_port)
    try:
        now = time.monotonic()
        fired = _FiredTimers(hot=now, breaking=now, calendar=now, questions=now)
        while not _stop:
            delay = _quiet_due_delay(snap, fired)
            reason = await wake_lib.wait_for_trigger(stop_event, kick_ev, delay)
            if reason == "stop":
                break
            snap = await _quiet_fire_due(snap, fired)
    finally:
        server.should_exit = True
        # audit-allow(ERR-01): quiet-mode kick server task cancellation on shutdown is expected
        with contextlib.suppress(Exception):
            await task
    logger.info("Scheduler stopped")


async def run_scheduler(*, once: bool = False) -> None:
    global _stop_event
    signal.signal(signal.SIGINT, _handle_sigterm)
    signal.signal(signal.SIGTERM, _handle_sigterm)

    snap = await _current_snapshot()

    if once:
        await _enqueue_official_breaking_cycle()
        await _enqueue_official_calendar_cycle()
        await _enqueue_hot_search_cycle(snap)
        await _enqueue_questions_cycle(snap, force=True)
        return

    logger.info(
        "Scheduler started (breaking every %sm, calendar every %sh, rss every %sm, questions every %sh)",
        settings.scheduler_official_breaking_interval_minutes,
        settings.scheduler_official_calendar_interval_hours,
        snap.scheduler_hot_search_interval_minutes,
        snap.scheduler_questions_interval_hours,
    )

    if settings.kick_port:
        stop_event = asyncio.Event()
        _stop_event = stop_event
        await _run_quiet(snap, stop_event, settings.kick_port)
    else:
        await _run_polling(snap)

    logger.info("Scheduler stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description="Unhinted scheduler")
    parser.add_argument("--once", action="store_true", help="Enqueue one cycle and exit")
    args = parser.parse_args()
    asyncio.run(run_scheduler(once=args.once))


if __name__ == "__main__":
    main()
