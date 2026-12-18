# ADR 0064 — Legacy session topology cutover: delete the route_intent pipeline

- **Date:** 2026-11-22
- **Related:** [ADR 0062](./0062-session-main-agent.md) (main-agent topology — this ADR completes it); [ADR 0077](./0077-session-context-continuity.md); [ADR 0029](./0029-angle-persona-bundled-gate.md) (angle park); [ADR 0036](./0036-image-direction-new-script.md) (image park)

## Context

ADR 0062 shipped the `session_agent` topology behind `SESSION_MAIN_AGENT` with every legacy vertex still registered so the flag-off path stayed byte-identical. The intent was an incremental migration — flip the flag, soak, then cut over.

The dual topology is now pure cost with no rollout benefit left:

- **Every change pays twice.** `_wire_fast_rules` / `_wire_entry_routing` / `_wire_angle_gate` branch on `main_agent`; tests parametrize both topologies; `route_after_*` functions exist for vertices nothing routes through.
- **The orphan vertices mislead.** Under `main_agent=True`, `route_intent`, `query_generator`, `research_ingest`, `load_context`, `trend_searcher`, `product_matcher`, `brainstormer`, `executor_post`, `edit_copy`, `executor_image_plan`, and `chat` are registered but unreachable — except two that secretly serve as `aupdate_state(as_node=…)` anchors for park re-seating (`brainstormer` → `angle_gate`, `executor_image_plan` → `executor_image_gen`). "Registered but unreachable except as resume anchors" is exactly the kind of implicit contract that rots.
- **Rollback value is spent.** The flag-off path's purpose was a no-deploy rollback while the agent topology proved itself. Once the decision is made to run the agent topology, keeping a second dead pipeline is flag debt, not insurance — a rollback that matters can still revert the commit.

## Decision

Delete the legacy topology outright. There is one session graph again — the ADR 0062 shape — with no `main_agent` parameter and no `SESSION_MAIN_AGENT` setting.

### 1. Vertex disposition

| Removed vertex | Replacement |
|---|---|
| `route_intent` | `session_agent` tool selection |
| `query_generator`, `research_ingest` | `research` tool (`RH.run_research_tool`) |
| `load_context`, `trend_searcher`, `product_matcher`, `brainstormer` | `propose_angles` tool (`DH.run_propose_angles`) |
| `executor_post`, `edit_copy` | `draft_post` / `revise_draft` tools |
| `executor_image_plan` | `plan_image` tool |
| `chat` | `session_agent` inline reply (persisted on every turn, ADR 0077) |
| `IntentRoute`, `ResearchFlags` (io.py), `ROUTE_INTENT` (prompts.py) | gone — `session_agent` writes `intent` on handoff |

Kept unchanged: `fast_rule_checker` (confirm intercept), `thread_recap`, `session_agent`, `angle_gate`, `grounding_check`, `reviewer`, `_reviewer_fail_bump`, `hold_locked_plan`, `executor_image_gen`, `persist_preview`, `ack_confirm`, `review_exhausted`. Both `interrupt_before` parks unchanged.

### 2. Re-park anchors re-target to `session_agent`

`_repark_graph_at_image_interrupt` and `_repark_graph_at_angle_gate` previously re-seated parks via `aupdate_state(as_node="executor_image_plan")` / `as_node="brainstormer"` — vertices that only still existed to feed the router. Both now write through `session_agent` with an explicit `agent_next` marker:

- image re-park: `as_node="session_agent"` + `{"agent_next": "executor_image_gen", "need_image": True, "reviewer_passed": True}`
- angle re-park: `as_node="session_agent"` + `{"agent_next": "angle_gate", "chosen_angle": None}`

`route_after_session_agent` is a whitelist router and both targets are in `HANDOFF_VERTICES`, so the router schedules the park vertex and `interrupt_before` re-pauses there — same mechanism, no orphan vertices. `agent_next` cannot leak into a real turn: `session_agent` unconditionally overwrites it on every invocation (`_session_agent_out`), and nothing else reads the field.

### 3. Eval seams

`run_query_generator_agent`, `run_research_tool`, `run_propose_angles`, `run_draft_post`, `run_revise_draft`, `run_plan_image`, `run_executor_post_agent`, `run_edit_copy_agent`, `N.grounding_check`, `N.session_agent` keep their signatures — the `tests/eval` graders are untouched. Node-keyed cases that named deleted vertices are repointed:

- `query_generator` cases drive `RH.run_research_tool`-adjacent seams (same QueryGenOut grader).
- `route_intent` cases are retired — routing is graded by the `session_agent` suite that shipped with ADR 0062 (`--suite session_agent`), which is the honest equivalent: same question (does the turn route correctly), new mechanism (tool markers, not a classifier).

The `agent.progress` SSE trail keeps emitting the legacy vertex names per tool (`brainstormer`, `executor_post`, …) — frontend labels and persisted `agent_actions` are unchanged.

## Consequences

- `internal/session/graph.py` drops `main_agent`, `_wire_fast_rules`, `_wire_entry_routing`, `_wire_angle_gate`; the single topology is the former flag-on wiring.
- `internal/session/nodes.py` loses ~700 lines of legacy vertex + route functions; shared helpers used by the agent payload builders and harness ports stay.
- `internal/config.py` loses `session_main_agent`; `cmd/api/main.py` stops passing it. A stale `SESSION_MAIN_AGENT` env var is ignored.
- Tests parametrized over `main_agent` collapse to the single topology; tests covering deleted nodes/functions are removed; the attachment BDD zero-instruction scenario re-scripts its canned model onto `set_agent_model_override` (the `chat`-node seam it used is gone; the digest path it asserts lives in `_session_agent_payload` now).
- Rollback story changes from "flip env var" to "revert commit" — accepted deliberately; a partial revert is safer than a half-maintained second topology.
- Follow-up, not blocking: the frontend's synthetic `route_intent` agent-action label on resume turns is now a historical name; renaming it is cosmetic.
