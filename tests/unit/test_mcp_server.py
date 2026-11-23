# pyright: reportArgumentType=false, reportOptionalSubscript=false
"""JSON-RPC dispatch surface (internal/mcp/server.py) — ADR 0051 §8.

Handshake methods, notifications, and the §13 per-grant rate window —
all pure logic, no Postgres. Tool handlers are not exercised here; they
need a live grant and are covered under tests/api/.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from internal.cache import get_rate_limiter
from internal.mcp import server
from internal.mcp.errors import ToolRefusal


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        claims=SimpleNamespace(
            user_id=uuid.uuid4(),
            company_id=uuid.uuid4(),
            grant_id=uuid.uuid4(),
            scopes=["knowledge:read"],
        ),
        scopes={"knowledge:read"},
    )


def _req(method: str, params: dict | None = None, rpc_id=1) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}


@pytest.mark.asyncio
async def test_initialize_returns_handshake_result():
    res = await server.dispatch(_ctx(), _req("initialize"))
    result = res["result"]
    assert result["protocolVersion"] == server.PROTOCOL_VERSION
    assert result["serverInfo"]["name"]
    assert "tools" in result["capabilities"]


@pytest.mark.asyncio
async def test_initialize_keeps_a_supported_client_version():
    res = await server.dispatch(_ctx(), _req("initialize", {"protocolVersion": "2025-06-18"}))
    assert res["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.asyncio
async def test_initialize_never_echoes_an_unsupported_version():
    res = await server.dispatch(_ctx(), _req("initialize", {"protocolVersion": "2024-11-05"}))
    assert res["result"]["protocolVersion"] == server.PROTOCOL_VERSION


@pytest.mark.asyncio
async def test_ping_returns_empty_result():
    res = await server.dispatch(_ctx(), _req("ping"))
    assert res == {"jsonrpc": "2.0", "id": 1, "result": {}}


@pytest.mark.asyncio
async def test_unknown_method_is_method_not_found():
    res = await server.dispatch(_ctx(), _req("resources/list"))
    assert res["error"]["code"] == server.RPC_METHOD_NOT_FOUND


@pytest.mark.asyncio
async def test_notification_returns_none():
    body = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert await server.dispatch(_ctx(), body) is None


@pytest.mark.asyncio
async def test_batch_body_is_invalid_request():
    """MCP dropped JSON-RPC batching in 2025-06-18 — arrays are refused."""
    body = [_req("initialize", rpc_id=1), _req("ping", rpc_id=2)]
    res = await server.dispatch(_ctx(), body)
    assert res["error"]["code"] == server.RPC_INVALID_REQUEST
    assert res["id"] is None


@pytest.mark.asyncio
async def test_non_rpc_body_is_invalid_request():
    res = await server.dispatch(_ctx(), {"hello": "world"})
    assert res["error"]["code"] == server.RPC_INVALID_REQUEST


@pytest.mark.asyncio
async def test_rate_window_allows_then_refuses(monkeypatch):
    ctx = _ctx()
    await get_rate_limiter().reset()
    for _ in range(server.RATE_LIMIT_MUTATING):
        await server._check_grant_rate(ctx, "start_post_draft")
    with pytest.raises(ToolRefusal) as exc:
        await server._check_grant_rate(ctx, "start_post_draft")
    assert exc.value.reason == "rate_limited"


@pytest.mark.asyncio
async def test_rate_window_ignores_read_tools():
    ctx = _ctx()
    await get_rate_limiter().reset()
    for _ in range(server.RATE_LIMIT_MUTATING + 5):
        await server._check_grant_rate(ctx, "get_post_draft")


@pytest.mark.asyncio
async def test_rate_window_is_per_grant():
    ctx_a, ctx_b = _ctx(), _ctx()
    await get_rate_limiter().reset()
    for _ in range(server.RATE_LIMIT_MUTATING):
        await server._check_grant_rate(ctx_a, "revise_post_draft")
    await server._check_grant_rate(ctx_b, "revise_post_draft")  # no raise
