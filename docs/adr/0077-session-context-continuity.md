# ADR 0077 — Session context continuity: persist park replies, native history, wider recap

- **Date:** 2026-12-19
- **Related:** [ADR 0062](./0062-session-main-agent.md) (main-agent topology); [ADR 0057](./0057-thread-recap-summary.md) (rolling recap); [ADR 0066](./0066-short-lived-db-transactions.md) (turn transactions); [ADR 0002](./0002-rest-source-of-truth-sse-enhancement.md) (REST SSOT); [ADR 0004](./0004-stop-discard-and-image-resume.md) (Stop/Discard)

## Context

Two session-agent context gaps remained after the main-agent cutover:

1. **Park-turn replies never persisted.** ADR 0063 (since replaced) made every `session_agent` reply live-only whenever `agent_next` was set (angle park, image park, draft/review handoffs): the reply streamed via `message.delta`, dissolved on REST rehydrate, and never entered `session_messages`. On resume the model had no memory of its own pre-park line (the angle rationale, the script summary), and the UI bubble vanished on reload.
2. **Context was narrow and hand-assembled.** `_session_agent_payload` embedded `history` as a JSON array inside the single `HumanMessage`; the raw window was `RECAP_RAW_TAIL + RECAP_MIN_NEW - 1 = 15` messages; anything older existed only as a `thread_summary` written by `thread_recap` on the CHEAP tier with each message capped at 400 chars and folds capped at 40 messages. That is materially narrower than a mainstream agent's transcript, and old preferences, corrections, and named details were easy to lose.

## Decision

1. **Every non-empty `session_agent` reply persists, including continuation turns.** `_session_agent_out` appends the reply to `messages` whether or not `agent_next` is set; the idle fallback still applies only to an END turn. `_save_new_assistant_messages` saves the new assistant rows as usual, so the live streamed bubble stays after rehydrate, resume history contains the agent's own prior words, and Stop/Discard keep rolling them back through the existing tracked `message_ids`. No hidden rows, visibility metadata, or schema change. The filler problem ADR 0063 targeted is handled in the prompt: text around tool calls is one short product-language line, never stage/tool names or result claims.

2. **Recent conversation turns are native messages; the JSON block is this turn's state.** `session_agent` receives the live window as preceding `HumanMessage`/`AIMessage` turns and the structured state as the final `HumanMessage`. `history` is removed from the payload; `latest` carries the user text the turn answers (on flag-driven resumes with no new user message it repeats the last user row, which the continuation flags mark as not a new ask; a trailing current user row is not duplicated in native history). `to_lc_history` caps each stored row at `HISTORY_MSG_CHARS = 2000`, coalesces adjacent same-role rows with a blank line (card-pick resumes can append two assistant rows in a row, so a coalesced message can exceed 2000 chars), and drops leading assistant rows so the native turn sequence starts with the user when a mid-transcript window cut lands on an assistant. `_stream_chat_reply_lc` accepts `history` and includes it in aborted/fallback usage estimates. No tool-call messages are persisted; tool outcomes remain in structured state.

3. **Wider raw window and a richer recap.**
   - `RECAP_RAW_TAIL = 24`, `RECAP_MIN_NEW = 12`, `RECAP_MAX_FOLD = 60`, `RECAP_MSG_CHARS = 1200`. The live window is the unsummarized tail (24–35 messages, capped at 35 when recap fails).
   - `thread_recap` moves to the MEDIUM tier. `THREAD_RECAP` returns 6–12 short bullet lines of working memory: goal/open threads, decisions and picks, preferences and constraints, rejections and user corrections (newer wins), exact names/numbers; it ignores internal step-marker chatter and still degrades to a no-op on provider/credential failure.
   - `summary_upto` stays a clamped high-water position; a stale-ahead value from the old 8-message tail overlaps the wider raw window instead of creating a blind band, and never rewinds. When a due recap call fails, the live window caps at 35 until a later fold succeeds.
   - The research query-generator keeps `recent_thread` (the live tail, 400 chars each) and `thread_summary`; the fallback search hint joins user rows from the last 6 messages.

4. **Boundaries unchanged.** Confirm/publish stays HTTP-only (ADR 0003); both parks, routing, lease/transaction boundaries, and REST as SSOT are untouched.

## Considered Options

- **Keep ADR 0063's live-only continuation replies.** Dropped: the model cannot continue from what it just told the user, and the bubble disappears on reload. The original filler/leak concern is real but is a prompt-craft problem, and the text is already shown live as deltas.
- **Persist only park replies (visible) and hide progress replies behind a visibility metadata flag.** Dropped: it adds a filter to every transcript projection (hydration, POST result, fork, MCP, discard salvage) and makes the model's context diverge from the visible transcript. One conversation record with prompt discipline is smaller and easier to reason about.
- **Keep `history` as a JSON array inside the payload, only widening the window.** Smallest diff, but leaves roles as string fields inside one user message, duplicates serialization cost, and does not address the "hand-assembled context" complaint. Native turns plus the final state block are what mainstream agents do.
- **Token-budgeted full-transcript compaction or cross-session memory.** Larger surface than the symptom; the rolling recap plus a 24–35 message native window covers the gap without a new memory store.

## Consequences

- `session_messages` gains one assistant row on each park/handoff step that emitted text; existing discard, interrupt salvage, fork, and resume paths keep working from the same table.
- Per-call agent input grows from one JSON message carrying at most 15 history rows to at most 35 native history messages plus the final state message (each row capped at 2000 chars before coalescing), and `thread_recap` runs every 12 newly aged messages on the MEDIUM tier with up to 60×1200-char input. Cost rises; measure against `llm_call_records` after release.
- Old sessions with `summary_upto` from the 8-message tail simply overlap the new wider window until the next fold; no backfill of replies that were already dropped.
- ADR 0057 is refined in place for the new window, caps, tier, and consumer contract. ADR 0063 is replaced by this ADR.
