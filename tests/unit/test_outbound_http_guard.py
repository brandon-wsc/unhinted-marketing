"""Outbound HTTP gate (scripts/check_outbound_http.py) — no Postgres."""

from __future__ import annotations

import pytest

from scripts.check_outbound_http import (
    OUTBOUND_ALLOW,
    ROOT,
    check_source,
    scope_files,
)


def calls(source: str, filename: str = "synthetic.py") -> list[tuple[str, str]]:
    return [
        (finding.function, finding.call)
        for finding in check_source(source, filename)
    ]


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (
            'import httpx\n\nasync def handler():\n    async with httpx.AsyncClient() as client:\n        return client\n',
            "httpx.AsyncClient",
        ),
        (
            'import httpx\n\ndef handler():\n    return httpx.get("https://example.com")\n',
            "httpx.get",
        ),
        (
            "import httpx as hx\n\ndef handler():\n    return hx.Client()\n",
            "hx.Client",
        ),
        (
            "from httpx import AsyncClient as C\n\nasync def handler():\n    return C()\n",
            "C",
        ),
        (
            'import requests\n\ndef handler():\n    return requests.get("https://example.com")\n',
            "requests.get",
        ),
        (
            "from requests import Session\n\ndef handler():\n    return Session()\n",
            "Session",
        ),
        (
            'from urllib.request import urlopen\n\ndef handler():\n    return urlopen("https://example.com")\n',
            "urlopen",
        ),
        (
            'import urllib.request\n\ndef handler():\n    return urllib.request.urlopen("https://example.com")\n',
            "urllib.request.urlopen",
        ),
        (
            "import aiohttp\n\nasync def handler():\n    return aiohttp.ClientSession()\n",
            "aiohttp.ClientSession",
        ),
        (
            'import http.client\n\ndef handler():\n    return http.client.HTTPSConnection("example.com")\n',
            "http.client.HTTPSConnection",
        ),
    ],
)
def test_raw_outbound_client_is_flagged(source: str, call: str):
    assert calls(source) == [("handler", call)]


def test_module_level_raw_call_is_flagged():
    source = 'import httpx\nhttpx.get("https://example.com")\n'
    assert calls(source) == [("<module>", "httpx.get")]


def test_unprotected_org_fetch_shape_is_flagged():
    source = """
import httpx

async def compat_http(url):
    async with httpx.AsyncClient() as client:
        return await client.get(url)
"""
    assert calls(source) == [("compat_http", "httpx.AsyncClient")]


def test_guarded_helper_call_passes():
    source = """
from internal.llm.ssrf import guarded_request

async def fetch(url):
    return await guarded_request("GET", url)
"""
    assert check_source(source, "synthetic.py") == []


def test_annotation_only_usage_passes():
    source = """
import httpx

async def handler(client: httpx.AsyncClient) -> None:
    return None
"""
    assert check_source(source, "synthetic.py") == []


def test_allowlisted_trusted_adapter_passes_only_in_its_file_and_function():
    source = """
async def search_tavily():
    async with httpx.AsyncClient() as client:
        return client
"""
    assert check_source(source, "internal/perception/tavily.py") == []
    assert calls(source) == [("search_tavily", "httpx.AsyncClient")]


def test_suppression_requires_a_reason():
    suppressed = """
import httpx

async def handler():
    return httpx.get("https://example.com")  # outbound-http-allow: fixed vendor endpoint
"""
    bare = """
import httpx

async def handler():
    return httpx.get("https://example.com")  # outbound-http-allow:
"""
    assert check_source(suppressed, "synthetic.py") == []
    assert calls(bare) == [("handler", "httpx.get")]


def test_allowlist_entries_record_reasons():
    assert OUTBOUND_ALLOW
    for (rel, function), reason in OUTBOUND_ALLOW.items():
        assert rel.startswith(("internal/", "cmd/"))
        assert function
        assert reason.strip()


def test_repo_tree_passes():
    failures = []
    for path in scope_files():
        rel = path.relative_to(ROOT).as_posix()
        findings = check_source(path.read_text(encoding="utf-8"), rel)
        failures.extend(f"{f.file}:{f.line} {f.function}: {f.message}" for f in findings)
    assert failures == []
