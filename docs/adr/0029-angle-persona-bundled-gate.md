# ADR 0029 — Bundled angle + persona gate

- **Date:** 2026-09-19

## Context

An earlier angle-only park after `brainstormer` let the user pick a direction before `executor_post` drafts. That closed the missing "recommend" step for **angles**, but persona stayed unattended: `brainstormer` still writes `brief.persona` and `pick_active_persona` locks `active_persona` before the park. Users who care about voice / persona only discover the choice after the draft exists.

ROADMAP's `chat → recommend → preview` loop still wants a single recommend checkpoint, not a second park. Sequential "answer angle, then answer persona" would add a park, a resume kind, and another Stop/re-park surface. Chat-layer soft clarify (`ask_clarify` / `product_clarify`) already covers ad-hoc questions in prose; it is not a structured pick.

## Decision

1. **Bundled card, single park.** The `angle_gate` park (`draft.awaiting_angle_pick` + `session.state.awaiting_angle_pick`) stays the one recommend interrupt. Payload gains persona options: `personas` (org audience catalog) + `recommended_persona` (agent's `brief.persona`, pre-selected). One submit answers both. No second `interrupt_before` entry.

2. **`POST /sessions/{id}/choose-angle` extended.** Body is `{angle_index | angle, persona?}`. Omitting `persona` accepts the agent recommendation. No new endpoint.

3. **Typed message = angle only.** Free text while parked still resolves against offered angles (exact / 1-based index / 一二三四 / substring). Persona is changeable only via the explicit card field, so angle copy and persona names cannot collide in substring match.

4. **Park condition.** The session agent parks the turn at `angle_gate` when `len(brief.angles) >= 1` ([ADR 0030](./0030-image-format-in-bundled-gate.md) §7); there is no single-angle fast path. Persona rides along when the gate parks. A 0-angle brief has nothing to confirm: the agent drafts directly with its own persona.

5. **Feedback loop preserved.** Non-matching text → `chosen_angle=None`, `angle_feedback=text` → the agent regenerates angles (`propose_angles`) → parks again. A submitted persona pick is orthogonal to angles and survives re-brainstorm cycles (the card re-offers with that persona pre-selected). Escape hatch is Stop.

6. **Match = lock both.** Matched angle + resolved persona → the agent drafts (`draft_post`) with `chosen_angle` and `active_persona`. The draft harness clears both in output so a later `start` re-offers.

7. **Unchanged boundaries.** No LLM in the gate; resume turns run the single `session_agent` topology with no routing classifier ([ADR 0064](./0064-legacy-topology-cutover.md)). Stop / cancel / re-park reuse [ADR 0004](./0004-stop-discard-and-image-resume.md) (`kind="choose_angle"`); a provider error mid choose-angle re-parks the same way, so Retry resumes the failed pick instead of opening a new chat turn. Queue holds while parked per [ADR 0016](./0016-queue-send-while-turn-in-flight.md) §5. Confirm / publish remains [ADR 0003](./0003-confirm-without-llm.md). Resume re-seats the park through `session_agent` with `agent_next="angle_gate"`; the router must schedule `angle_gate`, not treat the gate as already run ([ADR 0064](./0064-legacy-topology-cutover.md) §2). The `agent.progress` trail keeps the legacy `brainstormer` label.

8. **Out of scope — no dynamic structured questions.** LLM-initiated follow-ups stay chat-layer soft clarify (at most one short question after answering). A generic clarify park (LLM decides to interrupt with a structured card) needs its own ADR with usage evidence.

## Considered Options

- **Angle-only pick, persona left unattended (the earlier angle park).** Dropped: the persona decision arrived only after the draft existed. Answering angle and persona in one submit keeps one park.
- **Two sequential parks, angle then persona.** Dropped: a second interrupt means another resume kind and another Stop/re-park surface for one recommend step.

## Consequences

- Every `start` with ≥1 brainstormed angle surfaces persona as a first-class choice on the same card as the angle pick ([ADR 0030](./0030-image-format-in-bundled-gate.md) §7).
- FE renders one bundled card (angle options + persona select) instead of angle-only buttons; typed-reply convenience path is unchanged for angles.
- `draft.awaiting_angle_pick` grows fields; clients that ignore unknown keys keep working until they render persona.
- Re-offer loop cost is unchanged (one `propose_angles` call per「都唔啱」cycle). Persona stickiness across cycles is the only new state to hydrate.
- Product / signal remain agent-chosen; they are not on this card. Soft `product_clarify` in chat is unchanged.
