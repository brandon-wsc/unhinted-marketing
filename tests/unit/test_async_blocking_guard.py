"""Async blocking-call gate (scripts/check_async_blocking.py) — no Postgres."""

from __future__ import annotations

import pytest

from scripts.check_async_blocking import ROOT, check_source, scope_files

EMBED_ON_LOOP = """
async def import_company_products(parsed):
    embeddings = embed_texts(parsed)
    return embeddings
"""

EMBED_OFFLOADED = """
async def import_company_products(parsed):
    embeddings = await asyncio.to_thread(embed_texts, parsed)
    return embeddings
"""

PARSE_ON_LOOP = """
async def import_company_products(filename, data):
    parsed = parse_product_upload(filename, data)
    return parsed
"""

PARSE_OFFLOADED = """
async def import_company_products(filename, data):
    parsed = await asyncio.to_thread(parse_product_upload, filename, data)
    return parsed
"""

TRENDS_ON_LOOP = """
async def fetch_google_trends_hk():
    pytrends = TrendReq(hl="zh-HK", tz=480)
    return pytrends
"""

TRENDS_OFFLOADED = """
def _fetch_hk_titles():
    pytrends = TrendReq(hl="zh-HK", tz=480)
    return pytrends


async def fetch_google_trends_hk():
    return await asyncio.to_thread(_fetch_hk_titles)
"""

RUN_IN_THREADPOOL = """
async def handler():
    return await run_in_threadpool(embed_texts, ["doc"])
"""

RUN_IN_EXECUTOR = """
async def handler(loop):
    return await loop.run_in_executor(None, embed_texts, ["doc"])
"""

NESTED_SYNC_HELPER = """
async def outer():
    def inner():
        return embed_texts(["doc"])

    return await asyncio.to_thread(inner)
"""

OFFLOAD_OTHER_ARG = """
async def handler():
    return await asyncio.to_thread(handler, embed_texts(["doc"]))
"""

SUPPRESSED = """
async def handler():
    return embed_texts(["doc"])  # async-blocking-allow: tiny fixture catalog
"""

BARE_MARKER = """
async def handler():
    return embed_texts(["doc"])  # async-blocking-allow:
"""


def calls(source: str) -> list[tuple[str, str]]:
    return [(finding.function, finding.call) for finding in check_source(source, "synthetic.py")]


def test_embed_on_loop_is_flagged():
    assert calls(EMBED_ON_LOOP) == [("import_company_products", "embed_texts")]


def test_embed_offloaded_passes():
    assert check_source(EMBED_OFFLOADED, "synthetic.py") == []


def test_parse_on_loop_is_flagged():
    assert calls(PARSE_ON_LOOP) == [("import_company_products", "parse_product_upload")]


def test_parse_offloaded_passes():
    assert check_source(PARSE_OFFLOADED, "synthetic.py") == []


def test_trends_on_loop_is_flagged():
    assert calls(TRENDS_ON_LOOP) == [("fetch_google_trends_hk", "TrendReq")]


def test_trends_offloaded_passes():
    assert check_source(TRENDS_OFFLOADED, "synthetic.py") == []


@pytest.mark.parametrize(
    "call",
    [
        "requests.get('https://example.com')",
        "time.sleep(1)",
        "subprocess.run(['ls'])",
        "httpx.get('https://example.com')",
        "httpx.Client()",
        "os.system('ls')",
        "urllib.request.urlopen('https://example.com')",
    ],
)
def test_blocking_api_inside_async_is_flagged(call: str):
    source = f"async def handler():\n    {call}\n    return None\n"
    assert [name for _, name in calls(source)] == [call.split("(")[0]]


def test_async_client_and_asyncio_sleep_pass():
    source = """
async def handler():
    client = httpx.AsyncClient()
    await asyncio.sleep(1)
    return client
"""
    assert check_source(source, "synthetic.py") == []


def test_run_in_threadpool_and_executor_pass():
    assert check_source(RUN_IN_THREADPOOL, "synthetic.py") == []
    assert check_source(RUN_IN_EXECUTOR, "synthetic.py") == []


def test_nested_sync_helper_is_not_scanned():
    assert check_source(NESTED_SYNC_HELPER, "synthetic.py") == []


def test_other_args_to_to_thread_are_still_scanned():
    assert calls(OFFLOAD_OTHER_ARG) == [("handler", "embed_texts")]


def test_suppression_requires_a_reason():
    assert check_source(SUPPRESSED, "synthetic.py") == []
    assert calls(BARE_MARKER) == [("handler", "embed_texts")]


def test_repo_tree_passes():
    failures = []
    for path in scope_files():
        rel = path.relative_to(ROOT).as_posix()
        findings = check_source(path.read_text(encoding="utf-8"), rel)
        failures.extend(f"{f.file}:{f.line} {f.function}: {f.message}" for f in findings)
    assert failures == []
