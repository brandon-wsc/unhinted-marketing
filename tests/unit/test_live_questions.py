# pyright: reportArgumentType=false
"""Unit tests for C2 Live Question lazy on-read fast path (ADR 0078)."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cmd.api.routes.questions import _merge_live_and_scheduled
from internal.llm.router import LlmProviderError, ModelTier
from internal.perception import live_questions as LQ
from schemas.perception import RecommendedQuestionItem


def _company() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="豆豆咖啡",
        slug="doudou-coffee",
        profile={"category": "咖啡", "roast_level": 1},
    )


def _breaking_signal(
    *,
    signal_id: str = "hko_warning:WTCSGNL:TC8NE",
    state_hash: str = "abcdef1234567890",
    title: str = "八號東北烈風或暴風信號生效",
    expires_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        signal_id=signal_id,
        source="hko_warning",
        track="breaking",
        status="active",
        state_hash=state_hash,
        title=title,
        url=None,
        excerpt="八號風球現正生效，全港停工停課",
        metrics={
            "fact_summary": "八號東北烈風或暴風信號現正生效",
            "implied_public_mood": "困喺屋企打風，想飲杯熱咖啡",
            "trigger_window": "即時生效",
        },
        expires_at=expires_at or (datetime.now(UTC) + timedelta(hours=6)),
    )


@pytest.fixture(autouse=True)
def _reset_inflight_live_questions():
    LQ.clear_inflight_live_questions()
    yield
    LQ.clear_inflight_live_questions()


@asynccontextmanager
async def _noop_scope(_db, _company_id):
    yield


@pytest.mark.asyncio
async def test_no_active_breaking_signals_returns_empty_with_zero_llm_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm_mock = AsyncMock()
    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "complete_json", llm_mock)

    items = await LQ.resolve_live_questions(AsyncMock(), _company())
    assert items == []
    llm_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_hit_returns_cached_item_with_zero_llm_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = _breaking_signal()
    cached_item = {
        "id": "live:hko_warning:WTCSGNL:TC8NE:abcdef12",
        "text": "八號風球困喺屋企，幫我出個熱咖啡 post？",
        "rationale": "打風屋企場景",
        "source_signal_ids": [sig.signal_id],
        "persona_slug": None,
    }
    llm_mock = AsyncMock()
    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[sig]))
    monkeypatch.setattr(
        LQ,
        "get_live_questions_map",
        AsyncMock(return_value={(sig.signal_id, sig.state_hash): [cached_item]}),
    )
    monkeypatch.setattr(LQ, "complete_json", llm_mock)

    items = await LQ.resolve_live_questions(AsyncMock(), _company())
    assert len(items) == 1
    assert items[0].text == cached_item["text"]
    assert items[0].source_signal_ids == [sig.signal_id]
    llm_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_miss_runs_product_match_and_cheap_llm_and_upserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = _breaking_signal()
    company = _company()
    db = AsyncMock()
    seen_llm: dict = {}
    upsert_mock = AsyncMock()

    async def fake_complete_json(**kwargs):
        seen_llm.update(kwargs)
        return json.dumps(
            {
                "question": {
                    "text": "八號波困喺屋企，點用燕麥拿鐵出個輕鬆 post？",
                    "rationale": "打風居家口渴",
                    "persona_slug": "office",
                }
            }
        )

    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[sig]))
    monkeypatch.setattr(LQ, "get_live_questions_map", AsyncMock(return_value={}))
    monkeypatch.setattr(
        LQ,
        "list_personas",
        AsyncMock(return_value=[SimpleNamespace(slug="office", name="上班族", profile={})]),
    )
    monkeypatch.setattr(
        LQ,
        "list_products",
        AsyncMock(
            return_value=[SimpleNamespace(name="燕麥拿鐵", search_document="熱咖啡 居家")]
        ),
    )
    monkeypatch.setattr(LQ, "company_llm_scope", _noop_scope)
    monkeypatch.setattr(LQ, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(LQ, "complete_json", fake_complete_json)
    monkeypatch.setattr(LQ, "upsert_live_questions", upsert_mock)

    items = await LQ.resolve_live_questions(db, company)
    assert len(items) == 1
    assert items[0].id == f"live:{sig.signal_id}:abcdef12"
    assert items[0].source_signal_ids == [sig.signal_id]
    assert items[0].persona_slug == "office"
    assert seen_llm["tier"] is ModelTier.CHEAP
    assert "燕麥拿鐵" in seen_llm["user"]
    assert "八號東北烈風或暴風信號現正生效" in seen_llm["user"]
    upsert_mock.assert_awaited_once()
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_timeout_soft_fails_inline_and_persists_in_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = _breaking_signal()
    company = _company()
    gate = asyncio.Event()
    bg_db = AsyncMock()
    upsert_mock = AsyncMock()

    @asynccontextmanager
    async def fake_open_session():
        yield bg_db

    async def slow_llm(**_kwargs):
        await gate.wait()
        return json.dumps(
            {
                "question": {
                    "text": "八號波困喺屋企，幫我出個熱咖啡 post？",
                    "rationale": "打風屋企場景",
                }
            }
        )

    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[sig]))
    monkeypatch.setattr(LQ, "get_live_questions_map", AsyncMock(return_value={}))
    monkeypatch.setattr(LQ, "list_personas", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "list_products", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "company_llm_scope", _noop_scope)
    monkeypatch.setattr(LQ, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(LQ, "complete_json", slow_llm)
    monkeypatch.setattr(LQ, "open_session", fake_open_session)
    monkeypatch.setattr(LQ, "upsert_live_questions", upsert_mock)

    items = await LQ.resolve_live_questions(AsyncMock(), company, timeout_seconds=0.01)
    assert items == []
    upsert_mock.assert_not_awaited()

    gate.set()
    await asyncio.gather(*list(LQ._bg_persisters.values()))
    upsert_mock.assert_awaited_once()
    bg_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_cache_miss_deduplicates_inflight_llm_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = _breaking_signal()
    company = _company()
    gate = asyncio.Event()
    calls = 0

    async def slow_llm(**_kwargs):
        nonlocal calls
        calls += 1
        await gate.wait()
        return json.dumps({"question": {"text": "八號風球即時 post"}})

    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[sig]))
    monkeypatch.setattr(LQ, "get_live_questions_map", AsyncMock(return_value={}))
    monkeypatch.setattr(LQ, "list_personas", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "list_products", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "company_llm_scope", _noop_scope)
    monkeypatch.setattr(LQ, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(LQ, "complete_json", slow_llm)
    monkeypatch.setattr(LQ, "upsert_live_questions", AsyncMock())

    t1 = asyncio.create_task(LQ.resolve_live_questions(AsyncMock(), company, timeout_seconds=0.5))
    t2 = asyncio.create_task(LQ.resolve_live_questions(AsyncMock(), company, timeout_seconds=0.5))
    await asyncio.sleep(0.02)
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert calls == 1
    assert len(r1) == 1
    assert len(r2) == 1


@pytest.mark.asyncio
async def test_llm_error_soft_fails_and_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    sig = _breaking_signal()
    monkeypatch.setattr(LQ, "list_active_breaking_signals", AsyncMock(return_value=[sig]))
    monkeypatch.setattr(LQ, "get_live_questions_map", AsyncMock(return_value={}))
    monkeypatch.setattr(LQ, "list_personas", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "list_products", AsyncMock(return_value=[]))
    monkeypatch.setattr(LQ, "company_llm_scope", _noop_scope)
    monkeypatch.setattr(LQ, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(
        LQ,
        "complete_json",
        AsyncMock(side_effect=LlmProviderError("rate limited")),
    )

    items = await LQ.resolve_live_questions(AsyncMock(), _company())
    assert items == []


def test_merge_live_and_scheduled_prepends_and_dedupes() -> None:
    live = [
        RecommendedQuestionItem(
            id="live:sig-t8:abcd1234",
            text="八號風球即時 post",
            source_signal_ids=["sig-t8"],
        )
    ]
    scheduled = [
        {"id": "q1", "text": "舊 T8", "source_signal_ids": ["sig-t8"]},
        {"id": "q2", "text": "復活節長假期", "source_signal_ids": ["sig-easter"]},
    ]
    merged_q, merged_sids = _merge_live_and_scheduled(live, scheduled, ["sig-t8", "sig-easter"])
    assert [q.id for q in merged_q] == ["live:sig-t8:abcd1234", "q2"]
    assert merged_sids == ["sig-t8", "sig-easter"]
