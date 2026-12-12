from __future__ import annotations

import json
from types import SimpleNamespace

from internal.knowledge_sources.normalizer import (
    MAX_KNOWLEDGE_SLICES,
    MAX_SLICE_CHARS,
    NormalizeLimits,
    normalize_mcp_content,
)


def test_large_json_array_bounded_to_five_slices_and_1200_chars() -> None:
    items = [
        {
            "id": f"doc-{i}" if i % 2 == 1 else "",
            "title": f"Promo {i}",
            "text": f"Summer promo item {i}: " + ("A" * 1800),
        }
        for i in range(1, 13)
    ]
    payload = [{"type": "text", "text": json.dumps(items)}]

    res = normalize_mcp_content(
        payload, source_slug="acme-kb", tool_name="search_docs"
    )

    assert res.source_slug == "acme-kb"
    assert res.error is None
    assert res.auth_required is False
    assert res.truncated is True
    assert len(res.slices) == MAX_KNOWLEDGE_SLICES
    for sl in res.slices:
        assert len(sl.text) <= MAX_SLICE_CHARS
    assert res.slices[0].ref == "doc-1"
    assert res.slices[0].title == "Promo 1"
    assert res.slices[1].ref == "acme-kb:search_docs#2"
    assert res.slices[1].title == "Promo 2"


def test_unwraps_common_json_wrapper_keys() -> None:
    wrapped = {
        "results": [
            {"url": "https://kb.acme.example/a", "name": "Branch A", "snippet": "Open 10-9"},
            {"doc_id": "faq-2", "heading": "Returns", "body": "14-day return window"},
        ]
    }
    res = normalize_mcp_content(
        [{"type": "text", "text": json.dumps(wrapped)}],
        source_slug="acme-kb",
        tool_name="lookup",
    )
    assert res.truncated is False
    assert len(res.slices) == 2
    assert res.slices[0].ref == "https://kb.acme.example/a"
    assert res.slices[0].title == "Branch A"
    assert res.slices[0].text == "Open 10-9"
    assert res.slices[1].ref == "faq-2"
    assert res.slices[1].title == "Returns"
    assert res.slices[1].text == "14-day return window"


def test_plain_text_and_object_blocks_and_control_char_stripping() -> None:
    blocks = [
        SimpleNamespace(type="text", text="  Hello\x00\x07 world\nLine 2  "),
        SimpleNamespace(type="image", data="ignored"),
        {"type": "text", "text": "Second fact"},
    ]
    res = normalize_mcp_content(
        blocks, source_slug="acme-kb", tool_name="search"
    )
    assert res.truncated is False
    assert len(res.slices) == 2
    assert res.slices[0].ref == "acme-kb:search#1"
    assert res.slices[0].title is None
    assert res.slices[0].text == "Hello world\nLine 2"
    assert res.slices[1].ref == "acme-kb:search#2"
    assert res.slices[1].text == "Second fact"


def test_total_char_budget_truncates_and_stops() -> None:
    items = [{"text": "X" * 900} for _ in range(5)]
    res = normalize_mcp_content(
        [{"type": "text", "text": json.dumps(items)}],
        source_slug="acme-kb",
        tool_name="search",
        limits=NormalizeLimits(max_total_chars=2000),
    )
    assert res.truncated is True
    assert sum(len(s.text) for s in res.slices) == 2000
    assert len(res.slices) == 3
    assert len(res.slices[2].text) == 200


def test_dict_without_known_text_key_falls_back_to_json() -> None:
    res = normalize_mcp_content(
        {"sku": "SKU-99", "price_hkd": 199},
        source_slug="acme-kb",
        tool_name="get_item",
    )
    assert len(res.slices) == 1
    assert res.slices[0].ref == "acme-kb:get_item#1"
    assert '"sku": "SKU-99"' in res.slices[0].text


def test_plain_document_dict_with_text_preserves_id_and_title() -> None:
    res = normalize_mcp_content(
        {"id": "doc-42", "title": "Summer Promo", "text": "20% off in store"},
        source_slug="acme-kb",
        tool_name="lookup",
    )
    assert res.truncated is False
    assert len(res.slices) == 1
    assert res.slices[0].ref == "doc-42"
    assert res.slices[0].title == "Summer Promo"
    assert res.slices[0].text == "20% off in store"


def test_trailing_empty_candidates_do_not_set_truncated() -> None:
    items = [{"id": f"doc-{i}", "text": f"fact {i}"} for i in range(1, 6)]
    items.append({"id": "blank", "text": "   "})
    res = normalize_mcp_content(
        [{"type": "text", "text": json.dumps(items)}],
        source_slug="acme-kb",
        tool_name="search",
    )
    assert len(res.slices) == 5
    assert res.truncated is False


def test_empty_and_invalid_json_and_input_truncated_flag() -> None:
    empty = normalize_mcp_content(
        None, source_slug="acme-kb", tool_name="search", input_truncated=True
    )
    assert empty.slices == []
    assert empty.truncated is True

    malformed = normalize_mcp_content(
        [{"type": "text", "text": "{not-json"}],
        source_slug="acme-kb",
        tool_name="search",
    )
    assert len(malformed.slices) == 1
    assert malformed.slices[0].text == "{not-json"
