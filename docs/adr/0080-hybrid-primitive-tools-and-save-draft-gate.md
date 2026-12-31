# ADR 0080 — Hybrid primitive tools and deterministic `save_draft` ReAct gate

- **Date:** 2027-01-01
- **Related:** [ADR 0062](./0062-session-main-agent.md) (session main agent); [ADR 0074](./0074-deterministic-voice-lint-before-reviewer.md) (deterministic voice lint); [ADR 0079](./0079-parallel-humor-draft-harness.md) (anti-cringe gate)

## Context

After collapsing the legacy LangGraph DAG into `session_agent` (ADR 0062), five workflow steps remained wrapped as predefined sub-agent tools (`research`, `propose_angles`, `draft_post`, `revise_draft`, `plan_image`) plus a separate `handoff(intent="start")` hop. Controlled A/B runs on `tests/eval/cases` (`deepseek/deepseek-v4.1-flash`) showed:

- Collapsing `propose_angles`, `draft_post`, `revise_draft`, and `plan_image` into direct primitive tools cut draft token usage by ~60% (23.7k → 9.5k) and latency by ~33% (18.1s → 12.1s) while keeping or improving `voice_judge` scores (0.778 → 0.806).
- Removing the `research` sub-agent hurt search-query split compliance (87.5% → 62.5%) and doubled token usage because raw search slices entered the main transcript and query-splitting rules competed with chat/copy rules in one prompt.
- Removing the 5-lane humor harness without a deterministic check dropped `scan_anti_cringe` pass rate from 9/9 to 5/9.

## Decision

### 1. Hybrid tool surface on `session_agent`

Keep `research` as a dedicated sub-agent tool for context isolation and atomic query generation, and replace the remaining four workflow sub-agent tools with direct primitive commit tools:

- `submit_angles(angles, summary, recommended_angle_index, can_do, cannot_do)` — writes the brief and auto-parks at `angle_gate` in one tool call (removes `handoff(intent="start")`). Refuses when `brief.summary` is already present with no unpicked angles and no `angle_feedback`.
- `save_draft(caption, hashtags, cta, source_signal_ids, need_image)` — owns both new drafts and revisions; commits to `deps.write_out` so outer `grounding_check` → `reviewer` always runs.
- `submit_image_plan(format, prompt, composition, style, avoid)` — writes the image plan directly in the keys `compose_generation_prompt` reads and parks at `executor_image_gen`.
- `handoff(intent="confirm_intent" | "to_preview")` — restricted to the two non-artifact outer transitions.

### 2. In-tool deterministic gate with bounded ReAct retry

Before `save_draft` commits a draft, it runs `scan_draft_voice` (hard hits) and `scan_anti_cringe` (30-word / 2-line cap for `roast_level >= 1`, 60-word / 4-line cap for `roast_level == 0`, banned crutches, self-laughing, exclamation/ellipsis tone locks).

- Clean drafts commit immediately on the first call with zero extra LLM spend.
- Violating drafts return `{"saved": false, "violations": [...], "retry": k, "max_retries": 2}` so `session_agent` tightens the caption in-context via ReAct and calls `save_draft` again.
- Retries are capped at `MAX_DRAFT_GATE_RETRIES = 2`; once exhausted, the next attempt commits and falls through to the outer `reviewer`.

### 3. Outer guarantees unchanged

Confirm/publish stays HTTP-only (ADR 0003). Both parks (`angle_gate`, `executor_image_gen`), `grounding_check`, `reviewer` + cap, and `persist_preview` stay outer graph vertices.

## Considered Options

- **Keep all five predefined sub-agent tools (ADR 0062 status quo).** Keeps per-step isolation, but pays ~23.7k tokens and ~18.1s per draft plus an extra `handoff(intent="start")` round-trip on every new post.
- **Collapse all five tools including `research` into pure primitives.** Drops query-gen compliance from 87.5% to 62.5% and doubles research token cost because raw slices enter the main transcript and split rules compete with copy rules in one prompt.
- **Hybrid primitives + in-tool deterministic `save_draft` gate (chosen).** Keeps `research` isolated, collapses the other four workflow sub-agents, and enforces voice/anti-cringe deterministically via ReAct retries.

## Consequences

- Draft turns drop ~60% in token cost and ~33% in latency while maintaining deterministic 30-word / anti-cringe compliance.
- `research` keeps its isolated sub-agent seam and 100% query-gen compliance.
- Adding a new content format or tone rule stays a prompt + deterministic verifier change instead of a new sub-agent wrapper.
