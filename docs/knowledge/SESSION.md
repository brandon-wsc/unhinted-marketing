# Session usage

> **Parent:** [README.md](./README.md) · **What knowledge is:** [MODEL.md](./MODEL.md)

How the session turn **loads**, **slices**, and **grounds** knowledge. Since [ADR 0064](../adr/0064-legacy-topology-cutover.md) the cognition steps are `session_agent` tools, not graph vertices — the field producers below name the tool / harness step that writes them. K1–K5 session packs + catalog matching shipped; see [Current code](#current-code-shipped-baseline).

---

## Turn placement (ADR 0064 — tools, not vertices)

```
session_agent payload → slim company_context (identity only)
propose_angles tool   → voice_pack, audience_catalog, ranked_signals,
                        source_signal_ids, trend_notes,
                        primary_product, related_products[],
                        product_clarify?, brief (incl. pain_points)
angle_gate            → PARK for user pick when brief.angles ≥ 1 (ADR 0028/0030)
draft_post tool       → draft (chosen_angle direction), refine product_context_ids
grounding_check       → source_signal_ids + product claims vs retrieved rows
reviewer              → voice + grounding + craft
```

Revise path (`revise_draft` tool): reuse turn state; catalog re-match rides inside the next `propose_angles` / tool call.

If `product_clarify` is true after the match step → `propose_angles` returns `{"clarify": true}` and the agent asks which SKU — no drafting on a guessed primary.

### Angle pick gate ([ADR 0029](../adr/0029-angle-persona-bundled-gate.md) / [ADR 0030](../adr/0030-image-format-in-bundled-gate.md))

- `brief.angles` ≥ 1 → graph parks at `interrupt_before=["angle_gate"]` (the gate validates any pending `chosen_angle`; a non-empty value is not a skip). Only a 0-angle brief drafts immediately. `draft.awaiting_angle_pick` carries the offered angles, `personas` (audience catalog), `recommended_persona`, `image_format_options`, and `recommended_image_format`; `session.state.awaiting_angle_pick` hydrates the bundled card.
- Pick: `POST /sessions/{id}/choose-angle` (`angle_index` or `angle` text, optional `persona` + `image_format`), or a typed `POST /messages` while angle-parked (angle only — persona / format are card fields). A typed message while image-parked revises and re-parks ([ADR 0036](../adr/0036-image-direction-new-script.md)): a direction change writes a new script + plan; a caption-only edit keeps the locked plan. Not 409.
- `angle_gate` resolves angle picks (exact / 1-based index / CJK numeral / substring). Match → `chosen_angle` + resolved `active_persona` + locked `image_format` → the agent re-enters and `draft_post` writes the draft (pick fields cleared on output). Non-match → `angle_feedback` → the agent re-runs `propose_angles` and parks again; submitted `chosen_persona` / `chosen_image_format` survive the loop.
- Reload at the **image park** returns `recommended_image_format` from `session.state.image_format` — the locked vehicle for that version ([ADR 0036](../adr/0036-image-direction-new-script.md)). The pending caption is the latest `preview_drafts` row, written before Execute.
- Stop while parked discards the turn (ADR 0004); Stop mid `choose-angle` re-parks at `angle_gate`.

---

## SessionState fields (shipped)

| Field | Producer | Consumers |
|-------|----------|-----------|
| `voice_pack` | `propose_angles` | agent payloads†, reviewer |
| `audience_catalog` | `propose_angles` | signal rank†, brief gen |
| `ranked_signals` | `propose_angles` (signal rank) | `propose_angles`, `draft_post`, `revise_draft` |
| `trend_notes` | `propose_angles` (signal rank) | optional via slim company LLM slice |
| `primary_product` | `propose_angles` (catalog match) | brief gen, `draft_post`, reviewer, grounding_check |
| `related_products` | `propose_angles` (catalog match) | brief gen (optional) |
| `product_clarify` | `propose_angles` (catalog match) | agent clarify reply |
| `product_context_ids` | match → draft/revise | grounding_check, reviewer, preview persist |
| `product_candidates` | `propose_angles` (catalog match) | agent (clarify) |
| `active_persona` | `propose_angles` brief / `angle_gate` | `draft_post`, reviewer, `plan_image`† |
| `source_signal_ids` | `research`, `propose_angles`, draft/revise | grounding_check, reviewer |
| `chosen_angle` | choose-angle resume / typed pick | `angle_gate` (match check), `draft_post` (payload) |
| `chosen_persona` | choose-angle card field | `angle_gate` (locks `active_persona`); sticky on re-brief |
| `chosen_image_format` | choose-angle card field | `angle_gate` (locks `image_format`); sticky on re-brief |
| `image_format` | `angle_gate` / direction-change revise / edit-image stage ([ADR 0036](../adr/0036-image-direction-new-script.md)) | `draft_post`, `plan_image`, hydrate. Resume does not switch format. |
| `angle_feedback` | `angle_gate` on non-matching text | `propose_angles` (regenerate angles) |

† minimal slice only.

### Slim `company_context`

Identity only — do not pass full `profile` or `personas[]` to LLM payloads:

```json
{
  "company_id": "uuid",
  "name": "Acme HK",
  "slug": "acme-hk"
}
```

`trend_notes` (from `propose_angles`' signal-rank step) and `ranked_signals` are **top-level** SessionState fields (K2), not nested under `company_context`.
### `research` (ADR 0009 — shipped today)

State side channel written by `fast_rule_checker` (`semantic_route`, `research_rule_pass`) and the `research` tool. Controls **open-web / market** ingest — not product catalog (K3). The agent decides whether to call `research`; the deterministic gate still fails closed inside the tool (`research_allowed` mirrors `research_rule_pass`).

**Shipped fields:**

| Field | Meaning |
|-------|---------|
| `semantic_route` | `fast_rule_checker` semantic classification for the gate |
| `research_rule_pass` | Deterministic gate bit — the `research` tool refuses closed when false |
| `search_queries` | 1–3 atomic queries, **one conjunct each** (entity vs intent vs product class — do not glue `Usagi rabbit food`) |
| `query_source` | `llm` \| `normalize` \| `fallback` — set by the `research` tool's query-gen step |
| `signals_trusted` | Consumer bit (set by the `research` tool): `false` if fallback queries or no Tavily items this turn |

Follow-up turns: the agent sees the trimmed live thread; the query-gen sub-agent rewrites queries from prior context. The **set** must still cover the prior intent (e.g. 兔糧 / favorite food) plus the new sense; a JP entity query such as `ちいかわ うさぎ` may be one slot, not a substitute for the food/feed queries. **One search hop per `research` call** — no loop-until-enough.

Example (market-only turn — no catalog):

```json
{
  "need_facts": true,
  "ambiguous": false,
  "ask_clarify": false,
  "entity_surface": "HK heat wave",
  "rationale": "..."
}
```

### `research` — product catalog (K3 matcher)

Catalog retrieve now runs inside `propose_angles` whenever the tool executes — the agent's tool choice replaced the `need_product` / `sell_intent` / `product_surface` classifier flags (deleted with `ResearchFlags`, ADR 0064). The matcher's ambiguity contract is unchanged: no confident primary → `product_clarify`, never draft on a guess.

### `brief` extension (planned)

```json
{
  "pain_points": ["…"],
  "visual_hook": "…",
  "bridge_hypothesis": "…",
  "persona": "hk-young-professional",
  "primary_product_id": "uuid-or-null",
  "can_do": [],
  "cannot_do": [],
  "angles": [],
  "summary": "..."
}
```

String values are zh-HK user-facing copy in production; ellipses here are placeholders only.

### `primary_product` (when catalog hit)

```json
{
  "product_id": "uuid",
  "name": "...",
  "search_document": "excerpt used in prompt",
  "match_score": 0.87,
  "source": "session_scratch | org_catalog | user_catalog"
}
```

`related_products`: same shape, 0–2 items; may be empty.

---

## Payload budget (per tool / node)

| Consumer | Include | Exclude |
|----------|---------|---------|
| `session_agent` payload | slim company, attachments digests, thread window | raw profile JSONB |
| `research` tool | `company_name`, entity hint | full context |
| `propose_angles` brief gen | `voice_pack`, `audience_catalog`, `signals[:8]`, `primary_product?`, `related_products[:2]`, pains from extract | raw profile JSONB |
| `draft_post` | `voice_pack`, `active_persona`, `primary_product`, `signals[:8]`, brief | full catalog |
| `reviewer` | `voice_pack`, draft, `primary_product?`, ids | catalog, history |
| `revise_draft` | `voice_pack`, `primary_product?`, allowed signal/product ids | company blob |
| `plan_image` | `company_name`, `product_name?`, roast mood | full voice_pack |

---

## Grounding rules

| Claim type | Rule | Validator |
|------------|------|-----------|
| Market / trend facts | `source_signal_ids` ⊆ PG signals | `grounding_check` |
| Price / SKU / spec in caption | Must match **primary** retrieved row text if present; if no catalog row, **no invented numbers** | `grounding_check` + `reviewer` |
| Pain / scene | Creative; no cite | `reviewer` (craft only) |
| Tone | `voice_pack` + VOICE.md | `reviewer` |
| Publish | — | Confirm HTTP ([ADR 0003](../adr/0003-confirm-without-llm.md)) |

Draft schema (planned): `product_context_ids` on `DraftOut` / `EditOut`; persist on `preview_drafts` with `source_signal_ids`.

**Chat-only product facts (no import):** **User × New** (session scratch) for this turn; **do not** write to **Org × Old** until [COLLECT §9 K6](./COLLECT.md#9-promote-to-org-k6) owner/admin approve.

---

## Current code (shipped baseline)

Today `propose_angles` (`run_propose_angles` in `internal/session/draft_harness.py`) emits top-level `voice_pack` + `audience_catalog` and the agent payload carries identity-only `company_context` (K1). Its signal-rank step writes top-level `ranked_signals` + `trend_notes` (K2). The catalog-match step (no LLM) resolves `primary_product` with org-wins cover + hybrid lexical/vector retrieve (K4); ambiguous matches return `product_clarify` for the agent to ask. When `ranked_signals` exist, it also runs a **signal-keyed** retrieve whose hits feed `related_products` only — never primary or clarify ([ADR 0040](../adr/0040-signal-keyed-product-retrieve.md)).

---

## References

- [MODEL.md](./MODEL.md)
- [COLLECT.md](./COLLECT.md) — user-owned import & retrieve; chat scratch still not org KB (K6 is Mine catalog only)
- [ADR 0009](../adr/0009-research-gate-and-tavily-ingest.md)
