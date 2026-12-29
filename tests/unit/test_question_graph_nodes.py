# pyright: reportArgumentType=false
"""Question worker graph nodes — 3-step zero-Tavily pipeline, mocked LLM / repos."""

from __future__ import annotations

import inspect
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from internal.perception.question_graph import nodes as Q
from internal.perception.question_graph.graph import build_question_graph
from internal.perception.question_graph.prompts import COMPOSE_SYSTEM


def _sig(
    sid: str,
    title: str,
    *,
    source: str = "google_news_hk",
    track: str = "rss",
    excerpt: str = "",
    fact_summary: str = "",
    implied_public_mood: str = "",
    trigger_window: str | None = None,
) -> dict:
    metrics: dict = {}
    if fact_summary:
        metrics["fact_summary"] = fact_summary
    if implied_public_mood:
        metrics["implied_public_mood"] = implied_public_mood
    if trigger_window:
        metrics["trigger_window"] = trigger_window
    return {
        "signal_id": sid,
        "source": source,
        "track": track,
        "title": title,
        "url": None,
        "excerpt": excerpt,
        "metrics": metrics,
        "fact_summary": fact_summary or excerpt or title,
        "implied_public_mood": implied_public_mood,
        "trigger_window": trigger_window,
    }


def _row(
    sid: str,
    title: str,
    *,
    source: str = "google_news_hk",
    track: str = "rss",
    excerpt: str = "",
    metrics: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        signal_id=sid,
        source=source,
        track=track,
        title=title,
        url=None,
        excerpt=excerpt,
        metrics=metrics or {},
    )


def _state(**extra):
    state = {
        "run_id": "11111111-1111-1111-1111-111111111111",
        "company_id": "22222222-2222-2222-2222-222222222222",
        "company_name": "豆豆咖啡",
        "company_slug": "doudou-coffee",
        "profile": {"category": "咖啡"},
        "voice": {"craft": "hk_social_editor", "roast_level": 1, "locale": "zh-HK"},
        "audience": [{"slug": "office", "label": "上班族", "hook": "下午茶"}],
        "product_names": ["燕麥拿鐵"],
        "recent_texts": [],
        "recent_signal_ids": [],
        "quality_flags": [],
    }
    state.update(extra)
    return state


@pytest.fixture
def no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Q, "has_llm_credentials", lambda: False)


def test_pipeline_is_three_steps_with_zero_tavily() -> None:
    assert [name for name, _fn in Q.PIPELINE] == [
        "select_signals",
        "product_match",
        "compose_questions",
    ]
    src = inspect.getsource(Q)
    assert not hasattr(Q, "search_tavily")
    assert "internal.perception.tavily" not in src


def test_question_graph_compiles() -> None:
    graph = build_question_graph()
    assert graph is not None


@pytest.mark.asyncio
async def test_select_signals_uses_timing_sources_and_triggers_ingest_when_thin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    cal_mock = AsyncMock(return_value={})
    rss_mock = AsyncMock(return_value={})
    distinct_titles = [
        "香港咖啡節",
        "周末市集",
        "中環快閃店",
        "九龍灣夜市",
        "行山路線",
        "茶餐廳文化",
    ]
    after_rows = [
        _row(f"s{i}", title, source="google_news_hk", track="rss")
        for i, title in enumerate(distinct_titles)
    ]

    async def fake_list(_db, **kwargs):
        calls.append(kwargs)
        return [] if len(calls) == 1 else after_rows

    monkeypatch.setattr(Q, "get_db", lambda: AsyncMock())
    monkeypatch.setattr(Q, "list_top_signals", fake_list)
    monkeypatch.setattr(Q, "ingest_official_calendar", cal_mock)
    monkeypatch.setattr(Q, "ingest_rss_news", rss_mock)
    monkeypatch.setattr(Q, "list_companies", AsyncMock(return_value=[]))

    out = await Q.select_signals(_state())
    assert calls[0]["sources"] == list(Q.TIMING_SOURCES)
    assert "tavily" not in calls[0]["sources"]
    cal_mock.assert_awaited_once()
    rss_mock.assert_awaited_once()
    assert len(out["selected"]) == 6


@pytest.mark.asyncio
async def test_select_signals_isolates_ingest_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Q, "get_db", lambda: AsyncMock())
    monkeypatch.setattr(Q, "list_top_signals", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        Q, "ingest_official_calendar", AsyncMock(side_effect=RuntimeError("1823 down"))
    )
    monkeypatch.setattr(Q, "ingest_rss_news", AsyncMock(side_effect=RuntimeError("rss down")))
    monkeypatch.setattr(Q, "list_companies", AsyncMock(return_value=[]))

    out = await Q.select_signals(_state())
    assert out["selected"] == []
    assert "calendar_ingest_failed" in out["quality_flags"]
    assert "rss_ingest_failed" in out["quality_flags"]


@pytest.mark.asyncio
async def test_select_signals_blocks_named_org_and_celeb_and_caps_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = SimpleNamespace(name="對手茶飲")
    rows = [
        _row("s-rival", "對手茶飲推出新品"),
        _row("s-celeb", "某明星緋聞"),
        _row("s-ip", "Chiikawa 展覽1"),
        _row("s-coffee1", "香港咖啡節 展覽"),
        _row("s-coffee2", "香港咖啡節 聯乘"),
        _row("s-cal", "Black Friday 購物季", source="hk_festival", track="calendar"),
    ]
    monkeypatch.setattr(Q, "get_db", lambda: AsyncMock())
    monkeypatch.setattr(Q, "list_top_signals", AsyncMock(return_value=rows))
    monkeypatch.setattr(Q, "list_companies", AsyncMock(return_value=[other]))

    out = await Q.select_signals(_state())
    ids = [s["signal_id"] for s in out["selected"]]
    assert "s-rival" not in ids
    assert "s-celeb" not in ids
    assert "s-ip" not in ids
    assert "s-cal" in ids
    # Calendar signal ranked ahead of RSS
    assert ids[0] == "s-cal"
    # Cluster cap keeps at most one coffee-festival variant
    coffee_hits = [sid for sid in ids if sid.startswith("s-coffee")]
    assert len(coffee_hits) == 1
    assert "org_mentions_blocked" in out["quality_flags"]
    assert "no_bridge_ip_blocked" in out["quality_flags"]


@pytest.mark.asyncio
async def test_select_signals_cold_start_diversity(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _row("s-rss", "周末好去處", source="google_news_hk", track="rss"),
        _row("s-cal", "清明節長假期", source="hk_holiday", track="calendar"),
        _row("s-r2", "香港夜市", source="google_news_hk", track="rss"),
        _row("s-r3", "茶餐廳文化", source="google_news_hk", track="rss"),
        _row("s-r4", "行山路線", source="google_news_hk", track="rss"),
    ]
    monkeypatch.setattr(Q, "get_db", lambda: AsyncMock())
    monkeypatch.setattr(Q, "list_top_signals", AsyncMock(return_value=rows))
    monkeypatch.setattr(Q, "list_companies", AsyncMock(return_value=[]))

    out = await Q.select_signals(
        _state(company_name="", profile={}, product_names=[], audience=[])
    )
    assert out["selected"][0]["signal_id"] == "s-cal"
    assert "cold_start_diversity" in out["quality_flags"]


@pytest.mark.asyncio
async def test_product_match_attaches_org_products(monkeypatch: pytest.MonkeyPatch) -> None:
    products = [
        SimpleNamespace(name="燕麥拿鐵", search_document="咖啡 下午茶"),
        SimpleNamespace(name="手沖掛耳包", search_document="露營 行山"),
    ]
    monkeypatch.setattr(Q, "get_db", lambda: AsyncMock())
    monkeypatch.setattr(Q, "list_products", AsyncMock(return_value=products))

    out = await Q.product_match(
        _state(
            selected=[
                _sig(
                    "s-coffee",
                    "香港咖啡節",
                    fact_summary="周末咖啡展",
                    implied_public_mood="上班族下午茶想歎杯好咖啡",
                ),
                _sig("s-other", "完全無關話題"),
            ]
        )
    )
    by_id = {c["signal_id"]: c for c in out["matched"]}
    assert by_id["s-coffee"]["matched_products"] == ["燕麥拿鐵"]
    assert by_id["s-other"]["matched_products"] == []


@pytest.mark.asyncio
async def test_compose_passes_fact_summary_mood_and_matched_products(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Q, "has_llm_credentials", lambda: True)
    seen: dict = {}

    async def fake_complete_json(**kwargs):
        seen.update(kwargs)
        return json.dumps(
            {
                "questions": [
                    {
                        "id": "q-ok",
                        "text": "復活節請4放10，返工前點出個燕麥拿鐵 post？",
                        "source_signal_ids": ["s-cal"],
                    }
                ]
            }
        )

    monkeypatch.setattr(Q, "complete_json", fake_complete_json)
    cand = _sig(
        "s-cal",
        "復活節長假期",
        source="hk_holiday",
        track="calendar",
        fact_summary="請4放10攻略",
        implied_public_mood="打工仔已經心飛咗去旅行",
    )
    cand["matched_products"] = ["燕麥拿鐵"]
    await Q.compose_questions(_state(matched=[cand]))
    assert "請4放10攻略" in seen["user"]
    assert "打工仔已經心飛咗去旅行" in seen["user"]
    assert "燕麥拿鐵" in seen["user"]


@pytest.mark.asyncio
async def test_compose_skips_fake_signal_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Q, "has_llm_credentials", lambda: True)

    async def fake_complete_json(**_kwargs):
        return json.dumps(
            {
                "questions": [
                    {
                        "id": "q-fake",
                        "text": "跟呢個假 signal？",
                        "source_signal_ids": ["not-a-real-id"],
                    },
                    {
                        "id": "q-ok",
                        "text": "香港咖啡節可以點出？",
                        "source_signal_ids": ["s-coffee"],
                        "rationale": "場景夠近",
                    },
                ]
            }
        )

    monkeypatch.setattr(Q, "complete_json", fake_complete_json)
    out = await Q.compose_questions(_state(matched=[_sig("s-coffee", "香港咖啡節")]))
    ids = {q["id"] for q in out["questions"]}
    assert "q-fake" not in ids
    assert "q-ok" in ids
    assert out["used_signal_ids"] == ["s-coffee"]


@pytest.mark.asyncio
async def test_compose_dedupes_recent_texts_and_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Q, "has_llm_credentials", lambda: True)
    recent = "香港咖啡節可以點出？"

    async def fake_complete_json(**_kwargs):
        return json.dumps(
            {
                "questions": [
                    {"id": "q1", "text": recent, "source_signal_ids": ["s-coffee"]},
                    {
                        "id": "q2",
                        "text": "再問一次舊 signal？",
                        "source_signal_ids": ["s-old"],
                    },
                    {
                        "id": "q3",
                        "text": "燕麥拿鐵點樣夾長假期？",
                        "source_signal_ids": ["s-cal"],
                    },
                ]
            }
        )

    monkeypatch.setattr(Q, "complete_json", fake_complete_json)
    out = await Q.compose_questions(
        _state(
            matched=[
                _sig("s-coffee", "香港咖啡節"),
                _sig("s-old", "舊熱話"),
                _sig("s-cal", "清明節長假期", source="hk_holiday", track="calendar"),
            ],
            recent_texts=[recent],
            recent_signal_ids=["s-old"],
        )
    )
    ids = {q["id"] for q in out["questions"]}
    assert "q1" not in ids
    assert "q2" not in ids
    assert "q3" in ids


@pytest.mark.asyncio
async def test_compose_template_pad_uses_real_ids(no_llm: None) -> None:
    cand = [_sig("s-coffee", "香港咖啡節"), _sig("s-cal", "中秋正日", source="hk_festival", track="calendar")]
    out = await Q.compose_questions(_state(matched=cand))
    assert 1 <= len(out["questions"]) <= 2
    valid = {"s-coffee", "s-cal"}
    for q in out["questions"]:
        assert q["source_signal_ids"]
        assert set(q["source_signal_ids"]) <= valid
    assert "template_only" in out["quality_flags"]


@pytest.mark.asyncio
async def test_compose_caps_duplicate_topic_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Q, "has_llm_credentials", lambda: True)
    cands = [_sig(f"ck{i}", f"Chiikawa 展覽{i}") for i in range(5)]
    cands.append(_sig("s-coffee", "香港咖啡節"))

    async def fake_complete_json(**_kwargs):
        return json.dumps(
            {
                "questions": [
                    {
                        "id": f"q{i}",
                        "text": f"Chiikawa 展覽{i} 點出好？",
                        "source_signal_ids": [f"ck{i}"],
                    }
                    for i in range(5)
                ]
            }
        )

    monkeypatch.setattr(Q, "complete_json", fake_complete_json)
    out = await Q.compose_questions(_state(matched=cands))
    ck = [q for q in out["questions"] if "chiikawa" in q["text"].lower()]
    assert len(ck) <= 1


@pytest.mark.asyncio
async def test_execute_guarded_rolls_back_before_marking_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.perception.question_graph import runner as R

    fake_db = SimpleNamespace(rolled_back=False)
    finished: dict = {}

    async def fake_rollback() -> None:
        fake_db.rolled_back = True

    async def fake_get(_cls, run_id):
        assert fake_db.rolled_back
        return SimpleNamespace(id=run_id, status="running")

    async def fake_commit() -> None:
        pass

    fake_db.rollback = fake_rollback
    fake_db.get = fake_get
    fake_db.commit = fake_commit

    class _SessionCM:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *_exc):
            return False

    async def boom(*_a, **_k):
        raise RuntimeError("ingest boom")

    async def fake_finish(_db, _run, **kwargs):
        finished.update(kwargs)

    monkeypatch.setattr(R, "SessionLocal", lambda: _SessionCM())
    monkeypatch.setattr(R, "_execute", boom)
    monkeypatch.setattr(R, "finish_question_run", fake_finish)
    await R._execute_guarded(run_id=uuid.uuid4(), company_id=uuid.uuid4())
    assert fake_db.rolled_back
    assert finished["status"] == "failed"
    assert "ingest boom" in finished["error"]


def test_refresh_abandons_run_without_live_worker() -> None:
    from datetime import UTC, datetime, timedelta

    from internal.perception.question_graph import runner as R

    run_id = uuid.uuid4()
    zombie = SimpleNamespace(id=run_id, started_at=datetime.now(UTC) - timedelta(minutes=2))
    R._live_run_ids.discard(run_id)
    assert R._should_abandon(zombie, R.TRIGGER_REFRESH)
    R._live_run_ids.add(run_id)
    try:
        assert not R._should_abandon(zombie, R.TRIGGER_REFRESH)
    finally:
        R._live_run_ids.discard(run_id)


def test_compose_prompt_bans_mainland_traffic_jargon() -> None:
    assert "流量" in COMPOSE_SYSTEM
    assert "衝流量" in COMPOSE_SYSTEM
    assert "包裝成 IG Carousel" in COMPOSE_SYSTEM
    assert "like / follow" in COMPOSE_SYSTEM


def test_compose_prompt_keeps_voice_light_on_serious_topics() -> None:
    assert "Topic vs voice" in COMPOSE_SYSTEM
    assert "時事節目" in COMPOSE_SYSTEM
    assert "政策評論" in COMPOSE_SYSTEM
    assert "你覺得呢個制度公唔公平" in COMPOSE_SYSTEM
    assert "輕鬆小編" in COMPOSE_SYSTEM
    assert "政府通告" in COMPOSE_SYSTEM


def test_fallback_templates_are_unhinted_voice() -> None:
    joined = " ".join(Q.FALLBACK_TEMPLATES)
    assert "針對香港市場" not in joined
    assert "利用" not in joined
    assert "有畫面" in joined
    assert "板起塊面" in joined


def test_topic_key_collapses_ip_variants() -> None:
    assert Q.topic_key("Chiikawa 展覽") == Q.topic_key("Chiikawa 聯乘")
    assert Q.topic_key("Chiikawa 展覽") == "chiikawa"
