"""Session service shared errors."""

from __future__ import annotations


class SessionTurnConflict(Exception):
    """Busy or parked — caller should map to HTTP 409."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail)
