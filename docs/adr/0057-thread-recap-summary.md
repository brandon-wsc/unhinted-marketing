# ADR 0057 — Rolling thread recap for long sessions

- **Date:** 2026-10-26
- **Related:** [ADR 0062](./0062-session-main-agent.md) (main-agent topology); [ADR 0077](./0077-session-context-continuity.md) (context continuity — wider window, native history, richer recap)

## Context

LLM context per turn was windowed: early nodes read only the last few messages, and everything older was invisible even though the full transcript is loaded into graph state every turn.

The durable working set — brief, draft, image_plan, ranked signals, persona, products — already lives in structured `session.state`, and that stickiness across turns is intentional. What the windows cannot carry is *conversational* memory: a user who keeps one session for many turns and references a topic from 5+ exchanges ago ("頭先嗰個 topic", "繼續講嗰個") or states a preference early that never lands in structured state. A free-text rolling summary is the standard fix, but it introduces two risks worth bounding: a summary is LLM-authored memory that can go stale or hallucinate old "facts" (the user may have changed their mind since), and it adds an LLM call to every turn unless the trigger is deterministic.

## Decision

1. **`thread_recap` is a plain graph node** between `fast_rule_checker` and `session_agent` ([ADR 0062](./0062-session-main-agent.md)), not a service-layer side effect — it gets node-step tracing, LLM-call recording, and mock coverage like every other LLM node.

2. **Deterministic trigger, incremental fold.** The node keeps the last **24** messages raw (`RECAP_RAW_TAIL`) and folds the older prefix into `thread_summary`. It calls the LLM only when at least **12** new messages (`RECAP_MIN_NEW`) have aged past the window since `summary_upto` — the count of leading messages already folded. Input is `{prior_summary, new_messages}`, the prior summary plus only the newly-aged slice, never the whole transcript; each message content is capped at **1200** chars (`RECAP_MSG_CHARS`) and each fold slice at **60** messages (`RECAP_MAX_FOLD`). On the first fold of an already-long session (`summary_upto=0`), messages older than the cap are dropped, not summarized, while `summary_upto` still advances to the fold point. Short sessions never pay for the call.

3. **`thread_summary` + `summary_upto` live in session state** like any other sticky field: persisted via `_graph_values` / `_persist_after_invoke`, checkpointed with graph values. Discard/Stop restores `pre_state`, so the pair rolls back together — the summary can never describe a future that was discarded, only a slightly older past. `summary_upto` is a clamped high-water mark: a stale mark ahead of the current fold point overlaps the raw window until the next fold and never rewinds.

4. **The recap is working memory, not ground truth — summary + live window cover the transcript when recap succeeds.** `THREAD_RECAP` runs on the **MEDIUM** tier and returns 6–12 short bullet lines: goal and open threads, decisions and picks, preferences and constraints, rejections and user corrections (newer wins), exact names and numbers. It ignores internal step-marker chatter. `session_agent` receives it as a separate `thread_summary` field of the final state payload and the unsummarized tail as native conversation history (24–35 messages). While recap is healthy, summary and window cover the transcript with no blind band; if a due recap call fails, the window caps at 35 rather than growing with the transcript, so rows past that cap wait outside the window until a later fold succeeds. The prompt tells the model the summary may be stale and must not override the current message or live structured state. The research query-generator inside the agent keeps `recent_thread` (the live tail, 400 chars each) plus `thread_summary`, and the fallback search hint joins user rows from the last 6 messages.

5. **Recap is for the conversational agent, not a grounding or craft surface.** Structured-state tools and the reviewer run on explicit inputs and do not consume `thread_summary`; an LLM-authored recap must never become a grounding/craft source.

6. **Recap degrades, never blocks.** Missing credentials or a provider error inside `thread_recap` returns `{}` — the turn proceeds with a stale (or absent) summary and retries next turn.

7. **Checkpoint messages are unchanged.** This ADR bounds *what the LLM sees*; the full transcript still flows through state/checkpoint for resume and discard mechanics.

## Consequences

- Cost: zero for sessions under ~36 messages; afterwards one MEDIUM-tier call per 12 new aged messages (~6 exchanges) with up to 60×1200-char fold input. Node-step rows and `llm_call_records` record the node's I/O for prompt tuning.
- Latency: on the trigger turn the graph pays one serial MEDIUM call before `session_agent`; other turns pass through a length check only.
- The agent's live window grew from a fixed recent slice to the unsummarized tail (24–35 messages); when recap succeeds everything older is covered by `thread_summary`. A failing recap keeps the fixed 35-message cap instead of growing without bound, so the overshoot beyond the cap can be missing for that turn.
- `thread_recap` is an internal node — the web chat agent trail hides it (`INTERNAL_AGENT_NODES`), so no extra "Working…" row appears each turn.
- Correctness bound: worst case after the change is the same as today (summary absent) plus a possibly-stale hint that the agent is told to distrust — never a regression in grounding, since grounded tools never see it.
- The summary is a heuristic memory; it is not surfaced to the user and must not be treated as a citation source.
- Resume paths (`ainvoke(None)`, `aupdate_state`) do not re-run `thread_recap`; the summary lags at most one parked turn.
