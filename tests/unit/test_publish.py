"""Publish adapter (ADR 0022) — stub + mocked Instagram Graph; no live Meta."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet

from internal.llm.keys import encrypt_key
from internal.memory import repos
from internal.memory.models import Session, SocialAccount, ToolReceipt
from internal.tools.publish import (
    ERROR_PERMISSION,
    ERROR_PLATFORM,
    ERROR_TOKEN_EXPIRED,
    FAILED_STATUS,
    PUBLISHED_STATUS,
    STUB_STATUS,
    PublishPreconditionError,
    classify_graph_error,
    compose_caption,
    execute_publish,
    publish_social_post,
)
from schemas.contracts import DraftCopy
from schemas.tools import PublishSocialPostRequest

IG_USER = "17841400000000"
TOKEN = "IGQW-long-lived-access-token"
IMAGE = "https://cdn.example/post.png"


def _req(**overrides: object) -> PublishSocialPostRequest:
    payload: dict = {
        "session_id": uuid.uuid4(),
        "approval_token": "token-ok-12",
        "idempotency_key": "idem-key-12",
        "draft_copy": DraftCopy(caption="今日奶茶", hashtags=["hkfood"], cta="嚟啦"),
        "image_url": IMAGE,
        "revision": 1,
        "platform": "instagram",
    }
    payload.update(overrides)
    return PublishSocialPostRequest.model_validate(payload)


def _account(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> SocialAccount:
    from internal import config

    kek = Fernet.generate_key().decode()
    monkeypatch.setattr(config.settings, "byok_encryption_key", kek)
    monkeypatch.setattr(config.settings, "publish_adapter", "instagram")
    monkeypatch.setattr(config.settings, "meta_graph_api_version", "v22.0")
    fields: dict = {
        "company_id": uuid.uuid4(),
        "platform": "instagram",
        "ig_user_id": IG_USER,
        "access_token_encrypted": encrypt_key(TOKEN),
        "token_last4": TOKEN[-4:],
        "expires_at": None,
    }
    fields.update(overrides)
    return SocialAccount(**fields)


def _patch_account(monkeypatch: pytest.MonkeyPatch, account: SocialAccount | None) -> None:
    monkeypatch.setattr(
        "internal.tools.publish.repos.get_social_account",
        AsyncMock(return_value=account),
    )


class ScriptedClient:
    def __init__(
        self,
        posts: list[tuple[int, dict] | BaseException],
        gets: list[tuple[int, dict]] | None = None,
    ) -> None:
        self._posts = list(posts)
        self._gets = list(gets or [])
        self.post_urls: list[str] = []
        self.get_urls: list[str] = []

    async def __aenter__(self) -> ScriptedClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def post(self, url: str, data: dict | None = None) -> httpx.Response:
        self.post_urls.append(url)
        item = self._posts.pop(0)
        if isinstance(item, BaseException):
            raise item
        status, body = item
        return httpx.Response(status, json=body)

    async def get(self, url: str, params: dict | None = None) -> httpx.Response:
        self.get_urls.append(url)
        status, body = self._gets.pop(0)
        return httpx.Response(status, json=body)


def test_compose_caption_joins_copy_blocks() -> None:
    copy = DraftCopy(caption="  今日奶茶  ", hashtags=["hkfood", "#tea"], cta="嚟啦")
    assert compose_caption(copy) == "今日奶茶\n\n#hkfood #tea\n\n嚟啦"


def test_compose_caption_skips_empty_parts() -> None:
    assert compose_caption(DraftCopy(caption="", hashtags=[], cta="")) == ""
    assert compose_caption(DraftCopy(caption="only")) == "only"


def test_classify_graph_error_kinds() -> None:
    assert (
        classify_graph_error({"error": {"code": 190, "type": "OAuthException"}}, 400)
        == ERROR_TOKEN_EXPIRED
    )
    assert classify_graph_error({"error": {"code": 10}}, 400) == ERROR_PERMISSION
    assert classify_graph_error({"error": {"code": 1}}, 500) == ERROR_PLATFORM
    assert classify_graph_error({}, 403) == ERROR_PERMISSION


def test_classify_coded_oauth_exception_is_not_token_expired() -> None:
    """code 9007 'Media ID is not available' (container not ready) is a media
    error — an OAuthException 400 with a code must not masquerade as an
    expired token and send the user back to settings."""
    payload = {
        "error": {
            "code": 9007,
            "type": "OAuthException",
            "error_subcode": 2207027,
            "message": "Media ID is not available",
        }
    }
    assert classify_graph_error(payload, 400) == ERROR_PLATFORM


def test_classify_oauth_exception_400_media_error_is_platform() -> None:
    """Meta reuses type 'OAuthException' for non-auth 400s — e.g. code 100
    'Media ID is not available' when the container's image_url was
    unfetchable. That is a media/permission failure, not an expired token."""
    payload = {
        "error": {
            "type": "OAuthException",
            "code": 100,
            "message": "Media ID is not available",
        }
    }
    assert classify_graph_error(payload, 400) == ERROR_PLATFORM
    assert (
        classify_graph_error({"error": {"type": "OAuthException"}}, 400)
        == ERROR_PLATFORM
    )


def test_classify_token_codes_and_401_are_token_expired() -> None:
    """Real token failures carry code 102/190 (subcode 463/467) or HTTP 401."""
    assert classify_graph_error({"error": {"code": 190}}, 400) == ERROR_TOKEN_EXPIRED
    assert classify_graph_error({"error": {"code": 102}}, 400) == ERROR_TOKEN_EXPIRED
    assert classify_graph_error({"error": {"code": 100}}, 401) == ERROR_TOKEN_EXPIRED
    assert classify_graph_error({}, 401) == ERROR_TOKEN_EXPIRED


@pytest.mark.asyncio
async def test_stub_adapter_does_not_call_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal import config

    monkeypatch.setattr(config.settings, "publish_adapter", "stub")
    called = False

    def _boom(*args: object, **kwargs: object) -> ScriptedClient:
        nonlocal called
        called = True
        raise AssertionError("stub must not open httpx")

    monkeypatch.setattr("internal.tools.publish.httpx.AsyncClient", _boom)
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=uuid.uuid4())
    assert outcome.status == STUB_STATUS
    assert outcome.platform == "stub"
    assert not called


@pytest.mark.asyncio
async def test_unknown_adapter_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mistyped PUBLISH_ADAPTER must fail, not silently stub (on-prem safety)."""
    from internal import config

    monkeypatch.setattr(config.settings, "publish_adapter", "instagrm")
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=uuid.uuid4())
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM
    assert "instagrm" in outcome.message


@pytest.mark.asyncio
async def test_instagram_two_phase_success(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[
            (200, {"id": "container-1"}),
            (200, {"id": "media-99"}),
        ],
        gets=[
            (200, {"status_code": "FINISHED"}),
            (200, {"permalink": "https://www.instagram.com/p/ABC/"}),
        ],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == PUBLISHED_STATUS
    assert outcome.platform == "instagram"
    assert outcome.permalink == "https://www.instagram.com/p/ABC/"
    assert outcome.media_id == "media-99"
    assert outcome.error_kind is None
    assert account.last_error_kind is None
    assert account.last_verified_at is not None
    assert f"https://graph.instagram.com/v22.0/{IG_USER}/media" == client.post_urls[0]
    assert f"https://graph.instagram.com/v22.0/{IG_USER}/media_publish" == client.post_urls[1]


@pytest.mark.asyncio
async def test_instagram_waits_for_container_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """media_publish must not fire while the container is still IN_PROGRESS —
    Meta answers 'Media ID is not available' (code 9007)."""
    monkeypatch.setattr("internal.tools.publish._CONTAINER_POLL_SECONDS", 0)
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[
            (200, {"id": "container-1"}),
            (200, {"id": "media-99"}),
        ],
        gets=[
            (200, {"status_code": "IN_PROGRESS"}),
            (200, {"status_code": "IN_PROGRESS"}),
            (200, {"status_code": "FINISHED"}),
            (200, {"permalink": "https://www.instagram.com/p/ABC/"}),
        ],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == PUBLISHED_STATUS
    assert outcome.media_id == "media-99"
    assert client.get_urls[0] == "https://graph.instagram.com/v22.0/container-1"
    assert len(client.post_urls) == 2


@pytest.mark.asyncio
async def test_instagram_container_error_state(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[(200, {"id": "container-1"})],
        gets=[(200, {"status_code": "ERROR"})],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM
    assert account.last_error_kind == ERROR_PLATFORM
    assert len(client.post_urls) == 1  # media_publish never fired


@pytest.mark.asyncio
async def test_instagram_container_not_ready_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("internal.tools.publish._CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr("internal.tools.publish._CONTAINER_POLL_TIMEOUT", 0)
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[(200, {"id": "container-1"})],
        gets=[(200, {"status_code": "IN_PROGRESS"}) for _ in range(3)],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM
    assert len(client.post_urls) == 1


@pytest.mark.asyncio
async def test_instagram_missing_account(monkeypatch: pytest.MonkeyPatch) -> None:
    from internal import config

    monkeypatch.setattr(config.settings, "publish_adapter", "instagram")
    _patch_account(monkeypatch, None)
    with pytest.raises(PublishPreconditionError, match="social_account_not_connected"):
        await publish_social_post(AsyncMock(), _req(), company_id=uuid.uuid4())


@pytest.mark.asyncio
async def test_instagram_placeholder_account_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(
        monkeypatch,
        ig_user_id="",
        access_token_encrypted="",
        token_last4="",
    )
    _patch_account(monkeypatch, account)
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("placeholder account must not call Graph")
        ),
    )
    with pytest.raises(PublishPreconditionError, match="social_account_not_connected"):
        await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)


@pytest.mark.asyncio
async def test_instagram_expired_token_skips_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(
        monkeypatch,
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    _patch_account(monkeypatch, account)
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("expired token must not call Graph")),
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_TOKEN_EXPIRED
    assert account.last_error_kind == ERROR_TOKEN_EXPIRED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_url", "detail"),
    [
        ("placeholder://seed", "media_url_no_base_url"),
        ("/api/media/sessions/s1/r1-ab.png", "media_url_no_base_url"),
        ("", "media_url_no_base_url"),
        ("http://192.168.1.10:8484/api/media/x.png", "media_url_not_public"),
        ("http://localhost:8000/api/media/x.png", "media_url_not_public"),
        ("https://nas.local/media/x.png", "media_url_not_public"),
        ("http://media.example.com/x.png", "media_url_not_https"),
    ],
)
async def test_instagram_unreachable_image_url_is_precondition(
    monkeypatch: pytest.MonkeyPatch,
    image_url: str,
    detail: str,
) -> None:
    """ADR 0043 §1 — obviously-unreachable image URLs fail fast as a publish
    precondition (no failed receipt, Graph never called)."""
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("unreachable image URL must not call Graph")
        ),
    )
    with pytest.raises(PublishPreconditionError, match=detail):
        await publish_social_post(
            AsyncMock(),
            _req(image_url=image_url),
            company_id=account.company_id,
        )


@pytest.mark.asyncio
async def test_instagram_media_unavailable_is_platform_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """media_publish 'Media ID is not available' (OAuthException 400, code
    100) is an unfetchable-image failure, not an expired token — the UI must
    not bounce the user to settings."""
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[
            (200, {"id": "container-1"}),
            (
                400,
                {
                    "error": {
                        "type": "OAuthException",
                        "code": 100,
                        "message": "Media ID is not available",
                    }
                },
            ),
        ],
        gets=[(200, {"status_code": "FINISHED"})],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM
    assert account.last_error_kind == ERROR_PLATFORM
    assert outcome.message == "Media ID is not available"


@pytest.mark.asyncio
async def test_instagram_permission_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[
            (400, {"error": {"code": 10, "message": "Application does not have permission"}}),
        ]
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PERMISSION
    assert account.last_error_kind == ERROR_PERMISSION
    assert TOKEN not in (outcome.message or "")


@pytest.mark.asyncio
async def test_instagram_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(posts=[httpx.TimeoutException("timed out")])
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM


@pytest.mark.asyncio
async def test_instagram_graph_http_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    client = ScriptedClient(
        posts=[(500, {"error": {"code": 1, "message": "An unknown error occurred"}})]
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )
    outcome = await publish_social_post(AsyncMock(), _req(), company_id=account.company_id)
    assert outcome.status == FAILED_STATUS
    assert outcome.error_kind == ERROR_PLATFORM
    assert account.last_error_kind == ERROR_PLATFORM
    assert TOKEN not in (outcome.message or "")


@pytest.mark.asyncio
async def test_execute_publish_commits_inflight_before_meta_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, account)
    events: list[str] = []
    session = Session(id=uuid.uuid4(), company_id=account.company_id, status="active")
    receipt = ToolReceipt(
        id=uuid.uuid4(),
        session_id=session.id,
        user_id=uuid.uuid4(),
        tool_name=repos.PUBLISH_TOOL_NAME,
        idempotency_key="idem-commit-order",
        status=repos.PUBLISH_PENDING_APPROVAL,
        request={},
        response={},
    )
    db = AsyncMock()

    async def record_commit() -> None:
        events.append(f"commit:{receipt.status}")

    db.commit.side_effect = record_commit

    class RecordingClient(ScriptedClient):
        async def post(self, url: str, data: dict | None = None) -> httpx.Response:
            events.append("http:post")
            return await super().post(url, data=data)

    client = RecordingClient(
        posts=[
            (200, {"id": "container-1"}),
            (200, {"id": "media-99"}),
        ],
        gets=[
            (200, {"status_code": "FINISHED"}),
            (200, {"permalink": "https://www.instagram.com/p/OK/"}),
        ],
    )
    monkeypatch.setattr(
        "internal.tools.publish.httpx.AsyncClient",
        lambda *a, **k: client,
    )

    outcome, updated = await execute_publish(
        db,
        session=session,
        user_id=receipt.user_id,
        req=_req(session_id=session.id, idempotency_key=receipt.idempotency_key),
        receipt=receipt,
    )

    assert outcome.status == PUBLISHED_STATUS
    assert updated.status == PUBLISHED_STATUS
    assert session.status == "confirmed"
    assert events[0] == f"commit:{repos.PUBLISH_INFLIGHT}"
    assert events[1] == "http:post"


@pytest.mark.asyncio
async def test_execute_publish_precondition_error_does_not_commit_inflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(monkeypatch)
    _patch_account(monkeypatch, None)
    session = Session(id=uuid.uuid4(), company_id=account.company_id, status="active")
    receipt = ToolReceipt(
        id=uuid.uuid4(),
        session_id=session.id,
        user_id=uuid.uuid4(),
        tool_name=repos.PUBLISH_TOOL_NAME,
        idempotency_key="idem-precond",
        status=repos.PUBLISH_PENDING_APPROVAL,
        request={},
        response={},
    )
    db = AsyncMock()

    with pytest.raises(PublishPreconditionError, match="social_account_not_connected"):
        await execute_publish(
            db,
            session=session,
            user_id=receipt.user_id,
            req=_req(session_id=session.id, idempotency_key=receipt.idempotency_key),
            receipt=receipt,
        )

    assert receipt.status == repos.PUBLISH_PENDING_APPROVAL
    db.commit.assert_not_awaited()
