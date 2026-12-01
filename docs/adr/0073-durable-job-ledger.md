# ADR 0073: Durable job ledger

- **Status:** Accepted
- **Date:** 2026-12-01
- **Supersedes:** None
- **Amends:** [ADR 0068](./0068-job-queue-abstraction.md) §§1 and 2. Redis no longer owns authoritative dispatch, retry, dedupe, or completion state.
- **Refines:** [ADR 0072](./0072-job-completion-commit-ordering.md). The database commit still precedes the destructive broker ack, and the authoritative outcome now lives in the Postgres ledger.
- **Related:** [ADR 0039](./0039-postgres-job-queue.md), [ADR 0058](./0058-service-wake-hints.md), [ADR 0065](./0065-shared-state-backends.md), [ADR 0066](./0066-short-lived-db-transactions.md), [ADR 0067](./0067-multi-replica-coordination.md)

## Context

ADR 0039 put Background Jobs in the Postgres `jobs` table. ADR 0068 then added `RedisJobQueue` for high-concurrency cloud deployments. In the shipped Redis backend, Redis owns the stream entry, delayed retry state, dedupe keys, retry counter, questions gate, and terminal DLQ state. Postgres does not contain a job row for that work.

A review of the current Redis backend found these correctness defects:

1. Commit-to-dispatch is at-most-once. `wake.mark_redis_enqueue` dispatches after commit and retries briefly. Process exit, a missing event loop, or final dispatch failure leaves a committed domain write with no job anywhere.
2. Direct Redis enqueue writes the dedupe key with `SET NX` before `XADD` or `ZADD`. A crash or broker failure after the `SET` burns the dedupe key without creating a job, so the caller's retry is discarded as a duplicate.
3. The delayed mover uses `ZREM` as the claim and then calls `XADD`. A crash between those commands removes the only delayed copy.
4. `XACK` and `XDEL` are separate operations. A crash between them can strand a stream entry outside the pending entries list while `XRANGE` still reports it as a job.
5. Savepoint rollback can clear volatile `wake.mark_redis_enqueue` marks. The outer transaction can then commit while its post-commit dispatch intent has already been discarded.

The Redis pending entries list cannot repair these defects because it protects an entry only after the entry exists. Redis persistence cannot reconstruct a write that never reached Redis. The next high-concurrency step is therefore not a more durable broker. It is a durable Postgres ledger with Redis as a disposable transport.

## Decision

### 1. Postgres is the job ledger

The existing Postgres `jobs` table is the durable ledger for every Background Job. There is no separate `job_outbox` table.

Postgres is authoritative for job existence, canonical payload, `dedupe_key` uniqueness, scheduling, execution state, retry state, and terminal outcome. Redis is a non-authoritative high-concurrency transport. `JOB_QUEUE_BACKEND=redis` selects the transport, not the system of record. Both backends then share one at-least-once durability contract.

Redis transport state may be rebuilt from the ledger. The reverse is never true.

### 2. Producers write the ledger transactionally

Every producer inserts the `jobs` row in the same database transaction as the motivating domain write. If the domain transaction rolls back, no job row exists and no job intent can be published.

The existing Postgres uniqueness constraint on `dedupe_key` is authoritative for every backend. A conflict creates no new row and no new publication. Redis `SET NX` dedupe is transitional compatibility machinery, not the target design.

Post-commit dispatch is only a latency optimization. It is never the authoritative handoff. After cutover, `JobQueue.enqueue` has no path that writes Redis without first writing Postgres. A caller without a domain transaction still writes the ledger row in its own database transaction before any relay.

### 3. Ledger fields and transport references

The additive schema migration extends `jobs` with publication and execution-fencing fields:

- `published_at` records the latest successful relay publication. `NULL` means unpublished.
- `publish_token`, `publish_claimed_at`, and `publish_claimed_by` form a short fenced relay lease.
- `execution_token` fences one execution claim.

The migration adds indexes for due pending relay scans and expired publication leases. The existing status, due-time, and execution-lease indexes remain the execution scan foundation.

A Redis transport entry contains only a small versioned reference to the ledger row.

```json
{"v":1,"job_id":"<jobs.id>"}
```

Workers reload `kind`, `payload`, scheduling, retry state, and status from Postgres. Unversioned full-payload Redis entries are legacy compatibility input only.

### 4. Relay publication is non-authoritative

A relay publishes due ledger rows to Redis. Relaying may happen through a post-commit fast path, a worker continuous lane, or a scheduler periodic backstop. Every relay instance uses the same leased-claim protocol.

The relay first uses a short database transaction to select due rows with `FOR UPDATE SKIP LOCKED` and stamp the publication lease. That transaction commits before any Redis I/O. The relay then writes the Redis reference outside a database transaction. A second database transaction marks `published_at` and clears the publication lease. The marker update matches the lease token, so a relay whose lease expired cannot erase a newer claim.

No process may hold a database transaction open across Redis I/O.

A crash after the Redis write and before the publication marker can create a second transport copy. It cannot lose the job because the ledger row remains unpublished or the expired relay lease can be reclaimed. Duplicate copies are accepted.

### 5. Workers claim execution in the ledger

Before running a handler, the worker atomically claims execution in Postgres. The claim changes `pending` to `running`, checks that the row is due, increments `attempts`, stamps the execution lease, and writes a fresh `execution_token`. The questions concurrency cap participates in the same Postgres claim path.

If the conditional claim does not match a row, the transport copy is stale, duplicate, terminal, or not yet due. The worker destructively acks that copy without executing the handler.

On handler success, the worker writes the success outcome to the ledger. When the handler transaction shape permits, this outcome write joins the same database transaction as the handler domain writes. The outcome update is fenced by `execution_token`, and the worker verifies that the update matched before commit. If the fencing update does not match, the worker rolls back the handler transaction and acks the transport copy as a duplicate. Only after a fenced commit does the worker destructively ack the Redis transport entry.

A handler that cannot join that transaction commits its domain writes first. The worker then writes the ledger outcome in an immediate second transaction before the broker ack. A crash in that gap leaves the row leased as `running`, so reconciliation retries the idempotent handler instead of losing the job.

On handler failure, the worker rolls back the handler transaction. It then writes the failure outcome in a fresh ledger transaction before the broker ack. If the outcome commit fails, the worker does not destructively ack the transport entry.

This refines ADR 0072 rather than reversing it. The authoritative database commit still happens before the destructive broker ack. The change is that Redis no longer owns the outcome. ADR 0072's `completion_in_db` boolean is transitional because it cannot express this two-step contract. The target worker contract separates the ledger outcome write from the transport ack. The broker ack may remain a sequence of transport commands. That non-atomic sequence no longer decides correctness because the ledger outcome commits first.

### 6. The ledger owns retry and recovery

Retry backoff, terminal failure, dedupe, questions-cap enforcement, and crash recovery are Postgres ledger semantics.

A retryable failure returns the row to `pending` and sets the backoff `run_after`. It also clears the execution lease and the publication marker, so the relay can publish the retry when due. Normal retry exhaustion writes `jobs.status='failed'`. Terminal rows are never republished.

Redis delayed retry, the Redis retry counter, Redis dedupe, and the Redis questions gate remain only as transitional compatibility machinery. They are removed after cutover. Because relays publish only due rows, the target design has no Redis delayed set. `run_after` remains in Postgres until the row is due. The Redis pending entries list remains transport-local crash recovery for claimed entries. The Redis DLQ is only for malformed or unroutable transport entries.

### 7. Reconciliation makes Redis loss a delay

Reconciliation scans the Postgres ledger. It republishes due `pending` rows that are unpublished or whose `published_at` is older than a conservative transport timeout. The initial timeout is 15 minutes, matching the existing job execution lease.

Reconciliation also returns expired `running` leases to `pending`. It clears their execution fencing state and publication marker, so a fresh transport copy can be relayed. Terminal rows are never republished.

Redis restart or data loss therefore becomes a reconciliation delay, not job loss. Duplicate transport copies are expected. Handlers must remain idempotent, and ledger execution fencing suppresses duplicate execution and duplicate outcome commits.

Scale-to-zero means progress waits for some producer, worker, or scheduler process. Committed rows are never lost while all processes are down. A relay that publishes due work also sends the existing worker kick when one is configured. The kick remains a non-authoritative wake hint. The API fast path plus kick covers common user-triggered jobs. Scheduler periodic reconciliation is the backstop in worker-at-zero deployments.

### 8. Redis persistence is defense in depth

Redis persistence hardening is still required. The compose Redis service uses a persistent volume, `appendonly yes`, `appendfsync everysec`, and `maxmemory-policy noeviction`. Managed Redis deployments must provide equivalent durability and no-eviction behavior.

`appendfsync always` is not required because Redis is not the system of record. Redis persistence reduces duplicate work and recovery delay. It is not the correctness mechanism.

### 9. Observability is required before cutover

The implementation emits metrics or structured logs for:

- Oldest due unpublished job age.
- Unpublished job count.
- Publish failures.
- Republish count.
- Duplicate transport copies discarded.
- Execution lease reclaims.
- Terminal job counts by kind and status.
- Malformed Redis DLQ size.
- Job duration by kind.

### 10. Rollout is phased and additive

1. Add the ledger columns and indexes without changing behavior.
2. Dual-write ledger rows for Redis-backed jobs while retaining legacy full-payload dispatch. Deploy the relay and reconciliation path in metric-only mode while legacy entries remain the only executable transport.
3. Add worker support for reference entries, execution fencing, and ledger outcome writes. Enable reference publication for new rows after those workers are deployed.
4. Adopt or drain legacy Redis entries. Scan the stream, pending entries list, and delayed set. Adopt valid live entries into the ledger with their id, kind, payload, dedupe key, attempts, and due time. Resolve dedupe conflicts in favor of the existing ledger row. Drain entries that cannot be adopted through the legacy compatibility path. Do not automatically requeue legacy DLQ entries because that stream mixes exhausted jobs with poison entries.
5. Remove Redis-owned retry, dedupe, delayed delivery, and questions-gate behavior after legacy entries drain.
6. Finish Redis persistence hardening, alert wiring, restart drills, and chaos tests.

Jobs already lost by the current post-commit dispatch gap cannot be retroactively recovered. The migration can protect new and still-visible work only.

## Consequences

- A committed producer transaction always leaves a durable job row. A rollback leaves no job intent.
- Redis loss can delay work or create duplicate transport copies. It cannot lose a committed job.
- Handler idempotency remains mandatory. Ledger fencing prevents duplicate outcome commits, but it cannot undo external side effects from a worker whose lease expired.
- Postgres absorbs correctness-bearing job writes. Redis absorbs high-concurrency transport fan-out and blocking claim reads. This is the deliberate amendment to ADR 0068.
- Postgres-only deployments keep the same ledger model without requiring Redis.
- Legacy full-payload entries need the adoption and drain phase before compatibility code can be removed.
- The Redis DLQ becomes an operator inspection surface for malformed transport data, not the terminal state of a valid job.
- Jobs lost before cutover remain unrecoverable.
