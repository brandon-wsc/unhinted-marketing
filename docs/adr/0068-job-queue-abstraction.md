# ADR 0068 — Job queue abstraction: Postgres default + portable high-concurrency seam

- **Status:** Proposed (Slices 1+2 shipped: abstraction + `PostgresJobQueue` + `RedisJobQueue`)
- **Date:** 2026-11-30
- **Supersedes:** —
- **Amends:** [ADR 0039](./0039-postgres-job-queue.md) (adds an explicit queue backend seam above the `jobs` table), [ADR 0065](./0065-shared-state-backends.md) §3 (under `JOB_QUEUE_BACKEND=redis`, Redis holds authoritative **queue dispatch** state — stream entries, the delayed set, dedupe keys, the questions gate; domain records such as `question_runs`/`attachments` remain Postgres-authoritative)
- **Related:** [ADR 0023](./0023-deployment-mode-flag.md) (Deployment Mode), [ADR 0044](./0044-azure-aca-demo.md) (Azure ACA demo), [ADR 0058](./0058-service-wake-hints.md) (wake hints), [ADR 0065](./0065-shared-state-backends.md) (`REDIS_URL` switch), [ADR 0067](./0067-multi-replica-coordination.md) (multi-replica coordination)

## Context

[ADR 0039](./0039-postgres-job-queue.md) intentionally put background jobs in Postgres (`jobs` table + `UPDATE … FOR UPDATE SKIP LOCKED`) to avoid new infrastructure, and [ADR 0058](./0058-service-wake-hints.md) added commit-bound wake hints (`pg_notify` + HTTP `/kick`) so both always-on Postgres and scale-to-zero Neon/ACA deployments work cleanly.

However, callers across the API (`sessions.py`, `attachments.py`), ingest (`document_ingest.py`), perception (`question_graph/runner.py`), `cmd/scheduler`, and `cmd/worker` currently import `enqueue_job`, `claim_next_job`, `finish_job`, `reclaim_stale_jobs`, and `has_live_questions_job` directly from `internal/memory/repos.py` and couple to the `Job` ORM model.

As cloud usage grows toward high concurrency, Postgres should stay an OLTP relational store rather than absorb high-churn queue writes (`UPDATE`/`DELETE` WAL, MVCC bloat, `pg_notify` queue contention, and advisory-lock serialization). At the same time, we explicitly **avoid cloud-vendor lock-in** (no AWS SQS or Azure Service Bus dependencies):

- **Current / On-prem / Scale-to-zero default:** keep `PostgresJobQueue` unchanged.
- **Cloud high concurrency (next slice):** `RedisJobQueue` using **Redis Streams** (`XREADGROUP` + `XPENDING`/`XCLAIM` lease reclaim + `ZSET` delayed queue) over the existing `REDIS_URL` / `redis` dependency ([ADR 0065](./0065-shared-state-backends.md) / [ADR 0067](./0067-multi-replica-coordination.md)).
- **Future disk-backed MQ seam:** keep the interface free of Postgres/Redis specifics so an open-source MQ (e.g. NATS JetStream or RabbitMQ) can be plugged in later without touching callers.

## Decision

### 1. `JobQueue` protocol and `QueuedJob` value object (`internal/jobs/`)

All queue producers and consumers go through `JobQueue` (`get_job_queue()`):

- **`QueuedJob`**: backend-agnostic dataclass carrying `id`, `kind`, `payload`, `attempts`, `max_attempts`, `dedupe_key`, `status`, `error`, and an opaque `backend_ref`.
- **`enqueue(db, *, kind, payload, dedupe_key, run_after, max_attempts)`**:
  - `PostgresJobQueue` writes to `jobs` inside the caller's `AsyncSession` transaction (100% ACID).
  - Future broker backends (`RedisJobQueue` / MQ) bind dispatch to `db`'s `after_commit` hook (clearing on rollback) so rolled-back domain writes never leak jobs.
- **`claims_via_db: bool`** on the backend declares whether `claim_next` / `reclaim_stale` need an `AsyncSession`. `PostgresJobQueue` claims inside the worker's session (the claim commits; handler + `finish_job` run in a second transaction — a mid-handler crash leaves a `running` row for the lease sweep, unchanged from before); broker backends claim **without a session** — an idle worker never touches Postgres, and a session opens only around handler dispatch (all current handlers do domain writes; `ack`/`nack` still receive it for `finish`-equivalent wake marks).
- **`claim_next(db, *, worker_id)`** → `(QueuedJob | None, due_in_seconds | None)`: returns the next runnable job plus an optional due-time hint for wake loops.
- **`ack(db, job)` / `nack(db, job, *, error)`**: mark completion or schedule retry/failure without exposing SQL rows or Redis stream IDs to handlers.
- **`reclaim_stale(db)`**: recovers expired leases (`reclaim_stale_jobs` on Postgres; `XPENDING`+`XCLAIM`+re-`XADD` on Redis Streams — `XCLAIM` alone would park the entry under the reclaimer consumer forever, so each reclaimed payload is re-added as a fresh claimable entry before the stale one is `XACK`+`XDEL`ed; no-op on brokers with native visibility timeouts).
- **`has_live_questions_job(db, *, company_id, exclude_job_id=None)`**: abstracts the cross-process liveness check used by `question_graph/runner.py` (the only kind that needs it — named and typed honestly rather than a generic `kind`/`scope_key` signature that silently narrows).

### 2. Backend selection (`JOB_QUEUE_BACKEND`)

`Settings.job_queue_backend` (`"postgres" | "redis"`, default `"postgres"`) selects the active backend at process start:

- `"postgres"` (default): instantiates `PostgresJobQueue` — zero behavior change for on-prem, local dev, and Neon/ACA demos.
- `"redis"`: `RedisJobQueue` (`internal/jobs/redis.py`) — Redis Streams + `ZSET` delayed queue on plain primitives (no Lua/EVALSHA; works on Redis ≥5.0, Valkey, Dragonfly). Requires `REDIS_URL` to be set.

`RedisJobQueue` semantics, mapped to the Postgres contract:

- **Claim:** `XREADGROUP` consumer group `workers` (PEL = crash-safe at-least-once); `XACK`+`XDEL` on ack so acknowledged entries never accumulate.
- **Delayed delivery:** `ZSET` scored by due timestamp; the mover uses `ZREM` as the atomic per-member claim then `XADD` — concurrent movers cannot double-deliver.
- **Dedupe:** `SET unh:j:dedupe:{key} 1 NX EX 86400` before dispatch — identical `dedupe_key` scopes return `None` on the direct `enqueue(None, …)` path. On the commit-bound path (`db` given) the check happens inside `after_commit` dispatch, so callers always observe a non-`None` `QueuedJob` handle there — the `None` contract is only observable for direct calls.
- **Retry/DLQ:** `nack` re-queues into the `ZSET` with `min(30s * 2^(attempts-1), 1800s)` backoff (the shared `JOB_RETRY_*` constants); at `max_attempts` the entry lands on `unh:j:stream:dlq`. Unparseable stream entries also land on the DLQ (they are `XACK`ed, never silently dropped).
- **Lease reclaim:** `XPENDING idle >= 15min` + `XCLAIM` to the `reclaimer` consumer — `XCLAIM` works on Redis ≥5.0 (`XAUTOCLAIM` needs ≥6.2).
- **Questions cap:** `QUESTION_RUN_MAX_CONCURRENCY` via a `ZSET` gate — members expire at `now + lease`; admission is tentative `ZADD` then `ZCARD <= cap` (a simultaneous-join race makes at least one contender self-release — slots can be wasted, never over-granted); a gate-blocked questions entry is deferred +5s and the claim **keeps draining** so other kinds behind it are not stalled; `cap <= 0` pauses questions claims.
- **Commit-bound enqueue:** producers mark `wake.mark_redis_enqueue` (dispatched in `after_commit`, cleared on rollback) **and** `wake.mark_jobs_changed` (one `pg_notify` + worker `/kick` on commit) — so a rollback never leaks a job and scale-to-zero workers still get kicked. `JobSpec.job_id` is stamped before the mark so the `QueuedJob` returned to the caller carries the id actually serialized at dispatch. **Failure policy (stated, not implied):** post-commit dispatch is at-most-once — the dispatch task retries at 0/1/5s (same backoff as `/kick`), a final failure logs loudly, and a committed-but-undelivered job is the accepted gap until a transactional outbox lands. The producer's dedupe key still holds for 24h, so producer-side retries remain safe to re-issue once the gap is closed.
- **Session-free claims:** `claims_via_db=False` workers `XREADGROUP BLOCK` inside `claim_next` — no `AsyncSession` is opened on an empty tick and reclaim sweeps are DB-free (the re-`XADD` wakes blocked consumers by itself).

### 3. Worker concurrency (`WORKER_CONCURRENCY`)

`cmd.worker serve` spawns `WORKER_CONCURRENCY` parallel drain loops (default 1 — identical cadence to before) for **every** backend — Postgres claims serialize on `FOR UPDATE SKIP LOCKED` + the advisory cap, so parallel loops are safe there too. Each loop has its own wake event; loop 0 uses the bare `worker_id` as its consumer name, loops 1..n-1 use `{worker_id}#{i}`; LISTEN/kick lanes fan out to all loops. Only loop 0 runs the reclaim sweep. This gives per-process parallelism for I/O-bound LLM/embed jobs without multiplying pods.

### 4. Delivery slices

1. **Slice 1 (shipped):** `internal/jobs/` (`JobQueue` protocol, `JobSpec`, `QueuedJob`, `PostgresJobQueue`, `get_job_queue()`), `JOB_QUEUE_BACKEND` setting, and rewiring all API/scheduler/worker/runner/ingest callers. `internal/memory/repos.py` functions remain intact as the `PostgresJobQueue` storage layer.
2. **Slice 2 (shipped):** `RedisJobQueue` + `WORKER_CONCURRENCY` parallel drain loops + commit-bound dispatch hooks in `internal/memory/wake.py`.

## Consequences

- Zero behavior or schema change today (`JOB_QUEUE_BACKEND=postgres` default). One correctness fix lands with it: `enqueue_job` now writes due-immediately `run_after` with `func.now()` (DB clock) instead of `datetime.now(UTC)` (app clock) — app/DB clock skew (e.g. Docker Desktop VM drift) previously made a freshly enqueued job unclaimable inside a transaction whose `transaction_timestamp()` predated the app clock.
- Callers no longer depend on `Job` ORM rows or Postgres `SKIP LOCKED` semantics, unlocking a clean swap to Redis Streams or any open-source MQ without vendor lock-in.
- Existing `tests/api/test_jobs.py` unit tests against `repos` continue to pass unchanged alongside new `JobQueue` contract tests.
