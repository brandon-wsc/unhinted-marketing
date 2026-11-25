# ADR 0066 — Short-lived DB transactions: never hold a Postgres connection across external I/O

- **Status:** Proposed
- **Date:** 2026-11-25
- **Supersedes:** —
- **Related:** [ADR 0065](./0065-shared-state-backends.md) (shared-state boundary — this ADR is about Postgres, not Redis), [ADR 0004](./0004-stop-discard-and-image-resume.md) (turn discard lifecycle), [ADR 0036](./0036-image-direction-new-script.md) (image park + staged revisions), [ADR 0009](./0009-research-gate-and-tavily-ingest.md) (signal ingest plane)

## Context

Every AI work unit in the API — a chat turn, an angle pick, an image
resume, a plan edit that rewrites copy, a regen — used to run inside one
long-lived `AsyncSession`. `post_message` / `resume_image` /
`choose_angle` checked out **two** pooled connections for the life of the
request: the `Depends(get_db)` request session (idle-in-transaction for
the whole turn) plus `run_detached_turn`'s `open_session` that committed
only after the graph finished. `update_session_image_plan` and
`regen_session_image` held a `SELECT … FOR UPDATE` row lock across LLM
rewrites, image generation, and S3 uploads. At `DB_POOL_SIZE=10 +
max_overflow=20`, ~15 concurrent turns exhaust the pool — unrelated
endpoints (login, session list, SSE snapshot) then queue for
`pool_timeout` and 500. Idle-in-transaction also pins MVCC snapshots and
blocks vacuum.

The invariant this ADR sets: **a DB connection or row lock may be held
only inside a short transaction that itself performs no external I/O** —
no LLM call, no image generation, no Tavily/Meta/S3 HTTP, no
`asyncio.Event` wait.

## Decision

### 1. Session turns run as Tx1 → invoke → Tx3

- **Tx1 (short)**: ownership/park checks already done by callers, then
  `add_session_message` for the typed input, `touch_session`, transcript
  load, attachment join hydration — `commit()` and the connection
  returns to the pool.
- **Invoke (zero SQLAlchemy connections held)**: `_invoke_graph` preloads
  the BYOK `CompanyLlmBundle` on its own short `open_session()`, then
  `graph.ainvoke` runs under `llm_bundle_scope(bundle)` with **no
  `session_db` binding**. Graph-side DB access goes through
  `context.short_db()`: each node/tool opens `open_session()`, does its
  reads/writes in milliseconds, and releases. `session_db(bound)`
  remains as the test seam — a bound session wins over `open_session()`
  so unit tests keep `AsyncMock`s. One explicit exception: LangGraph
  checkpoint writes during `ainvoke` go through `AsyncPostgresSaver`'s
  own bounded psycopg pool (`internal/session/checkpointer.py`), not
  the SQLAlchemy `SessionLocal` pool this ADR governs — that pool is
  sized separately and is not user-turn-proportional.
- **Tx3 (short)**: `_persist_after_invoke` (assistant messages, staged
  preview, `session.state`, node steps) or the
  `CancelledError` compensation (`_discard_turn_state` /
  `_restore_parked_after_resume_cancel`) — `commit()` and release.

`run_detached_turn` keeps one `turn_db` `AsyncSession` object for Tx1 +
Tx3, but each `commit()` ends the transaction, so **the pool connection
is not checked out during the invoke**.

### 2. `user_msg` commits at Tx1 — Discard is compensating, not a rollback

Because Tx1 commits before the LLM runs, a user's message is durable the
moment the turn starts (a second tab sees it in-flight). Stop `discard`
no longer relies on transaction rollback — it compensates by deleting
`message_ids` and restoring `pre_state`, which is what
`_discard_turn_state` already does. A process crash mid-turn leaves the
user message plus pre-turn `session.state` — indistinguishable from an
idle session; there is no halfway "in-flight" state to clean up.

### 3. Parked flags flip at Tx3, not Tx1

`awaiting_image_ok` / `awaiting_angle_pick` stay **set in Postgres for
the entire resume/revise turn** and are only rewritten by Tx3. A crash
mid-resume therefore leaves the parked card visible — the user can Retry
or Discard instead of landing on a card-less halfway state.
`revise_while_image_parked` no longer clears `awaiting_image_ok` eagerly;
the re-park (`hold_image_park`) writes the new staged park in the same
Tx3 as the result.

### 4. Research-ingested signals commit independently of the turn

`ingest.fetch_and_upsert_tavily` does its Tavily searches with no session
open, then opens its own `open_session()` and commits `raw_news_events`
upserts directly. (It uses `get_db_or_none()` rather than `short_db()`
because commit ownership differs: a bound `session_db` — the test seam —
is used as-is without committing, since the binder owns that
transaction.) Signals are shared knowledge-plane facts — they must
not roll back when a user discards a draft (previously they rode the turn
transaction and vanished with it). Upsert failures keep the existing
`metrics.upsert_failed` marker; the search results still reach the draft.

### 5. Image operations join the session mutex — no long `FOR UPDATE`

`regen_session_image` and the direction-change path of
`update_session_image_plan` (and `upload_session_image`, which uploads to
S3) previously held `FOR UPDATE` across LLM/image/S3 work. They now:

- take a new **`image_op` kind in `session_turn_registry`** —
  `begin_image_op()` — so "one session = one in-flight AI operation"
  holds for turns *and* image ops alike (`is_busy` covers both; turns,
  regen, plan-edit, delete, and queued sends conflict with 400/409 as
  before);
- Tx1: short session reads session/draft/image state and captures
  `expected_revision`, preloads the LLM bundle — no lock;
- external phase: LLM rewrite / image gen / S3 with **zero** DB state;
- Tx2: `FOR UPDATE` on the session row for milliseconds only —
  re-verify `revision == expected_revision` and the image still belongs
  to the draft, then insert + bump.

A stale `expected_revision` means another write landed mid-flight →
`ImageOpConflictError` → HTTP 409, and the object already uploaded under
`revision + 1` is deleted best-effort so a conflict leaves no S3/local
orphan. `POST /stop` against an `image_op`
returns 409 busy — Stop stays a turn-level verb (ADR 0004); the op runs
out and releases its lock in seconds.

`stop_session_turn` also `rollback()`s its request session before
`entry.discarded.wait()` so the Stop waiter doesn't hold a connection
during the up-to-60s cancel wait.

### 6. Explicit non-goals

- **Confirm / publish** (`execute_publish` → Meta Graph API) holds the
  request session across its HTTP call. It is a low-frequency path; the
  `PUBLISH_INFLIGHT` receipt split (commit inflight → HTTP → commit
  result) is a follow-up, not this ADR.
- **Worker `question_graph`** holds one `SessionLocal` across its ~6min
  run, but workers are serialized one-job processes — no API-pool impact.
  Same fix pattern when/if it matters.
- **Cross-process turn ownership** (multi-replica lease + cancel
  broadcast) is the ADR 0065 follow-up; this ADR only removes the DB
  bottleneck and keeps the in-process registry semantics.

## Alternatives considered

- **Keep the session open but set `autocommit` / "not-keepable" mode:**
  SQLAlchemy pooling still checks a connection out while a transaction is
  open; autocommit doesn't release between statements inside one
  `AsyncSession`. Doesn't fix it.
- **FOR UPDATE held but connection returned ("pause" the transaction):**
  row locks live and die with their transaction — you cannot keep a lock
  while releasing the connection. Any design that needs mutual exclusion
  across external I/O must use an app-level lock (the registry) or a
  lease row, not `FOR UPDATE`.
- **Move turns onto the `jobs` queue to escape HTTP-lifetime sessions:**
  rejected by ADR 0039 §4 — turns are request-scoped with an open
  response waiting; the fix is transaction shape, not a queue.
- **`async with open_session()` per *node* via explicit parameters:**
  equivalent to `short_db()` but requires threading a session factory
  through every tool signature; the contextvar keeps the test seam and
  call sites identical in shape.

## Consequences

- Peak pooled-connection demand for N concurrent turns drops from ~2N
  held connections to ~the number of *active* DB statements (typically
  low single digits even at high turn concurrency).
- New user-visible semantics (intended): the user message appears in the
  transcript while the turn is still running; parked cards stay put
  during resume/revise turns; Tavily-ingested signals survive Discard.
- `fetch_and_upsert_tavily` drops its `db` parameter (it owns its
  session); `update_session_image_plan` / `regen_session_image` /
  `upload_session_image` take IDs, not ORM objects, and manage their own
  transactions + op lock.
- `session_db()` remains, but the production invoke path no longer binds
  it — `short_db()` bound-vs-open lookup is the seam both tests and prod
  use for graph-side DB ops (`ingest` manages its own session + commit,
  as noted in §4).
- `internal/mcp/tools.py` callers map `SessionTurnConflict` to
  `ToolRefusal` (HTTP routes map it to 409): an in-flight `image_op`
  otherwise surfaces as a raw error to the MCP client. Its
  `open_session` per call was already short-lived; service-level Tx1
  commits are compatible.
- Regression guardrail: tests assert no `_db_var` binding exists during
  `graph.ainvoke`, so a future node cannot quietly re-introduce a held
  connection.
