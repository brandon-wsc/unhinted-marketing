# ADR 0079 — Parallel humor draft harness and 30-word anti-cringe gate

- **Date:** 2026-12-31
- **Related:** [ADR 0061](./0061-execute-agent-harness.md), [ADR 0074](./0074-deterministic-voice-lint-before-reviewer.md), [VOICE.md](../VOICE.md)

## Context

Single-pass `executor_post` drafting for `roast_level >= 1` frequently collapsed into verbose 3-act skits, forced puns, joke explanations, or jokes forced onto serious customer notices. Generating multiple candidates inside a single JSON array also suffered from anchor collapse where later candidates paraphrased the first.

## Decision

### 1. Parallel per-device diverge for `roast_level >= 1`

`run_executor_post_agent` routes `roast_level >= 1` through `run_humor_draft_pipeline` (while `roast_level == 0` stays single-pass):

- `roast_level == 1` runs 3 independent parallel lanes via `asyncio.gather`: `direct_pain_fix`, `humble_editor`, and `straight`.
- `roast_level >= 2` runs 5 independent parallel lanes: `blunt_translation`, `sharp_insight`, `direct_pain_fix`, `humble_editor`, and `straight`.
- Explicit serious/formal notice requests (`_SERIOUS_NOTICE_MARKERS`) bypass comedy lanes and run `straight` only.

Each lane receives an isolated single-device prompt (`humor_diverge_prompt(device)`), cannot see sibling drafts, and may independently return `skip_humor: true`.

### 2. Deterministic 30-word anti-cringe gate + blind selection

Before selection, candidates pass `scan_draft_voice` and `scan_anti_cringe` (`internal/session/anti_cringe.py`), which enforces:

- **30 words / 2 lines max** for non-`straight` copy (`caption_word_count`: 1 per CJK ideograph, 1 per English/number token; `straight` allows up to 60 words / 4 lines for formal notices).
- Hard bans on crutch phrases, parenthetical/inline joke explanations, self-laughing (`哈哈`/`😂`/`😏`), exclamation marks (`!`/`！`), theatrical ellipses (`……`), and emoji spam on comedy lanes.

Surviving candidates are stripped of internal notes (`angle_note`) and passed to `EXECUTOR_POST_COMPRESS` for blind-reader selection and 30-word trimming. The compressed output is re-checked by the same deterministic gates before returning; a gate failure falls back to the cleanest surviving candidate.

### 3. Blind reviewer barrier and intent-driven CTA

`_reviewer_payload` strips `brief.angle_ideas` via `_blind_review_brief` so the reviewer judges the caption cold. `run_draft_post` no longer injects a default `"了解更多"` CTA when the model intentionally returns `""` for pure seek-attention posts.

### 4. Ephemeral pipeline telemetry

`run_humor_draft_pipeline` emits a structured `HumorPipelineTrace` log and appends to an opt-in task-local `capture_humor_traces()` buffer for tests and on-demand A/B evals (`scripts/eval_humor_ab.py`). No persisted DB state is added.

## Consequences

- Parallel fan-out keeps wall-clock latency close to one diverge call + one compress call while eliminating cross-candidate anchor collapse.
- `roast_level == 0` and `edit_copy` remain single-pass; Confirm and publish boundaries remain unchanged.
