"""Session service user-turn metadata merge."""

from __future__ import annotations

from typing import Any


def user_turn_metadata(
    existing: dict[str, Any] | None,
    progress_events: list[dict[str, Any]],
    duration_ms: int | None,
) -> dict[str, Any] | None:
    """Merge agent.progress trail + turn wall-clock into user-message metadata.

    Returns None when there is nothing to persist (no user-facing progress).
    """
    actions = [
        ev.get("data") or {}
        for ev in progress_events
        if ev.get("type") == "agent.progress" and isinstance(ev.get("data"), dict)
    ]
    if not actions:
        return None
    meta = dict(existing or {})
    meta["agent_actions"] = actions
    if duration_ms is not None and duration_ms >= 0:
        meta["duration_ms"] = int(duration_ms)
    return meta
