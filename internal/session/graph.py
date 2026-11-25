"""Compile the session LangGraph (ADR 0062/0064 agent topology + outer guarantees)."""

from __future__ import annotations

import logging
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

if TYPE_CHECKING:
    from langgraph.graph.state import StateNode

from internal.llm import recorder
from internal.session import nodes as N
from internal.session.state import SessionState

logger = logging.getLogger(__name__)

# Nodes that pause for human OK (ROADMAP interrupt contract): angle pick
# (ADR 0028) before drafting; image gen (ADR 0036) after the plan is written.
# The plan runs first so the pending script+plan can land before Execute.
INTERRUPT_BEFORE = ["angle_gate", "executor_image_gen"]
ANGLE_GATE_NODE = "angle_gate"
IMAGE_PARK_NODE = "executor_image_gen"

_compiled_graph: Any | None = None
_memory_fallback_allowed = False


def _with_llm_record_context(name: str, fn: Any) -> Any:
    """ADR 0005: correlate every LLM call in this node with session/user/company."""

    @wraps(fn)
    async def wrapped(state: SessionState) -> dict[str, Any]:
        with recorder.call_context(
            caller=f"node:{name}",
            node=name,
            session_id=state.get("thread_id"),
            user_id=state.get("user_id"),
            company_id=state.get("company_id"),
        ):
            return await fn(state)

    return wrapped


async def _wrap_reviewer_fail(state: SessionState) -> dict[str, Any]:
    """Increment attempts when leaving reviewer toward revise on fail."""
    if state.get("reviewer_passed", False):
        return {}
    return N.bump_review_attempt(state)


def build_session_graph(*, checkpointer: Any | None = None):
    """Build and compile the session graph.

    Prefer AsyncPostgresSaver from lifespan (thread_id = session.id).
    MemorySaver is only for local scripts/tests when no checkpointer is passed.

    ADR 0062/0064 single topology: ``session_agent`` owns cognition (inline
    replies + tool calls); the outer graph owns guarantees — the confirm
    intercept, both interrupt parks, grounding/review, and the preview write.
    """
    g: StateGraph = StateGraph(SessionState)

    # LLM nodes get an ADR 0005 record context; non-LLM nodes stay plain.
    g.add_node("fast_rule_checker", cast("StateNode[SessionState, None]", N.fast_rule_checker))
    # ADR 0057: folds aged-out transcript turns into thread_summary; LLM node
    # with a deterministic no-op trigger under the threshold.
    g.add_node("thread_recap", _with_llm_record_context("thread_recap", N.thread_recap))
    g.add_node(
        "session_agent", _with_llm_record_context("session_agent", N.session_agent)
    )
    g.add_node("ack_confirm", _with_llm_record_context("ack_confirm", N.ack_confirm))
    # ADR 0028: plain routing node — parks for the user's angle pick; no LLM.
    g.add_node("angle_gate", N.angle_gate)
    g.add_node("grounding_check", cast("StateNode[SessionState, None]", N.grounding_check))
    g.add_node("reviewer", _with_llm_record_context("reviewer", N.reviewer))
    g.add_node("hold_locked_plan", N.hold_locked_plan)
    g.add_node(
        "executor_image_gen",
        _with_llm_record_context("executor_image_gen", N.executor_image_gen),
    )
    g.add_node("persist_preview", N.persist_preview)
    g.add_node("review_exhausted", N.review_exhausted)
    g.add_node("_reviewer_fail_bump", _wrap_reviewer_fail)

    g.add_edge(START, "fast_rule_checker")
    # Confirm-adjacent wording is intercepted deterministically before
    # the agent (ack_confirm); it never reaches model discretion.
    g.add_conditional_edges(
        "fast_rule_checker",
        N.route_after_fast_rules,
        {"ack_confirm": "ack_confirm", "thread_recap": "thread_recap"},
    )
    g.add_edge("thread_recap", "session_agent")
    # The agent replies inline (END) or hands off to the still-outer pipeline
    # via whitelisted ``agent_next`` markers.
    g.add_conditional_edges(
        "session_agent",
        N.route_after_session_agent,
        {
            "angle_gate": "angle_gate",
            "grounding_check": "grounding_check",
            "executor_image_gen": "executor_image_gen",
            "persist_preview": "persist_preview",
            "ack_confirm": "ack_confirm",
            END: END,
        },
    )
    # ADR 0062 — pick and free-text feedback both re-enter the agent:
    # ``chosen_angle`` → draft_post; ``angle_feedback`` → propose_angles.
    g.add_edge("angle_gate", "session_agent")
    g.add_edge("grounding_check", "reviewer")

    g.add_conditional_edges(
        "reviewer",
        N.route_after_reviewer,
        {
            "edit_copy": "_reviewer_fail_bump",
            # The plan hop re-enters the agent (plan_image tool); the routing
            # key keeps its legacy name for the trail.
            "executor_image_plan": "session_agent",
            "hold_locked_plan": "hold_locked_plan",
            "persist_preview": "persist_preview",
            "review_exhausted": "review_exhausted",
        },
    )
    g.add_edge("_reviewer_fail_bump", "session_agent")
    g.add_edge("review_exhausted", END)

    g.add_edge("hold_locked_plan", "executor_image_gen")
    g.add_edge("executor_image_gen", "persist_preview")
    g.add_edge("persist_preview", END)
    g.add_edge("ack_confirm", END)

    saver = checkpointer if checkpointer is not None else MemorySaver()
    return g.compile(checkpointer=saver, interrupt_before=INTERRUPT_BEFORE)


def set_session_graph(graph: Any | None) -> None:
    global _compiled_graph
    _compiled_graph = graph


def allow_memory_checkpointer_fallback() -> None:
    """Permit get_session_graph to lazy-build with MemorySaver (test seams)."""
    global _memory_fallback_allowed
    _memory_fallback_allowed = True


def get_session_graph():
    """Return the process graph (Postgres checkpointer after API lifespan).

    Uninitialized means the checkpointer lifespan never ran — fail fast
    rather than silently keep checkpoints in-memory (parks would diverge).
    Tests opt into the MemorySaver fallback via
    ``allow_memory_checkpointer_fallback``.
    """
    global _compiled_graph
    if _compiled_graph is None:
        if not _memory_fallback_allowed:
            msg = "Session graph not initialized — checkpointer lifespan did not run"
            raise RuntimeError(msg)
        logger.warning("Session graph not initialized — using in-memory checkpointer")
        _compiled_graph = build_session_graph(checkpointer=MemorySaver())
    return _compiled_graph
