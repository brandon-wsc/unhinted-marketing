# ADR 0072 — Job completion commit ordering

- **Status:** Accepted
- **Date:** 2026-12-01
- **Supersedes:** —
- **Amends:** [ADR 0068](./0068-job-queue-abstraction.md) §1 (completion ordering was implicit)
- **Related:** [ADR 0039](./0039-postgres-job-queue.md), [ADR 0058](./0058-service-wake-hints.md)

## Context

ADR 0068 made queue completion backend-neutral through `JobQueue.ack` / `nack`, but did not state how completion ordering interacts with the worker's database transaction. The initial Redis-backed worker used the Postgres-shaped ordering — `ack` before `commit` — even though Redis `ack` immediately performs `XACK` + `XDEL`. If the subsequent database commit failed, domain writes rolled back while the broker entry was already gone, silently losing the job.

## Decision

`JobQueue` carries a `completion_in_db: bool` capability alongside `claims_via_db`:

- **`completion_in_db=True`** means `ack` / `nack` write completion state through the supplied database session. On success the worker calls `ack` before `commit`, so handler writes and completion state commit atomically. `PostgresJobQueue` uses this mode.
- **`completion_in_db=False`** means `ack` / `nack` mutate external broker state immediately. On success the worker commits handler writes before calling `ack`. `RedisJobQueue` uses this mode.
- If the pre-ack domain commit fails for a broker backend, the exception propagates without `ack` or `nack`. The entry remains in the broker lease/pending state and lease reclaim redelivers it. Duplicate execution after a post-commit crash or ack failure is acceptable at-least-once behavior; handlers must remain idempotent.
- Handler failure still rolls back domain writes before `nack`. For a DB-completion backend the post-`nack` commit is correctness-bearing. For a broker backend the retry/DLQ state is already written by `nack`; the following database commit only flushes wake hints and is best-effort.
- Wake hints remain optimisation-only. After a successful broker `ack`, their commit is best-effort and cannot turn the completed job back into a failure. Sweeps and due timers remain the backstop.

`completion_in_db` is deliberately separate from `claims_via_db`: how a backend claims work and whether completion participates in the domain transaction are independent capabilities.

## Consequences

- Postgres keeps atomic domain-write + completion commits.
- Redis-backed jobs no longer silently disappear when the worker's domain commit fails.
- Broker redelivery can duplicate a handler after a crash between commit and ack; this is the accepted at-least-once tradeoff until the wider transactional-outbox/durability design lands.
- Future broker implementations must declare `completion_in_db` honestly rather than relying on `claims_via_db` as a proxy.
