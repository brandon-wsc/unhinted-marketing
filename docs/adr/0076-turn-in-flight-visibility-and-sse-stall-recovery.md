# ADR 0076 — In-flight turn visibility and SSE stall recovery

- **Date:** 2026-12-14
- **Related:** [ADR 0002](./0002-rest-source-of-truth-sse-enhancement.md) (REST SSOT; SSE enhancement), [ADR 0016](./0016-queue-send-while-turn-in-flight.md) (queue send while a turn is in flight), [ADR 0045](./0045-honest-citations-preview-identity-sse-h2.md) (SSE HTTP/2 hardening), [ADR 0066](./0066-short-lived-db-transactions.md) (short-lived DB transactions), [ADR 0067](./0067-multi-replica-coordination.md) (session leases and event bus)

## Context

A session turn outlives the HTTP request that started it: `POST /messages` runs it under a detached task, so a client disconnect cancels only the await, not the turn (ADR 0067). Recovery is REST-first — reconnect re-reads `GET /messages` / `session.snapshot`; SSE carries no replay.

Two gaps remained:

1. **Reload under-reports a running turn.** `GET /messages` deliberately had no busy flag (ADR 0016 §Consequences), and `sending` lived only in a per-page-load map. After a reload mid-turn the client showed an idle chat with no Stop, and a send hit the backend's 409 busy with no visible way to cancel.
2. **Half-open SSE was never detected.** The server sends a heartbeat every 15 s, but the client discarded heartbeat frames without recording activity. A stream whose TCP connection stayed open but stopped delivering data never rejected, so the retry timer, REST resync, and zombie-POST heal never ran; `sending` could stay pinned until a manual reload (the symptom ADR 0045 documents).

## Decision

1. **Expose `turn_in_flight` on the REST hydrate and the SSE snapshot.** `GET /sessions/{id}/messages` and `session.snapshot` carry a boolean read from the session lease (`session_leases.is_turn_in_flight`). It counts only the turn kinds Stop can cancel — `message`, `resume_image`, `choose_angle`, `mcp_run` — so an `image_op` or `deleting` lease reads false and the client never shows a Stop that cannot work. It is advisory UI state only: turn ownership, fencing, and the authoritative 409 busy guard remain the Postgres lease (ADR 0067).
2. **The client treats `turn_in_flight` as a server-owned sending state.** On hydrate or snapshot, `sending` becomes true, so Stop is shown and sends enqueue (ADR 0016) instead of firing into a 409. It clears when the turn ends — `message.assistant` or any Tx3 content event (`brief.updated`, `signals.updated`, `draft.copy_updated`, `draft.updated`, `preview.updated`, `confirm.pending`, `knowledge.auth_required`, `review.failed`) — and on both park events, `turn.cancelled`, a successful POST's replayed events, and any REST resync; the queue drains once it clears. `llm.failed` deliberately does not clear it, because a provider error can re-park the turn; a provider failure that does not re-park leaves the flag set until Stop or the next resync reads the lease again, and the 409 stays the backstop. A stale `false` is possible for up to the 45 s lease TTL, so the 409 busy path stays.
3. **Watch every SSE frame as proof of life.** Heartbeats included, any frame stamps a last-activity time. With the stream marked connected and no frame for 45 s (three missed 15 s heartbeats), the client treats the stream as half-open: mark disconnected, reconnect immediately, and REST resync. The check skips hidden tabs (browsers throttle their timers); the visibility handler resyncs on focus, and the first visible tick covers a stall that began while hidden. Reconnection and resync stay ADR 0002 / 0067 — no `Last-Event-ID`, no replay.

## Considered Options

- **Last-Event-ID replay or Redis Streams for SSE:** already rejected in ADR 0067; REST + snapshot is the recovery contract, and replay would not solve a stream that never errors.
- **Background polling of `GET /messages`:** rejected — adds load for every tab; the watchdog plus the existing reconnect resync covers the failure.
- **Persisting `sending` in localStorage:** rejected — after reload the server is the truth, and per-tab local state would conflict across tabs.

## Consequences

- Contract addition: one boolean on `SessionMessagesResponse` and the snapshot; generated TS mirrors follow.
- A reloaded tab can see the running turn, Stop it, and hold/queue new sends; the "idle but 409" dead end is gone.
- A 45 s silence forces a reconnect. A stream that reconnects still resyncs from REST, so missed deltas and turn-ending events reconcile.
- `turn_in_flight` must never gate writes; the lease and 409 remain authoritative.
