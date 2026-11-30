# ADR 0065 — Shared-state backends: optional Redis behind an in-process default

- **Status:** Proposed
- **Date:** 2026-11-24
- **Supersedes:** —
- **Amends:** — (first shared-state decision; documents the per-process status quo it replaces)
- **Related:** [ADR 0023](./0023-deployment-mode-flag.md) (process-start mode flags), [ADR 0027](./0027-docker-deploy-packages.md) (all-in-one on-prem compose), [ADR 0018](./0018-recommended-questions-worker-graph.md) (in-process futures ban — the contract this extends to rate limits + caches), [ADR 0051](./0051-remote-mcp-server.md) §13 (per-grant limiter)

## Context

The API runs as a single uvicorn process today, and several pieces of state
live only in that process's memory:

- **Rate limits** — `internal/auth/rate_limit.py` (auth buckets, invite
  create, BYOK probe) and `internal/mcp/server.py` (§13 per-grant mutating
  cap). With N API replicas each replica enforces its own window: the
  effective limit is `limit × N`, and a client is never actually capped.
- **TTL caches** — BYOK model-list proxy (`internal/llm/probes.py`, 60s)
  and compat image-API shape (`internal/llm/image_api.py`, 60s).
  Per-process duplication is harmless, but
  `invalidate_model_list_cache` only clears the editing replica — every
  other replica serves a stale model list for up to 60s after a provider
  edit.
- **`internal/instance/config.py` / `internal/media/config.py` snapshots**
  — short-TTL publish caches; left in-process deliberately (documented
  staleness is already the contract).

Separately — and **not** covered by this ADR — the turn registry
(`internal/session/turn_registry.py`), the SSE event bus
(`internal/session/events.py`), MCP `_pending_turns`
(`internal/mcp/tools.py`), and the question-run semaphore are also
in-process. Those are correctness-bearing state (turn ownership, task
cancellation, fan-out), not caches; moving them needs leases, cross-process
cancel signals, and pub/sub, each with its own design trade-offs. Redis
must not arrive disguised as a fix for them — this ADR is explicit about
that boundary.

The constraint shaping the design is the on-prem install: ADR 0027's
all-in-one compose and the NAS demo have no Redis and must keep working
with one command. Redis therefore cannot be a hard dependency of the
deployable product — only an opt-in for deployments that scale past one
API replica.

## Decision

1. **`REDIS_URL` is the mode switch — no separate flag.** Unset →
   in-process memory backends (the on-prem default). Set → Redis
   (`redis://[:pass@]host:port/db`). Read once at process start, same
   immutability contract as `DEPLOYMENT_MODE` — changing it requires a
   restart. Deployments that scale the API horizontally set it; bundled
   on-prem compose does not ship a Redis service.

2. **`internal/cache.py` is the single shared-state home.** It owns the
   Redis client (`get_redis_client`, `decode_responses=False`, lazy —
   `from_url` connects on first use), two protocols, and their impls:

   - `CacheBackend` — byte-valued TTL store: `get` / `set` / `delete` /
     `delete_prefix`. Callers own serialization and their domain key
     prefix. `RedisCache` prefixes every key `unh:cache:`; `MemoryCache`
     is the locked dict + monotonic TTL already used by the BYOK caches.
   - `RateLimiter` — `allow(key, max_requests, window_seconds)` /
     `reset`. `MemoryRateLimiter` is the existing sliding-window deque
     (moved here from `rate_limit.py`, thread-lock retained);
     `RedisRateLimiter` is a sorted-set window (below).

   Lazy singletons `get_cache()` / `get_rate_limiter()` build once from
   `settings.redis_url`; `reset_shared_state_for_tests()` drops them for
   monkeypatched settings; `aclose_shared_state()` closes the client in
   the API lifespan.

3. **Redis holds non-authoritative state only.** Postgres stays the
   source of truth (knowledge boundary 3, jobs, sessions). Everything
   behind `internal.cache` must be loss-safe: a `RedisError` degrades to
   a cache miss or a fail-open allow, logged, never an exception into the
   request path. Authoritative state — turn ownership, parked-gate flags,
   approval tokens, pending-turn tracking — is out of scope by design.
   *(Amended by [ADR 0068](./0068-job-queue-abstraction.md): under
   `JOB_QUEUE_BACKEND=redis`, Redis additionally holds authoritative
   queue dispatch state; domain records stay Postgres-authoritative.)*

4. **Consumers wired now.** `enforce_auth_rate_limit` /
   `enforce_invite_rate_limit` / `enforce_byok_probe_rate_limit` become
   `async` over `get_rate_limiter()`; the MCP §13 per-grant window moves
   onto the same limiter (key `mcp_grant:{id}` — now cross-replica); the
   BYOK model-list and compat image-API caches move onto `get_cache()`,
   which makes `invalidate_model_list_cache` actually invalidate on every
   replica. Instance/media snapshot caches stay in-process.

5. **The Redis window uses the server clock and no Lua.** `allow` reads
   `TIME` (client clocks skew across replicas; monotonic clocks don't
   exist cross-process), then one `MULTI/EXEC` pipeline does
   `ZREMRANGEBYSCORE → ZADD(member) → ZCARD → PEXPIRE`. Add-then-count
   serializes the boundary race correctly; a denied hit removes its own
   member. Lua was the first choice and was dropped — fakeredis's eval
   needs the `lupa` native dep, and the transaction pipeline is
   equivalent and testable with the same client shape.

6. **Failure policy is stated, not implied.** `RedisRateLimiter.allow`
   fails open on `RedisError` — a limiter outage must not take auth or
   MCP down; degraded means every call allows, which is exactly what the
   single-process default already provides. `RedisCache` swallows and
   misses. Nothing retries.

## Alternatives considered

- **Require Redis for all deployments:** simplest code path, but it
  breaks the one-command on-prem install (ADR 0027) and the NAS demo.
  Rejected — the flag-free `REDIS_URL` switch keeps the default at zero
  added infrastructure.
- **Postgres for rate-limit windows:** `INSERT ... ON CONFLICT` fixed
  windows or advisory-lock counters work and reuse existing infra, but
  put write traffic on the auth hot path and need their own expiry
  sweeps. Postgres is kept for authoritative state; windows are exactly
  the loss-safe shape Redis is for.
- **Keep per-process limiters and document `limit × N`:** the status quo.
  Rejected for auth surfaces specifically — a distributed brute-force
  window is the point of the limiter.
- **Lua sliding-window script:** cleaner boundary semantics (count-then-
  add) but `fakeredis` `eval` requires `lupa`; the MULTI/EXEC pipeline is
  equivalent here. Revisit if a future consumer needs conditional writes.
- **Put `RateLimiter` in `internal/auth/rate_limit.py`:** kept where it
  was; rejected — `internal.cache` is the shared-state home so MCP and
  future consumers do not import an auth module for infrastructure.

## Consequences

- With `REDIS_URL` set, all rate limits become true distributed limits
  (auth buckets, invite create, BYOK probe, MCP §13 per-grant), and BYOK
  provider edits invalidate the model-list cache on every replica —
  the stale-read bug in the per-process design is gone.
- `enforce_*_rate_limit`, `cache_get`/`cache_put`/
  `invalidate_model_list_cache`, `cache_*_image_api`,
  `reset_model_list_cache`, `reset_compat_image_api_cache`, and
  `reset_auth_rate_limiter` are now `async` — call sites updated.
- New runtime dep `redis` (redis-py) and dev dep `fakeredis` — no live
  Redis needed in CI; fakeredis covers the Redis code paths
  (`TIME`/`MULTI`/`SCAN` supported without `lupa`).
- A Redis outage under the Redis backend is loud but non-fatal: limiters
  fail open (same posture as single-process today), caches miss through.
- Explicitly **not** done — these remain single-process and gate true
  multi-replica safety:
  - `session_turn_registry` (busy guard, Stop-cancel target, delete
    guard) — needs a DB or Redis lease + a cross-process cancel signal;
  - `SessionEventBus` + `_turn_progress` (SSE fan-out) — needs pub/sub or
    the ADR 0058 LISTEN lane;
  - MCP `_pending_turns` + `GRANT_MAX_CONCURRENT` — task handles cannot
    cross processes; the cap needs a shared counter at minimum;
  - `question_run_max_concurrency` semaphore — per-process today, so
    effective graph concurrency scales with worker count.
  Each is a follow-up; none is fixed by this ADR.
- New env: `REDIS_URL` (unset = memory backends). New module:
  `internal/cache.py`. Testing: `tests/unit/test_cache.py` covers both
  backends + selection + fail-open; existing limiter/cache suites ported
  to the async surface.
