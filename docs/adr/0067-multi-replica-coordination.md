# ADR 0067 — Multi-replica coordination: Postgres session leases and Redis pub/sub event bus

- **Status:** Accepted (all slices shipped)
- **Date:** 2026-11-28
- **Supersedes:** —
- **Amends:** — (completes the multi-replica follow-ups named in [ADR 0065](./0065-shared-state-backends.md) and [ADR 0066](./0066-short-lived-db-transactions.md); §4 also supersedes the "global semaphore" mention in [ADR 0018](./0018-recommended-questions-worker-graph.md) §2)
- **Related:** [ADR 0002](./0002-rest-source-of-truth-sse-enhancement.md) (REST SSOT; SSE enhancement), [ADR 0004](./0004-stop-discard-and-image-resume.md) (Stop discard lifecycle), [ADR 0023](./0023-deployment-mode-flag.md) (Deployment Mode), [ADR 0027](./0027-docker-deploy-packages.md) (all-in-one on-prem compose), [ADR 0035](./0035-queue-then-interrupt.md) (Stop interrupt mode), [ADR 0039](./0039-postgres-job-queue.md) (Postgres job queue), [ADR 0051](./0051-remote-mcp-server.md) (MCP per-grant concurrency), [ADR 0065](./0065-shared-state-backends.md) (Redis non-authoritative boundary), [ADR 0066](./0066-short-lived-db-transactions.md) (short-lived DB transactions)

## Context

After ADR 0065 (shared rate limits and TTL caches behind `REDIS_URL`) and ADR 0066 (short-lived DB transactions), four pieces of state remain process-local and prevent running more than one API or worker process safely:

1. **`session_turn_registry`** (`internal/session/turn_registry.py`) — busy guard, `Image Operation` mutex, `DELETE /sessions` guard (`try_close`), and Stop cancel target live in memory.
2. **`SessionEventBus`** (`internal/session/events.py`) — SSE fan-out only reaches tabs connected to the same API replica running the turn.
3. **MCP `_pending_turns` + `GRANT_MAX_CONCURRENT`** (`internal/mcp/tools.py`) — per-process map covering the `create_task` → `begin()` gap, multi-turn `auto=true` runs, and the 3-concurrent-draft grant cap.
4. **`question_run_max_concurrency`** (`internal/perception/question_graph/runner.py`) — per-process `asyncio.Semaphore`; scaling workers multiplies LLM concurrency.

Separately, **Deployment Mode** (`onprem` vs `cloud`, ADR 0023) and **Scale Topology** (1 API replica vs N replicas) are orthogonal: most self-hosted installs run a single async API process on Postgres alone (already high-concurrency for I/O-bound LLM workloads after ADR 0066), while high-concurrency on-prem installs and cloud deployments scale out to N API replicas using the same code path.

## Decision

### 1. Two-tier scaling model switched by `REDIS_URL`

- **`REDIS_URL` unset** → single API replica (Postgres-only, in-process compatibility backends; preserves ADR 0027's zero-dependency on-prem default).
- **`REDIS_URL` set** → multi-replica API (same code path for cloud and high-concurrency on-prem).
- **Startup fail-fast guard:** `create_app()` refuses to boot (`RuntimeError`) when `UVICORN_WORKERS > 1` or `WEB_CONCURRENCY > 1` and `REDIS_URL` is unset, preventing silent split-brain SSE and `limit × N` rate limits.
- **Compose opt-in:** `deploy/docker-compose.yml` and `deploy/docker-compose.external-db.yml` pass `REDIS_URL` through and include an optional `redis` sidecar under `profiles: ["redis"]` (off by default).

We explicitly do **not** ship a third "Postgres-only multi-replica SSE" backend: `pg_notify` has a hard 8 KB payload limit (broken by large `preview.updated` payloads), high-frequency `message.delta` chunks would load Postgres, and PgBouncer/Neon transaction poolers are incompatible with `LISTEN` (ADR 0058).

### 2. Authoritative execution ownership lives in Postgres (`Session Lease`)

Keeping ADR 0065 §3 ("Redis holds non-authoritative state only"), all authoritative mutual exclusion lives in a Postgres `session_leases` table — one active lease per session across every deployment tier:

- **Unified operation kinds:** `Turn` (`message` / `resume_image` / `choose_angle`), `Image Operation` (`image_op`), `MCP Run` (`mcp_run`), and `Deleting` (`deleting`).
- **Heartbeat + TTL:** active leases carry a 45 s TTL renewed every ~15 s while the operation runs. An expired lease (`expires_at < now()`) is treated as dead and can be atomically overwritten/reclaimed by subsequent requests; combined with ADR 0066 (Tx1 commits `user_msg`, Tx3 flips parked flags), a crashed replica leaves the session in a consistent idle/parked state.
- **Cross-replica `Stop` preserves the synchronous REST contract (ADR 0004 / 0035):** Tx1 persists the discard/restore compensation anchor (`pre_state`, `message_ids`, `parked_restore`, `pre_mode`, `accepted_revision`) on the lease. When `POST /stop` lands on Replica B while Replica A holds the lease, Replica B stamps `cancel_requested_at` + `cancel_mode` in Postgres, publishes a wakeup signal over `EventTransport` (`cancel:{session_id}` channel), releases its DB connection, and waits for Replica A to compensate and release the lease before returning `{status: "cancelled", preview, ...}`. If Replica A is dead or times out, Replica B executes compensation from the persisted anchor.
  - `image_op` / `deleting` leases are never cancel targets — `POST /stop` answers 409 busy regardless of which replica owns them (ADR 0066).
  - A lease already expired when `stop` lands is reaped, not compensated — ADR 0066 Tx1/Tx3 crash semantics already left `user_msg` and parked flags consistent, so the request follows the ordinary idle/parked path.
  - The waiter takes over at the first of: lease release, `expires_at <= now()` (owner missed a heartbeat), or the 60 s hard cap — takeover atomically deletes the row and runs the persisted anchor.
  - **Tx3 `lease_id` fencing:** `persist_after_invoke` verifies the op's `lease_id` still owns the row (and is un-cancelled) before committing — a zombie owner can never overwrite takeover-compensated state.
- **`MCP Run` owns a single `Session Lease`:** MCP tools acquire a `Session Lease` (with `grant_id`) before returning `TurnStarted` and reuse it across `auto=true` sub-turns — inner turns borrow the outer lease (`inner` ops update and clear the row's compensation anchor rather than inserting a new row), eliminating `_pending_turns` and the `create_task` → `begin()` race. `GRANT_MAX_CONCURRENT` is enforced atomically: `start_post_draft` takes a per-grant `pg_advisory_xact_lock` and counts active `grant_id` leases in the same short transaction that creates the session + lease, so concurrent starts cannot race or orphan sessions. `cancel_post_draft` cancels both the outer auto-driver and the active inner turn via the same lease cancel path, then discards a re-parked draft in a second pass (the MCP two-step contract; Web `POST /stop` stays single-step).
- **Graceful shutdown:** API lifespan `finally` cancels local in-flight tasks within a bounded grace window and releases leases owned by the shutting-down replica without deleting `user_msg` or clearing parked flags, avoiding a 45 s stall on rolling deploys. `Image Operation` work gets an 8 s grace window to finish paid generation before cancellation (orphan cleanup still applies); LLM `Turn` / `MCP Run` tasks are cancelled immediately, and an interrupted `MCP Run` persists a retryable `mcp_turn_error` so `get_post_draft` reports `failed` instead of a misleading `awaiting_reply`/stale `ready`.

### 3. Ephemeral fan-out behind an `EventTransport` compatibility layer

`internal/session/events.py` splits transport from `SessionEventBus`:

- **`EventTransport` protocol:** channel-scoped `publish(channel, payload)`, `subscribe(channel)`, and `aclose()`, reused for SSE (`sse:{session_id}`) and cross-replica cancel wakeups (`cancel:{session_id}`).
- **`MemoryEventTransport` (`REDIS_URL` unset):** existing in-process queues.
- **`RedisEventTransport` (`REDIS_URL` set):** multiplexed Redis Pub/Sub — **one** shared Redis Pub/Sub connection and background reader task per API replica, demultiplexed to local per-subscriber `asyncio.Queue`s (`O(replicas)` Redis connections, not `O(tabs)`). Channels are namespaced under `unh:ev:`.
- **Fail-open degradation (ADR 0002 / 0065 §6):** `RedisError` on publish or subscribe logs and degrades without raising into request or SSE paths; the reader reconnects with backoff and re-subscribes all active channels. During a Redis blip, live deltas may drop while REST responses and SSE reconnect `session.snapshot` reconcile final state; `Stop` still succeeds because Replica A polls `cancel_requested_at` on its lease heartbeat.
- **`_turn_progress` stays process-local:** only the replica executing the turn records and drains it for that turn's REST replay.

### 4. Global worker `question_run_max_concurrency` in Postgres

`claim_next_job` (`internal/memory/repos.py`) enforces `QUESTION_RUN_MAX_CONCURRENCY` globally across all worker replicas — one worker process still runs one job at a time; this caps how many replicas may execute `kind = 'questions'` jobs concurrently:

- **Serialized cap check:** when a due `pending` `questions` row exists, the claim takes `pg_advisory_xact_lock('job_claim:questions')` and counts running `questions` jobs under a live lease (`locked_at >= now() - 15 min`, the same `_JOB_LEASE_MINUTES` window the reclaim sweep and `has_live_questions_job` use — all three evaluate it on the DB clock since worker app clocks may skew — so a crashed worker's abandoned row cannot hold a slot until the next sweep). At/over the cap the claim still proceeds for every other kind (`hot_search`, `promote_signals`, `attachment_*`); `QUESTION_RUN_MAX_CONCURRENCY <= 0` pauses `questions` claims entirely. With no due `questions` row the claim takes no advisory lock and excludes the kind from the pick, so a `questions` job committed between the check and the `UPDATE … FOR UPDATE SKIP LOCKED` cannot slip past the lock path. The one lock key serializes *all* claims while a due `questions` row exists — acceptable at worker-poll cadence, and the window is narrow.
- **The cap window is the claim-time lease stamp, not a heartbeat.** `locked_at` is stamped once at claim and never renewed, so a `questions` job running past 15 min stops holding its slot and can be reclaimed by the sweep — re-execution is absorbed by the `question_runs` per-company dedupe. The bound is comfortable today: the graph's 6-min `_GRAPH_TIMEOUT` sits well under the 15-min lease; if a future job kind can exceed it, the lease needs heartbeating first.
- **No due-timer hot-spin:** `next_pending_due_in` hides already-due `questions` rows while the cap is saturated (or paused) so workers do not wake on a 1 s timer for work they cannot claim; deferred `questions` rows still arm the timer so a backoff retry wakes workers promptly.
- **Wake on release:** `finish_job` on a `questions` job (any outcome) emits the ADR 0058 hint when due `questions` work is still queued, and `reclaim_stale_jobs` emits it whenever it reclaims a row — both reuse `wake.mark_jobs_changed` (one `pg_notify('jobs')` + worker kick on commit) so an idle replica picks up a freed slot without waiting for the sweep. A lease that simply expires frees the slot in the count without emitting a hint — the sweep remains the backstop (≤ `worker_sweep_seconds`), same as every other lost-hint path.
- **CLI stays outside the cap:** `cmd.worker questions` runs `run_company_now` directly (ops tooling); the per-company `question_runs` dedupe still applies. The in-process `asyncio.Semaphore` in the question runner is removed — the Postgres claim is the single cap.

### 5. Delivery slices & explicit non-goals

Landed in three incremental PRs:
1. **PR 1 (shipped):** `EventTransport` compatibility layer (`MemoryEventTransport` / `RedisEventTransport`), multi-worker startup guard, compose `REDIS_URL` + `--profile redis`, `CONTEXT.md` glossary.
2. **PR 2 (shipped):** `session_leases` migration, `internal/session/leases.py` (`SessionLeaseManager` + `PostgresLeaseStore`; `MemoryLeaseStore` is a keyless unit-test seam) replacing `turn_registry.py`, cross-replica `Stop` (cancel stamp + `cancel:{session_id}` wakeup + heartbeat fallback + anchor takeover), `lease_id` Tx3 fencing, `MCP Run` unification (`_pending_turns` removed; per-grant advisory lock + lease count), graceful shutdown lease release.
3. **PR 3 (shipped):** Global `QUESTION_RUN_MAX_CONCURRENCY` cap in `claim_next_job`.

Non-goals (deferred to separate PRs per ADR 0066 §6): splitting `execute_publish` (`PUBLISH_INFLIGHT`) and splitting worker `question_graph` transactions.

## Alternatives considered

- **Postgres `LISTEN/NOTIFY` for multi-replica SSE (3-tier model):** rejected — 8 KB payload cap, token-delta write load on Postgres, and incompatibility with PgBouncer/Neon transaction poolers.
- **Redis locks (`SET NX PX`) for turn ownership:** rejected — reverses ADR 0065 §3, loses active locks across Redis restarts, and cannot atomically coordinate `DELETE /sessions` with Postgres transactions.
- **Redis Streams (`XADD`/`XREAD`) with `Last-Event-ID` replay for SSE:** rejected — adds stream trimming and cursor complexity when ADR 0002 already makes REST + `session.snapshot` the recovery contract.
- **Async `202 Accepted` for cross-replica `Stop`:** rejected — breaks the synchronous `Stop` response contract (preview repaint) and requires frontend protocol changes.

## Consequences

- Single-replica on-prem installs continue to run with zero Redis dependency (`REDIS_URL` unset).
- Multi-replica deployments (cloud or high-concurrency on-prem with `--profile redis` / external Redis) run one unified code path with `O(replicas)` Redis pub/sub connections.
- With all slices landed, `REDIS_URL` shares rate limits, TTL caches, SSE fan-out, and cancel wakeups across replicas while Postgres `session_leases` carries authoritative turn ownership / Stop / MCP concurrency and `jobs` carries the global question-run cap; no correctness-bearing state remains process-local.
- Domain terms (`Deployment Mode`, `Scale Topology`, `Session Lease`, `Turn`, `Image Operation`, `MCP Run`, `Background Job`, `Question Run`) are recorded in `CONTEXT.md`.
