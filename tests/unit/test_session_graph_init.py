import pytest

import internal.session.graph as graph_module
from internal.session.graph import get_session_graph, set_session_graph


@pytest.fixture(autouse=True)
def _reset_graph():
    set_session_graph(None)
    yield
    set_session_graph(None)


def test_raises_when_uninitialized_and_fallback_not_allowed(monkeypatch):
    monkeypatch.setattr(graph_module, "_memory_fallback_allowed", False)
    with pytest.raises(RuntimeError, match="not initialized"):
        get_session_graph()


def test_lazy_builds_memory_graph_when_fallback_allowed(monkeypatch):
    monkeypatch.setattr(graph_module, "_memory_fallback_allowed", True)
    assert get_session_graph() is not None
