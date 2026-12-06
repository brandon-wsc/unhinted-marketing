# pyright: reportUnusedFunction=false
from __future__ import annotations

from enum import Enum


class ModelTier(str, Enum):
    CHEAP = "cheap"
    MEDIUM = "medium"
    STRONG = "strong"


class LlmProviderError(Exception):
    """User-facing provider/transport failure (timeout, auth, bad model, etc.)."""

    def __init__(self, message: str, *, model: str | None = None, kind: str = "provider"):
        super().__init__(message)
        self.message = message
        self.model = model
        self.kind = kind

    def to_event_data(self) -> dict:
        data: dict = {"error": self.message, "kind": self.kind}
        if self.model:
            data["model"] = self.model
        return data
