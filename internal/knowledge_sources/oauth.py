"""OAuth 2.1 PKCE helpers for outbound Knowledge Sources (ADR 0075)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

import httpx

from internal.knowledge_sources.ssrf import (
    KnowledgeRequestOptions,
    guarded_knowledge_request,
    validate_knowledge_source_url_async,
)
from internal.llm.keys import ByokEncryptionError, decrypt_key, encrypt_key
from internal.llm.ssrf import UnsafeUrlError

if TYPE_CHECKING:
    from collections.abc import Mapping

KNOWLEDGE_OAUTH_CSRF_COOKIE = "ks_oauth_csrf"
KNOWLEDGE_OAUTH_STATE_TTL_SECONDS = 600
KNOWLEDGE_OAUTH_CALLBACK_PATH = "/api/knowledge-sources/oauth/callback"
TOKEN_REFRESH_MARGIN_SECONDS = 60

_PRM_PATH = "/.well-known/oauth-protected-resource"
_AS_META_PATH = "/.well-known/oauth-authorization-server"


class KnowledgeOAuthError(Exception):
    """Domain error for Knowledge Source OAuth flows."""

    def __init__(self, message: str, *, code: str = "oauth_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class KnowledgeOAuthStatePayload:
    source_id: uuid.UUID
    company_id: uuid.UUID
    user_id: uuid.UUID
    code_verifier: str
    csrf_token: str
    issued_at: int
    redirect_uri: str


@dataclass(frozen=True)
class KnowledgeOAuthStartResult:
    authorization_url: str
    state: str
    csrf_token: str


@dataclass(frozen=True)
class KnowledgeTokenResponse:
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    scopes: str | None = None


@dataclass(frozen=True)
class TokenExchangeRequest:
    token_endpoint: str
    client_id: str
    code: str
    redirect_uri: str
    code_verifier: str
    client_secret: str | None = None
    resource: str | None = None


@dataclass(frozen=True)
class TokenRefreshRequest:
    token_endpoint: str
    client_id: str
    refresh_token: str
    client_secret: str | None = None
    resource: str | None = None


def decrypt_optional_secret(ciphertext: str | None) -> str | None:
    """Best-effort Fernet decryption returning None when empty or unreadable."""
    if not ciphertext:
        return None
    try:
        return decrypt_key(ciphertext)
    except ByokEncryptionError:
        return None


def generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_callback_url(fallback_base_url: str | None = None) -> str:
    """Resolve the public callback URI for Knowledge Source OAuth."""
    from internal.instance.config import get_snapshot

    snap = get_snapshot()
    base = (snap.web_base_url or fallback_base_url or "").strip().rstrip("/")
    if not base:
        msg = "Base URL is not configured for Knowledge Source OAuth callback."
        raise KnowledgeOAuthError(msg)
    return f"{base}{KNOWLEDGE_OAUTH_CALLBACK_PATH}"


def encode_oauth_state(payload: KnowledgeOAuthStatePayload) -> str:
    """Encrypt and authenticate OAuth state (including PKCE verifier) via Fernet."""
    raw = json.dumps(
        {
            "source_id": str(payload.source_id),
            "company_id": str(payload.company_id),
            "user_id": str(payload.user_id),
            "code_verifier": payload.code_verifier,
            "csrf_token": payload.csrf_token,
            "issued_at": payload.issued_at,
            "redirect_uri": payload.redirect_uri,
        },
        separators=(",", ":"),
    )
    try:
        return encrypt_key(raw)
    except ByokEncryptionError as exc:
        raise KnowledgeOAuthError(str(exc), code="encryption_error") from exc


def _parse_state_dict(raw: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(raw)
    except ValueError as exc:
        msg = "Invalid OAuth state payload."
        raise KnowledgeOAuthError(msg, code="invalid_state") from exc
    if not isinstance(parsed, dict):
        msg = "Invalid OAuth state payload."
        raise KnowledgeOAuthError(msg, code="invalid_state")
    return parsed


def decode_oauth_state(
    state: str,
    *,
    expected_csrf: str | None = None,
    now_ts: int | None = None,
) -> KnowledgeOAuthStatePayload:
    """Decrypt and validate OAuth state, TTL, and optional double-submit CSRF."""
    try:
        raw = decrypt_key(state)
    except ByokEncryptionError as exc:
        msg = "Invalid or tampered OAuth state."
        raise KnowledgeOAuthError(msg, code="invalid_state") from exc

    data = _parse_state_dict(raw)
    try:
        payload = KnowledgeOAuthStatePayload(
            source_id=uuid.UUID(str(data["source_id"])),
            company_id=uuid.UUID(str(data["company_id"])),
            user_id=uuid.UUID(str(data["user_id"])),
            code_verifier=str(data["code_verifier"]),
            csrf_token=str(data["csrf_token"]),
            issued_at=int(str(data["issued_at"])),
            redirect_uri=str(data["redirect_uri"]),
        )
    except (KeyError, ValueError, TypeError) as exc:
        msg = "Malformed OAuth state payload."
        raise KnowledgeOAuthError(msg, code="invalid_state") from exc

    current_ts = int(time.time()) if now_ts is None else now_ts
    if current_ts - payload.issued_at > KNOWLEDGE_OAUTH_STATE_TTL_SECONDS:
        msg = "OAuth state has expired."
        raise KnowledgeOAuthError(msg, code="expired_state")
    if expected_csrf is not None and not hmac.compare_digest(payload.csrf_token, expected_csrf):
        msg = "OAuth CSRF validation failed."
        raise KnowledgeOAuthError(msg, code="csrf_mismatch")
    return payload


def _require_metadata_str(metadata: Mapping[str, object], key: str) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value.strip():
        msg = f"Knowledge Source OAuth metadata is missing {key!r}."
        raise KnowledgeOAuthError(msg)
    return value.strip()


def _optional_metadata_str(metadata: Mapping[str, object], key: str) -> str | None:
    value = metadata.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def build_oauth_start(
    *,
    source_id: uuid.UUID,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
    oauth_metadata: Mapping[str, object] | None,
    redirect_uri: str,
) -> KnowledgeOAuthStartResult:
    """Create PKCE verifier, signed state, and OAuth 2.1 authorization URL."""
    if not oauth_metadata:
        msg = "Knowledge Source has no OAuth metadata configured."
        raise KnowledgeOAuthError(msg)
    auth_endpoint = _require_metadata_str(oauth_metadata, "authorization_endpoint")
    if not auth_endpoint.lower().startswith("https://"):
        msg = "OAuth authorization_endpoint must use https://."
        raise KnowledgeOAuthError(msg)
    client_id = _require_metadata_str(oauth_metadata, "client_id")
    verifier, challenge = generate_pkce_pair()
    csrf_token = secrets.token_urlsafe(24)
    state = encode_oauth_state(
        KnowledgeOAuthStatePayload(
            source_id=source_id,
            company_id=company_id,
            user_id=user_id,
            code_verifier=verifier,
            csrf_token=csrf_token,
            issued_at=int(time.time()),
            redirect_uri=redirect_uri,
        )
    )
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    scopes = _optional_metadata_str(oauth_metadata, "scopes")
    if scopes:
        params["scope"] = scopes
    resource = _optional_metadata_str(oauth_metadata, "resource")
    if resource:
        params["resource"] = resource
    separator = "&" if "?" in auth_endpoint else "?"
    return KnowledgeOAuthStartResult(
        authorization_url=f"{auth_endpoint}{separator}{urlencode(params)}",
        state=state,
        csrf_token=csrf_token,
    )


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


async def _fetch_json_document(
    url: str,
    options: KnowledgeRequestOptions | None,
) -> dict[str, object] | None:
    try:
        response, body, _ = await guarded_knowledge_request("GET", url, options=options)
    except UnsafeUrlError:
        raise
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        parsed: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_auth_server_origin(prm: Mapping[str, object], fallback_origin: str) -> str:
    servers = prm.get("authorization_servers")
    if isinstance(servers, list):
        for entry in servers:
            if isinstance(entry, str) and entry.strip().lower().startswith("https://"):
                return entry.strip().rstrip("/")
    return fallback_origin


async def discover_oauth_metadata(
    endpoint_url: str,
    *,
    options: KnowledgeRequestOptions | None = None,
) -> dict[str, object] | None:
    """Best-effort RFC 9728 / RFC 8414 OAuth metadata discovery."""
    await validate_knowledge_source_url_async(
        endpoint_url,
        deployment_mode=options.deployment_mode if options else None,
        private_host_allowlist=options.private_host_allowlist if options else None,
    )
    origin = _origin_of(endpoint_url)
    prm = await _fetch_json_document(f"{origin}{_PRM_PATH}", options)
    as_origin = _extract_auth_server_origin(prm, origin) if prm else origin
    as_meta = await _fetch_json_document(f"{as_origin}{_AS_META_PATH}", options)
    if not as_meta:
        return None
    result: dict[str, object] = {}
    for key in ("issuer", "authorization_endpoint", "token_endpoint"):
        val = as_meta.get(key)
        if isinstance(val, str) and val.strip():
            result[key] = val.strip()
    if prm and isinstance(prm.get("resource"), str):
        result["resource"] = str(prm["resource"]).strip()
    return result or None


def _parse_token_json(status_code: int, body: bytes) -> KnowledgeTokenResponse:
    try:
        parsed: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        msg = f"OAuth token endpoint returned non-JSON ({status_code})."
        raise KnowledgeOAuthError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "OAuth token endpoint returned an invalid payload."
        raise KnowledgeOAuthError(msg)
    if status_code >= 400 or "error" in parsed:
        err_code = str(parsed.get("error") or ("invalid_grant" if status_code == 401 else "oauth_error"))
        desc = str(parsed.get("error_description") or f"OAuth token request failed ({status_code}).")
        raise KnowledgeOAuthError(desc, code=err_code)
    access_token = parsed.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        msg = "OAuth token response missing access_token."
        raise KnowledgeOAuthError(msg)
    refresh_raw = parsed.get("refresh_token")
    refresh_token = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
    expires_at = _parse_expires_at(parsed.get("expires_in"))
    scope_raw = parsed.get("scope")
    scopes = scope_raw.strip() if isinstance(scope_raw, str) and scope_raw.strip() else None
    return KnowledgeTokenResponse(
        access_token=access_token.strip(),
        refresh_token=refresh_token,
        expires_at=expires_at,
        scopes=scopes,
    )


def _parse_expires_at(expires_in: object) -> datetime | None:
    if isinstance(expires_in, bool):
        return None
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return datetime.now(UTC) + timedelta(seconds=int(expires_in))
    return None


async def _post_token_form(
    token_endpoint: str,
    form: dict[str, str],
    options: KnowledgeRequestOptions | None,
) -> KnowledgeTokenResponse:
    base_opts = options or KnowledgeRequestOptions()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    req_opts = replace(
        base_opts,
        headers=headers,
        json_body=None,
        content=urlencode(form).encode("utf-8"),
    )
    try:
        response, body, _ = await guarded_knowledge_request("POST", token_endpoint, options=req_opts)
    except UnsafeUrlError as exc:
        raise KnowledgeOAuthError(str(exc), code="ssrf_blocked") from exc
    except httpx.HTTPError as exc:
        msg = "OAuth token endpoint request failed."
        raise KnowledgeOAuthError(msg) from exc
    return _parse_token_json(response.status_code, body)


async def exchange_oauth_code(
    req: TokenExchangeRequest,
    *,
    options: KnowledgeRequestOptions | None = None,
) -> KnowledgeTokenResponse:
    """Exchange an authorization code + PKCE verifier for access/refresh tokens."""
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": req.code,
        "redirect_uri": req.redirect_uri,
        "client_id": req.client_id,
        "code_verifier": req.code_verifier,
    }
    if req.client_secret:
        form["client_secret"] = req.client_secret
    if req.resource:
        form["resource"] = req.resource
    return await _post_token_form(req.token_endpoint, form, options)


async def refresh_oauth_token(
    req: TokenRefreshRequest,
    *,
    options: KnowledgeRequestOptions | None = None,
) -> KnowledgeTokenResponse:
    """Refresh an expired Knowledge Grant access token once."""
    form: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": req.refresh_token,
        "client_id": req.client_id,
    }
    if req.client_secret:
        form["client_secret"] = req.client_secret
    if req.resource:
        form["resource"] = req.resource
    return await _post_token_form(req.token_endpoint, form, options)


__all__ = [
    "KNOWLEDGE_OAUTH_CALLBACK_PATH",
    "KNOWLEDGE_OAUTH_CSRF_COOKIE",
    "KNOWLEDGE_OAUTH_STATE_TTL_SECONDS",
    "TOKEN_REFRESH_MARGIN_SECONDS",
    "KnowledgeOAuthError",
    "KnowledgeOAuthStartResult",
    "KnowledgeOAuthStatePayload",
    "KnowledgeTokenResponse",
    "TokenExchangeRequest",
    "TokenRefreshRequest",
    "build_callback_url",
    "build_oauth_start",
    "decode_oauth_state",
    "decrypt_optional_secret",
    "discover_oauth_metadata",
    "encode_oauth_state",
    "exchange_oauth_code",
    "generate_pkce_pair",
    "refresh_oauth_token",
]
