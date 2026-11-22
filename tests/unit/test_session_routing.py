"""Pure routing helpers — no LLM, no DB."""

from internal.session.image_format import wants_image_change
from internal.session.nodes import (
    MAX_REVIEW_RETRIES,
    bump_review_attempt,
    resolve_angle_pick,
    route_after_reviewer,
    route_after_session_agent,
)


def test_wants_image_change() -> None:
    assert wants_image_change("換張圖") is True
    assert wants_image_change("改 caption") is False
    assert wants_image_change("唔要黃色雨傘，改成藍色天空") is True
    assert wants_image_change("改成短啲") is False


def test_resolve_angle_pick() -> None:
    angles = ["用情侶日常帶出產品", "數據懶人包"]
    assert resolve_angle_pick("用情侶日常帶出產品", angles) == angles[0]
    assert resolve_angle_pick("2", angles) == angles[1]
    assert resolve_angle_pick("#1", angles) == angles[0]
    assert resolve_angle_pick("第二個", angles) == angles[1]
    assert resolve_angle_pick("一", angles) == angles[0]
    assert resolve_angle_pick("懶人包", angles) == angles[1]
    assert resolve_angle_pick("冇一個啱", angles) is None
    assert resolve_angle_pick("都唔啱，想偏溫柔少抽水啲", angles) is None
    assert resolve_angle_pick("", angles) is None
    assert resolve_angle_pick("3", angles) is None
    assert resolve_angle_pick("x", []) is None


def test_route_after_session_agent_whitelist() -> None:
    """ADR 0062/0064: handoff markers route only through the whitelist."""
    for target in (
        "angle_gate",
        "grounding_check",
        "executor_image_gen",
        "persist_preview",
        "ack_confirm",
    ):
        assert route_after_session_agent({"agent_next": target}) == target
    assert route_after_session_agent({"agent_next": "chat"}) == "__end__"
    assert route_after_session_agent({"agent_next": "route_intent"}) == "__end__"
    assert route_after_session_agent({}) == "__end__"
    assert route_after_session_agent({"agent_next": ""}) == "__end__"


def test_route_after_reviewer_paths() -> None:
    assert (
        route_after_reviewer({"reviewer_passed": True, "need_image": True})
        == "executor_image_plan"
    )
    assert (
        route_after_reviewer({"reviewer_passed": True, "need_image": False})
        == "persist_preview"
    )
    assert (
        route_after_reviewer(
            {"reviewer_passed": True, "need_image": False, "hold_image_park": True}
        )
        == "hold_locked_plan"
    )
    assert (
        route_after_reviewer(
            {"reviewer_passed": True, "need_image": True, "hold_image_park": True}
        )
        == "executor_image_plan"
    )
    assert route_after_reviewer({"reviewer_passed": False, "review_attempts": 0}) == "edit_copy"
    assert (
        route_after_reviewer(
            {"reviewer_passed": False, "review_attempts": MAX_REVIEW_RETRIES}
        )
        == "review_exhausted"
    )


def test_bump_review_attempt() -> None:
    assert bump_review_attempt({"review_attempts": 1}) == {"review_attempts": 2}
