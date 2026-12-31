"""ADR 0036: a direction change writes a new script and plan before Execute."""

from __future__ import annotations

import uuid

import pytest
from langchain_core.messages import AIMessage

from internal.llm.router import LlmProviderError
from internal.memory import repos
from internal.memory.models import Session
from internal.session import agent as SA
from internal.session import nodes as N
from internal.session.graph import set_session_graph
from tests.api.helpers import auth_header, register_user, seed_preview_session
from tests.unit.lc_fakes import _ScriptedChat


def _no_live_llm(*_args, **_kwargs):
    """Raise at model resolve — research/execute sub-agents catch and fall back."""
    raise LlmProviderError("no live LLM in test")


async def _no_typed_parse(*_args, **_kwargs):
    """Parse miss — propose_angles / plan_image take their offline fallback."""
    return


async def _no_text(*_args, **_kwargs):
    return None

DIRECTION = "唔要黃色雨傘，改成藍色天空"


async def _passing_reviewer(state: dict) -> dict:
    return {
        "reviewer_passed": True,
        "reviewer_feedback": "",
        "review_attempts": int(state.get("review_attempts") or 0),
    }


async def _skip_research(_state: dict) -> dict:
    return {"research_rule_pass": False, "research": {"need_facts": False}}


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id}],
    )


@pytest.mark.asyncio
async def test_reviewer_retry_keeps_image_pipeline(
    client, db_session, monkeypatch
) -> None:
    """A reviewer-reject caption fix must not drop the pending image.

    Regression (prod session ca0d0471): ``edit_copy`` mapped
    ``EditOut.need_image`` — "does this edit change the picture" — straight
    onto the graph's "draft still owes an image" flag, so a reviewer-retry
    landed ``persist_preview`` with ``image_url=None`` and empty media.
    """
    calls = {"review": 0}

    async def _fail_once_reviewer(state: dict) -> dict:
        calls["review"] += 1
        passed = calls["review"] > 1
        return {
            "reviewer_passed": passed,
            "reviewer_feedback": "" if passed else "縮短 caption",
            "review_attempts": int(state.get("review_attempts") or 0),
        }

    # ADR 0064: the scripted agent drives the tool loop; the harness
    # sub-agents resolve no live model so every tool takes its fallback path.
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "complete_text", _no_text)
    monkeypatch.setattr("internal.session.harness.live_lc_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.live_lc_chat_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.run_typed", _no_typed_parse)
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "placeholder")
    monkeypatch.setattr(N, "reviewer", _fail_once_reviewer)
    monkeypatch.setattr(N, "fast_rule_checker", _skip_research)
    SA.set_agent_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    _tool_call(
                        "submit_angles",
                        {"angles": ["凍美式日常", "返工提神"], "summary": "凍美式 IG post"},
                        "p1",
                    ),
                    AIMessage("揀個角度先"),
                    _tool_call(
                        "save_draft",
                        {"caption": "返工飲杯凍美式醒神", "hashtags": ["#凍美式"]},
                        "d1",
                    ),
                    AIMessage("寫緊個稿"),
                    _tool_call(
                        "save_draft",
                        {
                            "caption": "返工一杯凍美式即刻醒",
                            "hashtags": ["#凍美式"],
                            "need_image": False,
                        },
                        "e1",
                    ),
                    AIMessage("改緊"),
                    _tool_call(
                        "submit_image_plan",
                        {"format": "single", "prompt": "iced americano on office desk"},
                        "i1",
                    ),
                    AIMessage("規劃緊圖"),
                ]
            )
        )
    )
    set_session_graph(None)

    data = await register_user(client)
    headers = auth_header(data["access_token"])
    company_id = data["user"]["organizations"][0]["id"]

    try:
        created = await client.post(
            "/api/sessions", headers=headers, json={"company_id": company_id}
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]

        brief = await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": "幫我做一個凍美式 IG post"},
        )
        assert brief.status_code == 200, brief.text
        assert brief.json()["interrupted"] is True
        assert any(
            ev["type"] == "draft.awaiting_angle_pick"
            for ev in brief.json()["events"]
        )

        picked = await client.post(
            f"/api/sessions/{session_id}/choose-angle",
            headers=headers,
            json={"angle_index": 0},
        )
        assert picked.status_code == 200, picked.text
        assert calls["review"] == 2
        assert picked.json()["interrupted"] is True
        assert any(
            ev["type"] == "draft.awaiting_image_ok"
            for ev in picked.json()["events"]
        )

        done = await client.post(
            f"/api/sessions/{session_id}/resume-image",
            headers=headers,
            json={},
        )
        assert done.status_code == 200, done.text
        assert done.json()["interrupted"] is False
        preview = next(
            ev for ev in done.json()["events"] if ev["type"] == "preview.updated"
        )
        assert preview["data"]["image_url"]
        assert preview["data"]["media"]

        db_session.expire_all()
        final = await repos.get_latest_preview_draft(
            db_session, uuid.UUID(session_id)
        )
        assert final is not None
        assert final.image_url
        assert final.media_ids
    finally:
        SA.set_agent_model_override(None)
        set_session_graph(None)


@pytest.mark.asyncio
async def test_chat_direction_change_stages_script_then_execute(
    client, db_session, monkeypatch
) -> None:
    # ADR 0064: scripted agent; direction change → revise_draft → plan_image.
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "complete_text", _no_text)
    monkeypatch.setattr("internal.session.harness.live_lc_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.live_lc_chat_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.run_typed", _no_typed_parse)
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "placeholder")
    monkeypatch.setattr(N, "reviewer", _passing_reviewer)
    monkeypatch.setattr(N, "fast_rule_checker", _skip_research)
    SA.set_agent_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    _tool_call(
                        "save_draft",
                        {"caption": "藍色天空下出發，心情即刻開晒", "hashtags": ["#香港"]},
                        "e1",
                    ),
                    AIMessage("改緊"),
                    _tool_call(
                        "submit_image_plan",
                        {"format": "single", "prompt": "blue sky, no yellow umbrella"},
                        "i1",
                    ),
                    AIMessage("規劃緊圖"),
                ]
            )
        )
    )
    set_session_graph(None)

    data = await register_user(client)
    headers = auth_header(data["access_token"])
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session, user_id=user_id, company_id=company_id
    )

    try:
        posted = await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": DIRECTION},
        )
        assert posted.status_code == 200, posted.text
        body = posted.json()
        assert body["interrupted"] is True
        preview = next(ev for ev in body["events"] if ev["type"] == "preview.updated")
        assert "藍色天空" in preview["data"]["copy"]["caption"]
        assert preview["data"]["revision"] >= 2

        db_session.expire_all()
        draft = await repos.get_latest_preview_draft(db_session, session_id)
        assert draft is not None
        pending_revision = draft.revision
        assert "藍色天空" in (draft.copy or {}).get("caption", "")
        assert draft.image_plan
        session = await db_session.get(Session, session_id)
        assert session is not None
        assert (session.state or {}).get("awaiting_image_ok") is True

        hydrated = await client.get(
            f"/api/sessions/{session_id}/messages", headers=headers
        )
        assert hydrated.status_code == 200, hydrated.text
        assert hydrated.json()["awaiting_image_ok"] is True
        assert hydrated.json()["recommended_image_format"] == "single"

        mismatch = await client.post(
            f"/api/sessions/{session_id}/resume-image",
            headers=headers,
            json={"image_format": "comic_4panel"},
        )
        assert mismatch.status_code == 400, mismatch.text

        db_session.expire_all()
        still = await repos.get_latest_preview_draft(db_session, session_id)
        assert still is not None
        assert "藍色天空" in (still.copy or {}).get("caption", "")

        executed = await client.post(
            f"/api/sessions/{session_id}/resume-image",
            headers=headers,
            json={},
        )
        assert executed.status_code == 200, executed.text
        done = executed.json()
        assert done["interrupted"] is False
        preview_done = next(
            ev for ev in done["events"] if ev["type"] == "preview.updated"
        )
        assert "藍色天空" in preview_done["data"]["copy"]["caption"]
        assert preview_done["data"]["image_url"]

        db_session.expire_all()
        final = await repos.get_latest_preview_draft(db_session, session_id)
        assert final is not None
        assert final.revision > pending_revision
        assert "藍色天空" in (final.copy or {}).get("caption", "")
        assert final.image_url
    finally:
        SA.set_agent_model_override(None)
        set_session_graph(None)


@pytest.mark.asyncio
async def test_chat_caption_only_while_parked_keeps_plan(
    client, db_session, monkeypatch
) -> None:
    """Caption-only Send stays on Discard | Execute and does not rewrite the plan."""
    # ADR 0064: direction change → revise_draft + plan_image → park; then the
    # caption-only Send re-parks through revise_draft → hold_locked_plan.
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "complete_text", _no_text)
    monkeypatch.setattr("internal.session.harness.live_lc_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.live_lc_chat_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.run_typed", _no_typed_parse)
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "placeholder")
    monkeypatch.setattr(N, "reviewer", _passing_reviewer)
    monkeypatch.setattr(N, "fast_rule_checker", _skip_research)
    SA.set_agent_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    _tool_call(
                        "save_draft",
                        {"caption": "藍色天空下出發，心情即刻開晒", "hashtags": ["#香港"]},
                        "e1",
                    ),
                    AIMessage("改緊"),
                    _tool_call(
                        "submit_image_plan",
                        {"format": "single", "prompt": "blue sky, no yellow umbrella"},
                        "i1",
                    ),
                    AIMessage("規劃緊圖"),
                    _tool_call(
                        "save_draft",
                        {
                            "caption": "改成短啲嘅藍色天空文案",
                            "hashtags": ["#香港"],
                            "need_image": False,
                        },
                        "e2",
                    ),
                    AIMessage("改緊"),
                ]
            )
        )
    )
    set_session_graph(None)

    data = await register_user(client)
    headers = auth_header(data["access_token"])
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session, user_id=user_id, company_id=company_id
    )

    try:
        parked = await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": DIRECTION},
        )
        assert parked.status_code == 200, parked.text
        assert parked.json()["interrupted"] is True

        db_session.expire_all()
        pending = await repos.get_latest_preview_draft(db_session, session_id)
        assert pending is not None
        locked_plan = dict(pending.image_plan or {})
        locked_revision = pending.revision
        assert locked_plan

        edited = await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": "改成短啲"},
        )
        assert edited.status_code == 200, edited.text
        body = edited.json()
        assert body["interrupted"] is True
        preview = next(ev for ev in body["events"] if ev["type"] == "preview.updated")
        assert "改成短啲" in preview["data"]["copy"]["caption"]
        assert preview["data"]["revision"] > locked_revision

        db_session.expire_all()
        latest = await repos.get_latest_preview_draft(db_session, session_id)
        assert latest is not None
        assert latest.revision > locked_revision
        assert "改成短啲" in (latest.copy or {}).get("caption", "")
        assert dict(latest.image_plan or {}) == locked_plan
        session = await db_session.get(Session, session_id)
        assert session is not None
        assert (session.state or {}).get("awaiting_image_ok") is True

        stopped = await client.post(f"/api/sessions/{session_id}/stop", headers=headers)
        assert stopped.status_code == 200, stopped.text
        restored = stopped.json()["preview"]
        assert restored["revision"] == 1
        assert restored["copy"]["caption"] == "seed"
        assert "改成短啲" not in restored["copy"]["caption"]
    finally:
        SA.set_agent_model_override(None)
        set_session_graph(None)


@pytest.mark.asyncio
async def test_chat_direction_discard_restores_accepted_preview(
    client, db_session, monkeypatch
) -> None:
    """Chat pending revision N+1 → Discard → revision N caption and image."""
    # ADR 0064: scripted agent; direction change → revise_draft → plan_image → park.
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "complete_text", _no_text)
    monkeypatch.setattr("internal.session.harness.live_lc_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.live_lc_chat_model", _no_live_llm)
    monkeypatch.setattr("internal.session.harness.run_typed", _no_typed_parse)
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "placeholder")
    monkeypatch.setattr(N, "reviewer", _passing_reviewer)
    monkeypatch.setattr(N, "fast_rule_checker", _skip_research)
    SA.set_agent_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    _tool_call(
                        "save_draft",
                        {"caption": "藍色天空下出發，心情即刻開晒", "hashtags": ["#香港"]},
                        "e1",
                    ),
                    AIMessage("改緊"),
                    _tool_call(
                        "submit_image_plan",
                        {"format": "single", "prompt": "blue sky, no yellow umbrella"},
                        "i1",
                    ),
                    AIMessage("規劃緊圖"),
                ]
            )
        )
    )
    set_session_graph(None)

    data = await register_user(client)
    headers = auth_header(data["access_token"])
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session, user_id=user_id, company_id=company_id
    )

    try:
        posted = await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": DIRECTION},
        )
        assert posted.status_code == 200, posted.text
        pending = next(
            ev for ev in posted.json()["events"] if ev["type"] == "preview.updated"
        )
        assert pending["data"]["revision"] > 1
        assert "藍色天空" in pending["data"]["copy"]["caption"]

        stopped = await client.post(f"/api/sessions/{session_id}/stop", headers=headers)
        assert stopped.status_code == 200, stopped.text
        body = stopped.json()
        assert body["awaiting_image_ok"] is False
        preview = body["preview"]
        assert preview["revision"] == 1
        assert preview["copy"]["caption"] == "seed"
        assert "藍色天空" not in preview["copy"]["caption"]
        assert preview["image_url"] == "placeholder://seed"
        assert preview["media"][0]["url"] == "placeholder://seed"

        db_session.expire_all()
        restored = await repos.get_latest_preview_draft(db_session, session_id)
        assert restored is not None
        assert restored.revision == 1
        assert (restored.copy or {}).get("caption") == "seed"
    finally:
        SA.set_agent_model_override(None)
        set_session_graph(None)


@pytest.mark.asyncio
async def test_discard_pending_direction_restores_accepted_caption(
    client, db_session, monkeypatch
) -> None:
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    data = await register_user(client)
    headers = auth_header(data["access_token"])
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session, user_id=user_id, company_id=company_id
    )

    listed = await client.get(f"/api/sessions/{session_id}/media", headers=headers)
    image_id = listed.json()["media"][0]["id"]
    patched = await client.patch(
        f"/api/sessions/{session_id}/media/{image_id}/plan",
        headers=headers,
        json={
            "plan": {
                "prompt": "blue sky, no yellow umbrella",
                "format": "single",
                "style": "clean",
            }
        },
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["awaiting_image_ok"] is True
    assert "blue sky" in patched.json()["copy"]["caption"]

    db_session.expire_all()
    pending = await repos.get_latest_preview_draft(db_session, session_id)
    assert pending is not None
    assert pending.revision == 2
    assert "blue sky" in (pending.copy or {}).get("caption", "")

    stopped = await client.post(f"/api/sessions/{session_id}/stop", headers=headers)
    assert stopped.status_code == 200, stopped.text
    body = stopped.json()
    assert body["status"] == "cancelled"
    assert body["awaiting_image_ok"] is False
    preview = body["preview"]
    assert preview["revision"] == 1
    assert preview["copy"]["caption"] == "seed"
    assert preview["image_url"] == "placeholder://seed"
    assert preview["media"][0]["url"] == "placeholder://seed"
    assert preview["media"][0]["status"] == "ready"

    db_session.expire_all()
    restored = await repos.get_latest_preview_draft(db_session, session_id)
    assert restored is not None
    assert restored.revision == 1
    assert (restored.copy or {}).get("caption") == "seed"
    session = await db_session.get(Session, session_id)
    assert session is not None
    assert (session.state or {}).get("revision") == 1
    assert ((session.state or {}).get("draft") or {}).get("caption") == "seed"
    assert (session.state or {}).get("image_url") == "placeholder://seed"
    assert (session.state or {}).get("awaiting_image_ok") is False


@pytest.mark.asyncio
async def test_edit_format_change_then_execute(client, db_session, monkeypatch) -> None:
    monkeypatch.setattr("internal.llm.router.has_llm_credentials", lambda: False)
    monkeypatch.setattr(N, "has_llm_credentials", lambda: False)
    set_session_graph(None)

    data = await register_user(client)
    headers = auth_header(data["access_token"])
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session, user_id=user_id, company_id=company_id
    )

    try:
        listed = await client.get(f"/api/sessions/{session_id}/media", headers=headers)
        image_id = listed.json()["media"][0]["id"]
        comic = await client.patch(
            f"/api/sessions/{session_id}/media/{image_id}/plan",
            headers=headers,
            json={
                "plan": {
                    "format": "comic_4panel",
                    "prompt": "4-panel comic about a blue sky",
                    "composition": "2x2 comic grid",
                    "style": "clean line comic",
                    "panels": [
                        {"index": 1, "beat": "hook"},
                        {"index": 2, "beat": "friction"},
                        {"index": 3, "beat": "peak"},
                        {"index": 4, "beat": "remedy"},
                    ],
                }
            },
        )
        assert comic.status_code == 200, comic.text
        body = comic.json()
        assert body["awaiting_image_ok"] is True
        assert "4格漫畫" in body["copy"]["caption"]
        assert body["media"][0]["format"] == "comic_4panel"

        db_session.expire_all()
        pending = await repos.get_latest_preview_draft(db_session, session_id)
        assert pending is not None
        assert "4格漫畫" in (pending.copy or {}).get("caption", "")

        executed = await client.post(
            f"/api/sessions/{session_id}/resume-image",
            headers=headers,
            json={"image_format": "comic_4panel"},
        )
        assert executed.status_code == 200, executed.text
        done = executed.json()
        assert done["interrupted"] is False
        preview = next(ev for ev in done["events"] if ev["type"] == "preview.updated")
        assert "4格漫畫" in preview["data"]["copy"]["caption"]
        assert preview["data"]["image_url"]
    finally:
        set_session_graph(None)
