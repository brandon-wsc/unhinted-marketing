"""Deterministic + semantic research gate (ADR 0009)."""

from __future__ import annotations

import re

from internal.session.semantic_gate import classify_semantic_route
from internal.session.state import MODE_PREVIEW

# ``research.query_source`` provenance — who wrote ``search_queries``.
QUERY_SOURCE_LLM = "llm"
QUERY_SOURCE_NORMALIZE = "normalize"
QUERY_SOURCE_FALLBACK = "fallback"

# Pure greetings / product-howto — skip Tavily / research (regex fallback).
_SKIP_RESEARCH = re.compile(
    r"("
    r"^你好[啊阿嗎嘛]?[!！.。]*$"
    r"|^hello[!!.]*$"
    r"|^hi[!!.]*$"
    r"|^hey[!!.]*$"
    r"|點用|怎么用|怎麼用|如何使用|what can you do|how do (i|you) use"
    r"|你係邊個|你是谁|who are you"
    r")",
    re.IGNORECASE,
)

# Likely wants market / current facts (regex fallback when semantic unavailable).
_NEEDS_FACTS = re.compile(
    r"("
    r"熱話|热话|趨勢|趋势|trend|熱搜|热搜"
    r"|而家|依家|最近|今日|今次|latest|news|新聞|新闻"
    r"|興唔興|够不够|夠唔夠|數據|数据|排名|rank"
    r"|香港|hong kong|\bhk\b"
    r"|市場|市场|market"
    r")",
    re.IGNORECASE,
)


def _regex_research_pass(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    if _SKIP_RESEARCH.search(raw):
        return False
    return bool(_NEEDS_FACTS.search(raw))


def research_pass_for_route(route: str | None, text: str) -> bool:
    """Map semantic route → research_rule_pass; regex if route is None."""
    if route == "need_search":
        return True
    if route in ("chitchat", "act_no_search"):
        return False
    return _regex_research_pass(text)


def research_rule_pass(text: str) -> bool:
    """True = allow research path (still need classifier need_facts).

    Prefer semantic-router (FastEmbed). Only ``need_search`` passes.
    ``chitchat`` / ``act_no_search`` / unclear → false.
    If semantic is disabled or fails to init, fall back to fail-closed regex.
    """
    raw = (text or "").strip()
    if not raw:
        return False
    return research_pass_for_route(classify_semantic_route(raw), raw)


# Common product / topic nouns → English for fail-closed Tavily fallback.
_CJK_SEARCH_GLOSS: tuple[tuple[str, str], ...] = (
    ("兔糧", "rabbit food"),
    ("狗糧", "dog food"),
    ("貓糧", "cat food"),
    ("飼料", "pet feed"),
    ("周邊", "merchandise"),
    ("聯乘", "collaboration"),
    ("熱話", "trending topics"),
    ("熱搜", "hot search"),
)


def _has_latin_token(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]{2,}", text or ""))


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def gloss_cjk_search_terms(text: str) -> str:
    """Replace known CJK product/topic nouns with English keywords."""
    out = text or ""
    for zh, en in _CJK_SEARCH_GLOSS:
        if zh in out:
            out = out.replace(zh, f" {en} ")
    return " ".join(out.split())


def _push_search_query(
    raw: str, candidates: list[str], seen: set[str], max_len: int
) -> None:
    raw = (raw or "").strip()
    if not raw:
        return
    q = normalize_search_query(raw)
    if q is None:
        stripped = " ".join(re.sub(r"[\u4e00-\u9fff]+", " ", raw).split())
        if not stripped:
            return
        q = normalize_search_query(stripped) or f"{stripped} Hong Kong"
    q = q[:max_len].strip()
    key = q.lower()
    if q and key not in seen:
        seen.add(key)
        candidates.append(q)


def fallback_search_queries(
    entity: str,
    user: str,
    *,
    max_len: int = 160,
) -> list[str]:
    """Deterministic Tavily queries when the research query-gen LLM is unavailable.

    Never paste mixed-script ``entity_surface`` (e.g. ``usagi 兔糧``) as-is.
    Split Latin entity vs glossed CJK product nouns — do not glue into one
    ``Usagi rabbit food`` string.
    """
    blob = " ".join((entity or "", user or "")).strip()
    if not blob:
        return ["Hong Kong trending topics"]

    candidates: list[str] = []
    seen: set[str] = set()
    latin = " ".join(
        dict.fromkeys(re.sub(r"[\u4e00-\u9fff]+", " ", blob).split())
    )
    if latin:
        _push_search_query(latin, candidates, seen, max_len)
    for zh, en in _CJK_SEARCH_GLOSS:
        if zh in blob:
            _push_search_query(en, candidates, seen, max_len)
    return candidates[:3] or ["Hong Kong trending topics"]


def _remember_query(q: str, polished: list[str], seen: set[str]) -> None:
    q = (q or "").strip()[:200]
    if not q:
        return
    key = q.lower()
    if key in seen:
        return
    seen.add(key)
    polished.append(q)


def _polish_one(raw: str, polished: list[str], seen: set[str], max_n: int) -> bool:
    q = gloss_cjk_search_terms(raw)
    if normalize_search_query(q) is None and _has_cjk(q):
        for fb in fallback_search_queries(q, ""):
            _remember_query(fb, polished, seen)
            if len(polished) >= max_n:
                return True
        return False
    _remember_query(q, polished, seen)
    return len(polished) >= max_n


def polish_search_queries(queries: list[str], *, max_n: int = 3) -> list[str]:
    """Gloss CJK product nouns; expand mixed-script leftovers; dedupe."""
    polished: list[str] = []
    seen: set[str] = set()
    for raw in queries:
        if _polish_one(raw, polished, seen, max_n):
            return polished
    return polished


def _search_query_needs_llm(raw: str) -> bool:
    return bool(
        not raw
        or len(raw) > 80
        or raw.count("，") + raw.count(",") >= 2
        or any(
            k in raw
            for k in (
                "幫我",
                "帮我",
                "寫帖",
                "写帖",
                "做帖",
                "草稿",
                "發佈",
                "发布",
                # Spoken / clause markers — not atomic search terms
                "想食",
                "嘅",
                "係咪",
                "有冇",
                "點樣",
                "怎么",
                "怎麼",
                "什麼",
                "什么",
                "一下",
                "幫",
                "帮",
            )
        )
        or (_has_latin_token(raw) and _has_cjk(raw))
        or len(raw.split()) > 8
    )


def normalize_search_query(text: str, *, max_len: int = 160) -> str | None:
    """Cheap rewrite only when text is already keyword-like; None = need LLM.

    Spoken Cantonese / full clauses must NOT become Tavily queries (e.g.
    ``usagi想食嘅兔糧`` → None so the query-gen sub-agent emits atomic keywords).
    Mixed Latin+CJK entity pastes (``usagi 兔糧``) also force LLM expansion.
    """
    raw = " ".join((text or "").split())
    if _search_query_needs_llm(raw):
        return None
    q = raw
    lower = q.lower()
    if "hong kong" not in lower and "香港" not in q and not re.search(r"\bhk\b", lower):
        q = f"{q} Hong Kong"
    return q[:max_len].strip() or None


# ADR 0062 / ADR 0003 — pre-agent confirm intercept. Confirm-adjacent wording
# in PREVIEW mode routes to ack_confirm deterministically; it never reaches
# the model. Same phrase gate the pre-cutover intent heuristic used, plus the
# status-check wording ADR 0062 names (「搞掂未」).
CONFIRM_PHRASES = ("可以出", "confirm", "publish", "發佈", "发布", "搞掂未")


def confirm_adjacent(text: str, mode: str) -> bool:
    """True when PREVIEW-mode wording is confirm-adjacent — deterministic."""
    if mode != MODE_PREVIEW:
        return False
    lower = text.lower()
    return any(k in lower for k in CONFIRM_PHRASES)
