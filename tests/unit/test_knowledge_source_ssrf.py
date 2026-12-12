from __future__ import annotations

import socket
from typing import Any

import httpx
import pytest

from internal.knowledge_sources.ssrf import (
    KnowledgeRequestOptions,
    guarded_knowledge_request,
    validate_knowledge_source_url,
    validate_knowledge_source_url_async,
)
from internal.llm.ssrf import UnsafeUrlError


def _fake_addrinfo(*ips: str) -> list[Any]:
    out: list[Any] = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443)
        out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return out


def _patch_dns(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]) -> None:
    def fake_getaddrinfo(host: str, port: int, type: int = 0) -> list[Any]:
        _ = (port, type)
        if host not in mapping:
            raise socket.gaierror(f"not found: {host}")
        return _fake_addrinfo(*mapping[host])

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://kb.acme.example/mcp",
        "stdio://local-mcp-server",
        "file:///etc/passwd",
        "https://user:pass@kb.acme.example/mcp",
        "https:///mcp",
        "https://kb.acme.example:" + "99999" + "/mcp",
        "https://kb.acme.example/" + ("a" * 2100),
    ],
)
def test_rejects_non_https_or_malformed_urls(bad_url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        validate_knowledge_source_url(bad_url, deployment_mode="cloud")


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "10.0.0.12",
        "172.16.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.5",
    ],
)
def test_cloud_blocks_all_non_global_ips(
    monkeypatch: pytest.MonkeyPatch, blocked_ip: str
) -> None:
    _patch_dns(monkeypatch, {"kb.acme.example": [blocked_ip]})
    with pytest.raises(UnsafeUrlError):
        validate_knowledge_source_url(
            "https://kb.acme.example/mcp",
            deployment_mode="cloud",
            private_host_allowlist={"kb.acme.example"},
        )


def test_cloud_allows_public_https_and_pins_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch, {"kb.acme.example": ["93.184.216.34"]})
    target = validate_knowledge_source_url(
        "https://kb.acme.example/mcp", deployment_mode="cloud"
    )
    assert target.hostname == "kb.acme.example"
    assert target.scheme == "https"
    assert target.port == 443
    assert target.pinned_url == "https://93.184.216.34/mcp"


def test_onprem_allows_explicitly_allowlisted_private_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dns(
        monkeypatch,
        {
            "rag.corp.internal": ["10.0.0.12"],
            "cgnat.corp.internal": ["100.64.1.5"],
            "ula.corp.internal": ["fd00::42"],
            "other.corp.internal": ["10.0.0.99"],
        },
    )
    allowlist = {"rag.corp.internal", "cgnat.corp.internal", "ula.corp.internal"}

    t1 = validate_knowledge_source_url(
        "https://rag.corp.internal/mcp",
        deployment_mode="onprem",
        private_host_allowlist=allowlist,
    )
    assert t1.pinned_url == "https://10.0.0.12/mcp"

    t2 = validate_knowledge_source_url(
        "https://cgnat.corp.internal:8443/mcp",
        deployment_mode="onprem",
        private_host_allowlist=allowlist,
    )
    assert t2.pinned_url == "https://100.64.1.5:8443/mcp"

    t3 = validate_knowledge_source_url(
        "https://ula.corp.internal/mcp",
        deployment_mode="onprem",
        private_host_allowlist=allowlist,
    )
    assert t3.pinned_url == "https://[fd00::42]/mcp"

    with pytest.raises(UnsafeUrlError):
        validate_knowledge_source_url(
            "https://other.corp.internal/mcp",
            deployment_mode="onprem",
            private_host_allowlist=allowlist,
        )


@pytest.mark.parametrize(
    "always_blocked",
    ["169.254.169.254", "127.0.0.1", "0.0.0.0", "fe80::1", "::1", "::ffff:169.254.169.254"],
)
def test_onprem_still_blocks_metadata_and_loopback_even_when_allowlisted(
    monkeypatch: pytest.MonkeyPatch, always_blocked: str
) -> None:
    _patch_dns(monkeypatch, {"meta.corp.internal": [always_blocked]})
    with pytest.raises(UnsafeUrlError):
        validate_knowledge_source_url(
            "https://meta.corp.internal/mcp",
            deployment_mode="onprem",
            private_host_allowlist={"meta.corp.internal"},
        )


def test_dns_failure_raises_unsafe_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch, {})
    with pytest.raises(UnsafeUrlError, match="Could not resolve"):
        validate_knowledge_source_url(
            "https://missing.acme.example/mcp", deployment_mode="cloud"
        )


def test_literal_public_and_private_ip() -> None:
    target = validate_knowledge_source_url(
        "https://93.184.216.34/mcp", deployment_mode="cloud"
    )
    assert target.pinned_url == "https://93.184.216.34/mcp"

    with pytest.raises(UnsafeUrlError):
        validate_knowledge_source_url(
            "https://169.254.169.254/latest/meta-data/", deployment_mode="cloud"
        )


@pytest.mark.asyncio
async def test_validate_async_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch, {"kb.acme.example": ["93.184.216.34"]})
    target = await validate_knowledge_source_url_async(
        "https://kb.acme.example/mcp", deployment_mode="cloud"
    )
    assert target.hostname == "kb.acme.example"


@pytest.mark.asyncio
async def test_guarded_request_pins_host_sni_and_caps_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dns(monkeypatch, {"kb.acme.example": ["93.184.216.34"]})
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("Host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, content=b"x" * 100)

    resp, body, truncated = await guarded_knowledge_request(
        "GET",
        "https://kb.acme.example/mcp",
        options=KnowledgeRequestOptions(
            headers={"Host": "evil.example", "Authorization": "Bearer tok"},
            max_bytes=32,
            deployment_mode="cloud",
            transport=httpx.MockTransport(handler),
        ),
    )
    assert resp.status_code == 200
    assert seen["url"] == "https://93.184.216.34/mcp"
    assert seen["host"] == "kb.acme.example"
    assert seen["sni"] == "kb.acme.example"
    assert len(body) == 32
    assert truncated is True


@pytest.mark.asyncio
async def test_guarded_request_revalidates_redirect_and_blocks_private_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dns(
        monkeypatch,
        {
            "kb.acme.example": ["93.184.216.34"],
            "internal.acme.example": ["10.0.0.12"],
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(
            302, headers={"Location": "https://internal.acme.example/secret"}
        )

    with pytest.raises(UnsafeUrlError):
        await guarded_knowledge_request(
            "GET",
            "https://kb.acme.example/mcp",
            options=KnowledgeRequestOptions(
                deployment_mode="cloud",
                transport=httpx.MockTransport(handler),
            ),
        )


@pytest.mark.asyncio
async def test_guarded_request_blocks_too_many_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dns(monkeypatch, {"kb.acme.example": ["93.184.216.34"]})

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(302, headers={"Location": "https://kb.acme.example/loop"})

    with pytest.raises(UnsafeUrlError, match="Too many redirects"):
        await guarded_knowledge_request(
            "GET",
            "https://kb.acme.example/mcp",
            options=KnowledgeRequestOptions(
                deployment_mode="cloud",
                transport=httpx.MockTransport(handler),
            ),
        )


@pytest.mark.asyncio
async def test_guarded_request_strips_authorization_on_cross_origin_redirect_and_downgrades_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dns(
        monkeypatch,
        {
            "kb.acme.example": ["93.184.216.34"],
            "cdn.other.example": ["93.184.216.35"],
        },
    )
    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.headers.get("Host"), request.headers.get("Authorization")))
        if request.headers.get("Host") == "kb.acme.example":
            return httpx.Response(302, headers={"Location": "https://cdn.other.example/data"})
        return httpx.Response(200, content=b"ok")

    resp, body, truncated = await guarded_knowledge_request(
        "POST",
        "https://kb.acme.example/mcp",
        options=KnowledgeRequestOptions(
            headers={"Authorization": "Bearer secret-token"},
            json_body={"q": "promo"},
            deployment_mode="cloud",
            transport=httpx.MockTransport(handler),
        ),
    )
    assert resp.status_code == 200
    assert body == b"ok"
    assert truncated is False
    assert seen == [
        ("POST", "kb.acme.example", "Bearer secret-token"),
        ("GET", "cdn.other.example", None),
    ]


@pytest.mark.asyncio
async def test_guarded_request_rejects_both_json_and_content() -> None:
    with pytest.raises(ValueError, match="not both"):
        await guarded_knowledge_request(
            "POST",
            "https://kb.acme.example/mcp",
            options=KnowledgeRequestOptions(json_body={"a": 1}, content=b"raw"),
        )
