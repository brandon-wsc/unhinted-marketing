from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import SplitResult, urlsplit

import httpx

from internal.config import settings
from internal.llm.ssrf import (
    DNS_TIMEOUT_SECONDS,
    MAX_REDIRECTS,
    MAX_URL_LENGTH,
    PinnedTarget,
    UnsafeUrlError,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

KNOWLEDGE_SOURCE_TIMEOUT_SECONDS = 8.0
KNOWLEDGE_SOURCE_MAX_RESPONSE_BYTES = 262_144
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")


@dataclass(frozen=True)
class KnowledgeRequestOptions:
    headers: Mapping[str, str] | None = None
    json_body: object | None = None
    content: bytes | None = None
    timeout: float = KNOWLEDGE_SOURCE_TIMEOUT_SECONDS
    max_bytes: int = KNOWLEDGE_SOURCE_MAX_RESPONSE_BYTES
    deployment_mode: Literal["cloud", "onprem"] | None = None
    private_host_allowlist: Collection[str] | None = None
    transport: httpx.AsyncBaseTransport | None = None


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_always_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    unwrapped = _unwrap_ip(ip)
    return (
        unwrapped.is_link_local
        or unwrapped.is_loopback
        or unwrapped.is_multicast
        or unwrapped.is_unspecified
        or unwrapped.is_reserved
    )


def _is_allowlistable_private_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    unwrapped = _unwrap_ip(ip)
    if _is_always_blocked_ip(unwrapped):
        return False
    if unwrapped.is_private:
        return True
    return isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in _CGNAT_NET


def _is_blocked_for_policy(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool,
) -> bool:
    unwrapped = _unwrap_ip(ip)
    if _is_always_blocked_ip(unwrapped):
        return True
    if unwrapped.is_global:
        return False
    return not (allow_private and _is_allowlistable_private_ip(unwrapped))


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _resolve_addresses(
    hostname: str, port: int
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        msg = f"Could not resolve hostname {hostname!r}."
        raise UnsafeUrlError(msg) from exc
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        raw = info[4][0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        key = str(ip)
        if key not in seen:
            seen.add(key)
            addresses.append(ip)
    if not addresses:
        msg = f"Could not resolve hostname {hostname!r}."
        raise UnsafeUrlError(msg)
    return tuple(addresses)


def _split_https_parts(raw: str) -> tuple[SplitResult, int]:
    try:
        parts = urlsplit(raw)
        port = parts.port or 443
    except ValueError as exc:
        msg = "Knowledge Source URL is invalid."
        raise UnsafeUrlError(msg) from exc
    if parts.scheme.lower() != "https":
        msg = "Knowledge Source URL must use https://."
        raise UnsafeUrlError(msg)
    if parts.username is not None or parts.password is not None:
        msg = "Knowledge Source URL must not include credentials."
        raise UnsafeUrlError(msg)
    if not 1 <= port <= 65535:
        msg = "Knowledge Source URL port is invalid."
        raise UnsafeUrlError(msg)
    return parts, port


def _parse_https_url(url: str) -> tuple[str, str, int]:
    raw = (url or "").strip()
    if not raw:
        msg = "Knowledge Source URL is required."
        raise UnsafeUrlError(msg)
    if len(raw) > MAX_URL_LENGTH:
        msg = "Knowledge Source URL is too long."
        raise UnsafeUrlError(msg)
    parts, port = _split_https_parts(raw)
    hostname = (parts.hostname or "").strip().rstrip(".")
    if not hostname:
        msg = "Knowledge Source URL must include a hostname."
        raise UnsafeUrlError(msg)
    try:
        ascii_host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        msg = "Knowledge Source URL hostname is invalid."
        raise UnsafeUrlError(msg) from exc
    return raw, ascii_host, port


def _normalize_allowlist(hosts: Collection[str] | None) -> frozenset[str]:
    if hosts is None:
        return settings.knowledge_source_private_host_allowlist_set
    return frozenset(h.strip().rstrip(".").lower() for h in hosts if h and h.strip())


def _pin_url(url: httpx.URL, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    return str(url.copy_with(host=host))


def _host_header(hostname: str, port: int) -> str:
    return hostname if port == 443 else f"{hostname}:{port}"


def validate_knowledge_source_url(
    url: str,
    *,
    deployment_mode: Literal["cloud", "onprem"] | None = None,
    private_host_allowlist: Collection[str] | None = None,
) -> PinnedTarget:
    """Validate an outbound Knowledge Source HTTPS URL and pin a resolved IP."""
    raw, hostname, port = _parse_https_url(url)
    mode = deployment_mode or settings.deployment_mode
    allowlist = _normalize_allowlist(private_host_allowlist)
    allow_private = mode == "onprem" and hostname in allowlist

    literal = _literal_ip(hostname)
    if literal is not None:
        addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...] = (literal,)
    else:
        addresses = _resolve_addresses(hostname, port)

    for ip in addresses:
        if _is_blocked_for_policy(ip, allow_private=allow_private):
            msg = "Knowledge Source URL resolves to a blocked or private address."
            raise UnsafeUrlError(msg)

    parsed = httpx.URL(raw)
    return PinnedTarget(
        url=raw,
        hostname=hostname,
        scheme="https",
        port=port,
        addresses=addresses,
        pinned_url=_pin_url(parsed, addresses[0]),
    )


async def validate_knowledge_source_url_async(
    url: str,
    *,
    deployment_mode: Literal["cloud", "onprem"] | None = None,
    private_host_allowlist: Collection[str] | None = None,
) -> PinnedTarget:
    """Async wrapper enforcing a DNS resolution timeout."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                validate_knowledge_source_url,
                url,
                deployment_mode=deployment_mode,
                private_host_allowlist=private_host_allowlist,
            ),
            timeout=DNS_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        msg = "Timed out resolving the Knowledge Source hostname."
        raise UnsafeUrlError(msg) from exc


async def _read_bounded_body(
    response: httpx.Response, max_bytes: int
) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    async for chunk in response.aiter_bytes():
        remaining = max_bytes - total
        if remaining <= 0:
            truncated = True
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            total += remaining
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks), truncated


def _next_redirect_url(response: httpx.Response, current: str, hop: int) -> str | None:
    if not response.has_redirect_location:
        return None
    if hop == MAX_REDIRECTS:
        msg = "Too many redirects."
        raise UnsafeUrlError(msg)
    location = response.headers.get("location")
    if not location:
        return None
    return str(httpx.URL(current).join(location))


def _sanitized_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    extra = {str(k): str(v) for k, v in (headers or {}).items()}
    extra.pop("Host", None)
    extra.pop("host", None)
    return extra


_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def _strip_cross_origin_headers(
    headers: dict[str, str], prev: PinnedTarget, next_url: str
) -> dict[str, str]:
    next_parsed = httpx.URL(next_url)
    next_port = next_parsed.port or (443 if next_parsed.scheme == "https" else 80)
    next_host = (next_parsed.host or "").rstrip(".").lower()
    if (next_parsed.scheme, next_host, next_port) == (prev.scheme, prev.hostname, prev.port):
        return headers
    return {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_REDIRECT_HEADERS}


def _redirect_method(method: str, status_code: int) -> str:
    upper = method.upper()
    if status_code == 303 or (status_code in (301, 302) and upper == "POST"):
        return "GET"
    return upper


async def guarded_knowledge_request(
    method: str,
    url: str,
    *,
    options: KnowledgeRequestOptions | None = None,
) -> tuple[httpx.Response, bytes, bool]:
    """Execute an HTTPS request with SSRF pinning, redirect re-validation, and byte cap."""
    opts = options or KnowledgeRequestOptions()
    if opts.json_body is not None and opts.content is not None:
        msg = "Pass json_body or content, not both."
        raise ValueError(msg)

    current = url
    current_method = method.upper()
    extra = _sanitized_headers(opts.headers)
    json_body = opts.json_body
    content = opts.content

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(opts.timeout),
        follow_redirects=False,
        trust_env=False,
        headers={},
        transport=opts.transport,
    ) as client:
        for hop in range(MAX_REDIRECTS + 1):
            target = await validate_knowledge_source_url_async(
                current,
                deployment_mode=opts.deployment_mode,
                private_host_allowlist=opts.private_host_allowlist,
            )
            request_headers = {
                **extra,
                "Host": _host_header(target.hostname, target.port),
            }
            async with client.stream(
                current_method,
                target.pinned_url,
                headers=request_headers,
                json=json_body,
                content=content,
                extensions={"sni_hostname": target.hostname},
            ) as response:
                nxt = _next_redirect_url(response, current, hop)
                if nxt is not None:
                    extra = _strip_cross_origin_headers(extra, target, nxt)
                    current_method = _redirect_method(current_method, response.status_code)
                    current = nxt
                    if current_method == "GET":
                        json_body = None
                        content = None
                    continue
                body, truncated = await _read_bounded_body(response, opts.max_bytes)
                return response, body, truncated

    msg = "Too many redirects."
    raise UnsafeUrlError(msg)
