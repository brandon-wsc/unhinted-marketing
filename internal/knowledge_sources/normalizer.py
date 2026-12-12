"""Generic normalizer for outbound MCP CallToolResult payloads (ADR 0075 §3).

Converts arbitrary MCP ``text`` / JSON content blocks into bounded
``QueryKnowledgeSlice`` objects so Unhinted never needs per-customer ontology
schema mapping in MVP.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from schemas.tools import QueryKnowledgeSlice, QueryKnowledgeSourceResponse

MAX_KNOWLEDGE_SLICES = 5
MAX_SLICE_CHARS = 1200
MAX_TOTAL_CHARS = 5000

_WRAPPER_LIST_KEYS = ("results", "items", "documents", "hits", "chunks", "nodes", "data")
_TITLE_KEYS = ("title", "name", "heading")
_REF_KEYS = ("ref", "url", "uri", "id", "doc_id", "document_id")
_TEXT_KEYS = ("text", "content", "snippet", "body", "summary", "description")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class NormalizeLimits:
    max_slices: int = MAX_KNOWLEDGE_SLICES
    max_slice_chars: int = MAX_SLICE_CHARS
    max_total_chars: int = MAX_TOTAL_CHARS


def _clean_text(raw: str) -> str:
    return _CONTROL_RE.sub("", raw).strip()


def _first_non_empty_str(
    mapping: Mapping[object, object], keys: tuple[str, ...]
) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, (str, int, float)) and not isinstance(val, bool):
            text = _clean_text(str(val))
            if text:
                return text
    return None


def _extract_dict_text(item: Mapping[object, object]) -> str:
    direct = _first_non_empty_str(item, _TEXT_KEYS)
    if direct is not None:
        return direct
    if any(key in item for key in _TEXT_KEYS):
        return ""
    return _clean_text(json.dumps(item, ensure_ascii=False, sort_keys=True))


def _expand_json_value(parsed: object) -> list[object]:
    if isinstance(parsed, list):
        return list(parsed)
    if isinstance(parsed, Mapping):
        for key in _WRAPPER_LIST_KEYS:
            wrapped = parsed.get(key)
            if isinstance(wrapped, list):
                return list(wrapped)
        return [parsed]
    return [parsed]


def _parse_text_block(text: str) -> list[object]:
    stripped = text.strip()
    if not stripped:
        return []
    if stripped[0] in "[{":
        try:
            parsed: object = json.loads(stripped)
        except json.JSONDecodeError:
            return [stripped]
        return _expand_json_value(parsed)
    return [stripped]


def _extract_mapping_block(block: Mapping[object, object]) -> list[object]:
    block_type = block.get("type")
    if block_type == "text":
        return _parse_text_block(str(block.get("text", "")))
    if block_type is None:
        return _expand_json_value(block)
    return []


def _extract_block(block: object) -> list[object]:
    if isinstance(block, str):
        return _parse_text_block(block)
    if isinstance(block, Mapping):
        return _extract_mapping_block(block)
    if getattr(block, "type", None) == "text":
        block_text = getattr(block, "text", None)
        if isinstance(block_text, str):
            return _parse_text_block(block_text)
    return []


def _extract_candidates(content: object) -> list[object]:
    if content is None:
        return []
    if isinstance(content, (str, Mapping)):
        return _extract_block(content)
    if not isinstance(content, Sequence):
        return [str(content)]
    candidates: list[object] = []
    for block in content:
        candidates.extend(_extract_block(block))
    return candidates


def _candidate_to_fields(
    item: object, *, source_slug: str, tool_name: str, index: int
) -> tuple[str, str | None, str] | None:
    fallback_ref = f"{source_slug}:{tool_name}#{index}"
    if isinstance(item, Mapping):
        ref = _first_non_empty_str(item, _REF_KEYS) or fallback_ref
        title = _first_non_empty_str(item, _TITLE_KEYS)
        text = _extract_dict_text(item)
    else:
        ref = fallback_ref
        title = None
        text = _clean_text(str(item))
    if not text:
        return None
    return ref, title, text


def normalize_mcp_content(
    content: object,
    *,
    source_slug: str,
    tool_name: str,
    limits: NormalizeLimits | None = None,
    input_truncated: bool = False,
) -> QueryKnowledgeSourceResponse:
    """Normalize MCP tool output into bounded ``QueryKnowledgeSlice`` entries."""
    cfg = limits or NormalizeLimits()
    candidates = _extract_candidates(content)
    slices: list[QueryKnowledgeSlice] = []
    truncated = input_truncated
    total_chars = 0

    for idx, item in enumerate(candidates, start=1):
        fields = _candidate_to_fields(
            item, source_slug=source_slug, tool_name=tool_name, index=idx
        )
        if fields is None:
            continue
        if len(slices) >= cfg.max_slices:
            truncated = True
            break
        ref, title, text = fields
        remaining = cfg.max_total_chars - total_chars
        if remaining <= 0:
            truncated = True
            break
        cap = min(cfg.max_slice_chars, remaining)
        if len(text) > cap:
            text = text[:cap]
            truncated = True
        slices.append(QueryKnowledgeSlice(ref=ref, title=title, text=text))
        total_chars += len(text)

    return QueryKnowledgeSourceResponse(
        source_slug=source_slug,
        slices=slices,
        truncated=truncated,
    )
