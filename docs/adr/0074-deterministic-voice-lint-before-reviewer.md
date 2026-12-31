# ADR 0074 — Deterministic voice lint before reviewer

- **Date:** 2026-12-07
- **Related:** [ADR 0001](./0001-preview-canonical-draft.md), [ADR 0005](./0005-platform-levels-and-llm-records.md), [VOICE.md](../VOICE.md)

## Context

The reviewer is a STRONG-tier call whose job is semantic HK craft: spoken register, scene hook, product bridge, punchline target, roast-level fit, and brochure length. Its prompt also carries a lexical banned-term list that the writer prompts already teach. Exact mainland and corporate phrases do not need a model. Paying a reviewer call to notice `種草` or `衝流量` burns tokens and still leaves enforcement to model judgment.

[VOICE.md](../VOICE.md) remains the human craft source. Not every term in that list is safe to hard-fail. Bare `流量` can mean mobile data, `人流` is an allowed physical-crowd word, and single-character Mandarin markers collide with legitimate 文言標語 hooks. Those cases still need the reviewer.

## Decision

### 1. Reviewer-local precheck, no new graph node

`reviewer` keeps the existing `grounding_ok is False` short-circuit, then scans the draft with `scan_draft_voice` and deterministic `scan_anti_cringe` (`cringe_phrase` and `explain_joke` only, leaving length to `execute_harness`) before building the reviewer payload or calling `_parse_llm_json`. Hard hits return the existing reviewer output keys only: `reviewer_passed=False`, `reviewer_feedback`, and `review_attempts` unchanged. They do not call the reviewer LLM.

There is no `voice_lint` graph vertex, no new route, and no checkpoint field. The scan is recomputed on every reviewer invocation.

### 2. Canonical draft copy only

The scan reads `caption`, string items in `hashtags`, and `cta`. It ignores brief, strategy, signals, product metadata, company names, image prompts, and user input. Missing or malformed fields are ignored. Matching is a literal substring after Unicode NFC and casefold. Variants are enumerated; company phrases are never regexes. A company phrase that begins or ends with an ASCII alphanumeric character requires the adjacent text character, when present, not to be ASCII alphanumeric, so `sale` does not match inside `wholesale`. CJK phrases remain substring matches. Hard hits take precedence over overlapping warnings because the semantic reviewer is skipped anyway, so `衝流量` does not also warn on `流量`; overlap never suppresses a company hard hit. `人流` / `人流量` do not warn on bare `流量`.

### 3. Conservative hard / warning split

Hard-fail only phrases that are unambiguous mainland or corporate marketingese, exact PR openings, or an explicit brand-owner ban:

- corporate marketingese: 賦能, 閉環, 雙向奔赴, 深度鏈接, 抓手
- growth & product compounds: 衝流量, 做流量, 漲粉, 種草, 破圈, 出圈, 私域, 公域, 帶貨, 爆款, 擴容, 拉桿箱
- exact PR openings: 今日想同大家分享, 驚喜登場, 大家準備好未
- every non-empty `voice_pack.forbidden_phrases` entry

Simplified variants of those hard terms are hard too. zh-HK output must not use them, and a simplified spelling must not bypass the gate.

Warnings only, because context can make them legitimate:

- bare 流量
- 生態, 沉浸式, 拿捏, 賽道, 人設, 吸粉, 引流, 粉絲, 運營, 個箱
- Mandarin syntax markers: 這, 我們, 的, 了, 沒有, 不

This is deliberately narrower than treating every VOICE.md forbidden substring as a hard fail. The human doc stays mandatory craft guidance. Deterministic hard enforcement is reserved for matches that do not need semantic interpretation.

### 4. Company forbidden phrases are always hard

A company phrase is an explicit owner ban, so it is hard even when the same surface would otherwise be a platform warning. Feedback names it as company-forbidden and does not reveal anything beyond the phrase already present in the draft.

### 5. No persisted scan state

Hard evidence is the `reviewer_feedback` string. Warnings are ephemeral reviewer-payload data (`voice_warnings`, omitted when empty). They are not written to `SessionState`, checkpoints, dedicated database fields, or SSE. Generic ADR 0005 LLM prompt telemetry may retain the reviewer request as before, but the scan adds no separate persisted state. Node output stays automatically recorded by `agent_progress`. Feedback must not say `lint` or `reviewer`, because `review_exhausted` can surface it in the chat.

`voice_pack.forbidden_phrases` is input to the scanner but is removed from the copy sent to the reviewer LLM. Exact owner bans have already been enforced deterministically, so carrying them in the semantic payload only burns tokens.

### 6. Reviewer prompt split from writer craft

Shared `_CRAFT_BLOCK` stays on writer prompts. `REVIEWER` uses a compact reviewer-specific craft block: authentic spoken zh-HK, scene hook, product bridge, punchline targeting a human emotion, roast-level fit, and length. It tells the model that exact lexical enforcement already ran and that `voice_warnings` are context flags, not automatic failures. Bare `流量` is mentioned only in that warning instruction. The duplicated reviewer fail-bullet list of banned terms is removed.

### 7. Two sources, two jobs

[VOICE.md](../VOICE.md) remains the human craft SSOT. The immutable registry in `internal/session/voice.py` is the executable enforcement for the objective subset above. Editing the doc does not change enforcement, and editing the registry does not rewrite the craft doc.

## Consequences

- Objective hard hits skip one STRONG reviewer call and return actionable edit notes for the revision path.
- Semantic voice quality, including warning terms, stays with the reviewer.
- Writer prompts still pay for the full craft examples. Only the reviewer system prompt shrinks.
- A false hard hit can only come from an enumerated unambiguous phrase or a company-configured phrase. Context-dependent terms stay warnings on purpose.
