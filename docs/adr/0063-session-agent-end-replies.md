# ADR 0063 — Session agent replies land only at END; continuation replies are live-only

- **Status:** Accepted
- **Date:** 2026-11-21
- **Related:** [ADR 0062](./0062-session-main-agent.md) (main-agent topology); [ADR 0002](./0002-rest-source-of-truth-sse-enhancement.md) (REST SSOT / SSE enhancement)

## Context

Under the ADR 0062 main-agent topology one user turn re-enters `session_agent` several times: propose → handoff to the angle park, draft → `grounding_check`, plan → the `executor_image_gen` park, reviewer bounce → revise. Every invocation produced a short transitional reply (「俾你揀角度先」, 「寫緊個稿…」), and `_session_agent_out` appended each one to `messages`. A single turn could therefore persist three to four assistant bubbles of filler — and it was exactly this filler that leaked internals (「caption 已經落到預覽，稍後會過 grounding 同 review」) and left the user guessing which bubble was the real answer.

The legacy topology never had this: `executor_post` / `edit_copy` / `executor_image_plan` ran silently; users saw UI cards (angle pick, image park, preview) plus real replies from `chat` / `ack_confirm` / `review_exhausted`.

## Decision

When `agent_next` is set — the pipeline continues to `grounding_check`, `executor_image_gen`, `angle_gate`, `persist_preview`, or `ack_confirm` — `_session_agent_out` does not append the reply to `messages`. Only a reply that ends the turn (`agent_next` unset → END) lands in the transcript.

- The reply still streams live: `message.delta` deltas are published while the agent runs, so the user sees the transitional line as a streaming bubble that dissolves when the turn settles and REST rehydrates (ADR 0002 — no `message.assistant` is emitted for it since nothing persists). That flash is accepted; suppressing deltas would require knowing the routing before the model finishes.
- Every continuation hop already speaks to the user in product terms — the angle park card, the image park card, the preview card, `ack_confirm`'s own message, or a re-entered agent — so suppressing the text leaves no silent gap.
- The prompt still asks for one short transitional line: it feeds the live stream even though it never persists.

## Consequences

- `messages` under `SESSION_MAIN_AGENT` matches the legacy quiet-pipeline shape: user messages, real assistant answers, `ack_confirm`, `review_exhausted` — no filler bubbles.
- The transcript is no longer a record of what the agent said mid-pipeline; node steps / `agent_actions` stay the ops trail for that.
- A model bug that sets `agent_next` while also needing to tell the user something drops its text — acceptable: every whitelisted hop has its own user-facing surface, and `agent_next` only exists when the pipeline owns the next beat.
