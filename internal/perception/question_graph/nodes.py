"""Question worker graph nodes (ADR 0018 + ADR 0078).

3-step zero-Tavily pipeline: select_signals -> product_match -> compose_questions.
Node names are the pipeline contract. Tests mock ``complete_json`` / repos at
this module's namespace, same style as session node tests.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any

from internal.llm.recorder import mark_last_call
from internal.llm.router import (
    LlmProviderError,
    ModelTier,
    complete_json,
    has_llm_credentials,
)
from internal.memory.repos import (
    list_companies,
    list_products,
    list_top_signals,
)
from internal.perception.official_ingest import ingest_official_calendar
from internal.perception.question_graph import prompts
from internal.perception.question_graph.context import get_db
from internal.perception.question_graph.state import QuestionGraphState
from internal.perception.rss_news import ingest_rss_news

logger = logging.getLogger(__name__)

THIN_CORPUS = 5
CORPUS_LIMIT = 30
SHORTLIST_MAX = 10
PRODUCTS_PER_CANDIDATE = 2
CALENDAR_SOURCES = ("hk_holiday", "hk_festival")
TIMING_SOURCES = (
    "hk_holiday",
    "hk_festival",
    "google_news_hk",
    "yahoo_news_hk",
)

_TOPIC_STOP = frozenset(
    {
        "hk",
        "hong",
        "kong",
        "hongkong",
        "the",
        "and",
        "for",
        "news",
        "live",
        "show",
        "sale",
        "new",
        "香港",
        "熱話",
        "熱搜",
        "新聞",
        "最新",
        "推出",
        "新品",
        "展覽",
        "聯乘",
        "合作",
        "周末",
        "週末",
        "人潮",
        "訊號",
        "天氣",
        "專訪",
        "消息",
    }
)
_CELEB_MARKERS = ("緋聞", "戀情", "撻著", "離婚", "分手", "出軌", "約會")

FALLBACK_TEMPLATES = [
    "「{title}」呢單，點出 post 先有畫面、又唔好似新聞稿？",
    "幫我用「{title}」寫個 post，輕鬆啲，唔好板起塊面。",
    "「{title}」抽返個人性出嚟，我哋可以點入戲？",
    "「{title}」呢個熱話，點講先似朋友講、唔似公關？",
    "「{title}」可以點橋去我哋產品，一句有畫面？",
]


def signal_to_dict(s: Any) -> dict[str, Any]:
    metrics = dict(getattr(s, "metrics", None) or {})
    source = str(getattr(s, "source", "") or "")
    track = str(getattr(s, "track", "") or ("calendar" if source in CALENDAR_SOURCES else "rss"))
    excerpt = getattr(s, "excerpt", None)
    fact_summary = str(metrics.get("fact_summary") or excerpt or getattr(s, "title", "") or "")
    implied_public_mood = str(metrics.get("implied_public_mood") or "")
    trigger_window = metrics.get("trigger_window")
    return {
        "signal_id": s.signal_id,
        "source": source,
        "track": track,
        "title": s.title,
        "url": getattr(s, "url", None),
        "excerpt": excerpt,
        "metrics": metrics,
        "fact_summary": fact_summary,
        "implied_public_mood": implied_public_mood,
        "trigger_window": str(trigger_window) if trigger_window else None,
    }


def _norm_text(value: str) -> str:
    return re.sub(r"[\s　，。、「」！？!?,.\-—]+", "", (value or "")).lower()


def topic_key(title: str) -> str:
    """Collapse IP/trend variants (Chiikawa 展覽 / Chiikawa 聯乘 -> chiikawa)."""
    raw = title or ""
    latin = [t for t in re.findall(r"[a-z0-9]{3,}", raw.lower()) if t not in _TOPIC_STOP]
    cjk = [t for t in re.findall(r"[\u4e00-\u9fff]{2,}", raw) if t not in _TOPIC_STOP]
    if latin:
        return latin[0]
    if cjk:
        return cjk[0]
    return _norm_text(raw)[:16] or "topic"


def _cluster_cap(items: list[dict[str, Any]], *, limit: int | None = None) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        key = topic_key(item.get("title") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if limit is not None and len(out) >= limit:
            break
    return out


def _looks_like_ip_or_celeb(title: str) -> bool:
    key = topic_key(title)
    if re.fullmatch(r"[a-z][a-z0-9]{3,}", key):
        return True
    return any(marker in (title or "") for marker in _CELEB_MARKERS)


def _is_calendar_signal(cand: dict[str, Any]) -> bool:
    return cand.get("track") == "calendar" or cand.get("source") in CALENDAR_SOURCES


def _flags(state: QuestionGraphState, *add: str) -> list[str]:
    return [*(state.get("quality_flags") or []), *add]


def _append_fingerprint(kws: list[str], value: Any) -> None:
    text = str(value or "").strip()
    if len(text) >= 2 and text not in kws:
        kws.append(text)


def _append_profile_fingerprint(kws: list[str], profile: dict[str, Any]) -> None:
    for key in ("category", "industry", "inferred_category"):
        _append_fingerprint(kws, profile.get(key))
    for key in ("keywords", "inferred_keywords"):
        extra = profile.get(key)
        if isinstance(extra, list):
            for item in extra[:10]:
                _append_fingerprint(kws, item)


def _fingerprint_keywords(state: QuestionGraphState) -> list[str]:
    """Company fingerprint: name tokens + profile + inferred keys + products + audience."""
    kws: list[str] = []
    for tok in re.split(r"[\s,，/・|｜\-—()（）]+", state.get("company_name") or ""):
        _append_fingerprint(kws, tok)
    _append_profile_fingerprint(kws, state.get("profile") or {})
    for name in (state.get("product_names") or [])[:20]:
        _append_fingerprint(kws, name)
    for row in (state.get("audience") or [])[:10]:
        _append_fingerprint(kws, row.get("label"))
    return kws


def _keyword_score(text: str, keywords: list[str]) -> int:
    low = (text or "").lower()
    return sum(1 for kw in keywords if kw.lower() in low)


def _signal_fingerprint_score(cand: dict[str, Any], keywords: list[str]) -> int:
    blob = " ".join(
        [
            str(cand.get("title") or ""),
            str(cand.get("fact_summary") or ""),
            str(cand.get("implied_public_mood") or ""),
        ]
    )
    return _keyword_score(blob, keywords)


def _fingerprint_summary(state: QuestionGraphState, keywords: list[str]) -> str:
    return "\n".join(
        [
            f"Company: {state.get('company_name') or ''} ({state.get('company_slug') or ''})",
            f"Fingerprint keywords: {json.dumps(keywords, ensure_ascii=False)}",
            f"Products: {json.dumps((state.get('product_names') or [])[:10], ensure_ascii=False)}",
            f"Audience: {json.dumps((state.get('audience') or [])[:6], ensure_ascii=False)}",
        ]
    )


def _candidates_brief(candidates: list[dict[str, Any]]) -> str:
    rows = []
    for c in candidates:
        row: dict[str, Any] = {
            "signal_id": c["signal_id"],
            "title": c["title"],
            "track": c.get("track") or "rss",
            "fact_summary": (c.get("fact_summary") or c.get("excerpt") or "")[:300],
        }
        if c.get("implied_public_mood"):
            row["implied_public_mood"] = str(c["implied_public_mood"])[:200]
        if c.get("trigger_window"):
            row["trigger_window"] = str(c["trigger_window"])[:100]
        if c.get("matched_products"):
            row["matched_products"] = c["matched_products"]
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False, indent=2)


def _title_blocked_by_org(title: str, org_names: set[str]) -> bool:
    low = (title or "").lower()
    return any(len(name) >= 2 and name.lower() in low for name in org_names)


def match_products_for_signal(
    products: list[Any],
    cand: dict[str, Any],
    *,
    limit: int = PRODUCTS_PER_CANDIDATE,
) -> list[str]:
    """Read-only org product match against signal title, summary, and mood."""
    text = " ".join(
        [
            str(cand.get("title") or ""),
            str(cand.get("excerpt") or ""),
            str(cand.get("fact_summary") or ""),
            str(cand.get("implied_public_mood") or ""),
        ]
    ).lower()
    out: list[str] = []
    for p in products:
        name = (getattr(p, "name", None) or "").strip()
        if not name:
            continue
        doc = (getattr(p, "search_document", None) or "").strip()
        tokens = [
            t
            for t in re.split(r"[\s,，/・|｜\-—()（）]+", f"{name} {doc[:200]}")
            if len(t) >= 2
        ]
        if any(t.lower() in text for t in tokens):
            out.append(name)
        if len(out) >= limit:
            break
    return out


async def _ensure_timing_corpus(db: Any, flags: list[str]) -> list[dict[str, Any]]:
    sources = list(TIMING_SOURCES)
    signals = await list_top_signals(db, limit=CORPUS_LIMIT, region="HK", sources=sources)
    if len(signals) < THIN_CORPUS:
        try:
            await ingest_official_calendar(db)
        except Exception:
            logger.exception("select_signals: calendar ingest failed")
            flags.append("calendar_ingest_failed")
        try:
            await ingest_rss_news(db)
        except Exception:
            logger.exception("select_signals: RSS ingest failed")
            flags.append("rss_ingest_failed")
        signals = await list_top_signals(db, limit=CORPUS_LIMIT, region="HK", sources=sources)
    return [signal_to_dict(s) for s in signals]


async def select_signals(state: QuestionGraphState) -> dict[str, Any]:
    """Step 1: load HK calendar + RSS signals, block org/celeb noise, rank calendar-first."""
    db = get_db()
    flags: list[str] = []
    candidates = await _ensure_timing_corpus(db, flags)

    own_name = (state.get("company_name") or "").strip().lower()
    companies = await list_companies(db)
    org_names = {
        (c.name or "").strip()
        for c in companies
        if (c.name or "").strip() and (c.name or "").strip().lower() != own_name
    }

    survivors = [c for c in candidates if not _title_blocked_by_org(c["title"], org_names)]
    if len(survivors) < len(candidates):
        flags.append("org_mentions_blocked")

    keywords = _fingerprint_keywords(state)
    filtered: list[dict[str, Any]] = []
    dropped_ip = 0
    for c in survivors:
        if (
            not _is_calendar_signal(c)
            and _looks_like_ip_or_celeb(c["title"])
            and _signal_fingerprint_score(c, keywords) <= 0
        ):
            dropped_ip += 1
            continue
        filtered.append(c)
    if dropped_ip:
        flags.append("no_bridge_ip_blocked")

    if not keywords:
        flags.append("cold_start_diversity")
        ordered = sorted(filtered, key=lambda c: (0 if _is_calendar_signal(c) else 1))
        return {
            "selected": _cluster_cap(ordered, limit=SHORTLIST_MAX),
            "quality_flags": _flags(state, *flags),
        }

    ranked = sorted(
        filtered,
        key=lambda c: (
            0 if _is_calendar_signal(c) else 1,
            -_signal_fingerprint_score(c, keywords),
        ),
    )
    selected = _cluster_cap(ranked, limit=SHORTLIST_MAX)
    return {
        "selected": selected,
        "quality_flags": _flags(state, *flags),
    }


async def product_match(state: QuestionGraphState) -> dict[str, Any]:
    """Step 2: attach org catalog products per candidate. Read-only (ADR 0011)."""
    db = get_db()
    candidates = state.get("selected") or []
    products = await list_products(
        db, company_id=uuid.UUID(state["company_id"]), owner_scope="org"
    )
    matched = [
        {**c, "matched_products": match_products_for_signal(products, c)}
        for c in candidates
    ]
    return {"matched": matched}


def _pad_questions(
    candidates: list[dict[str, Any]],
    recent: set[str],
    existing: int,
    *,
    used_topics: set[str],
    recent_signal_ids: set[str],
    recent_topics: set[str],
) -> list[dict[str, Any]]:
    """Template pad from real selected candidates only — never fake signal refs."""
    out: list[dict[str, Any]] = []
    if not candidates:
        return out
    i = 0
    while len(out) < 5 - existing and i < len(candidates) * len(FALLBACK_TEMPLATES):
        cand = candidates[i % len(candidates)]
        text = FALLBACK_TEMPLATES[i % len(FALLBACK_TEMPLATES)].format(title=cand["title"][:60])
        i += 1
        key = topic_key(cand["title"])
        sid = cand["signal_id"]
        if _norm_text(text) in recent:
            continue
        if key in used_topics or key in recent_topics:
            continue
        if sid in recent_signal_ids:
            continue
        used_topics.add(key)
        out.append(
            {
                "id": f"fallback-q{existing + len(out) + 1}",
                "text": text,
                "rationale": None,
                "source_signal_ids": [sid],
                "persona_slug": None,
            }
        )
    return out


def _candidate_by_id(candidates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["signal_id"]: c for c in candidates}


def _question_topics(refs: list[str], by_id: dict[str, dict[str, Any]]) -> set[str]:
    keys: set[str] = set()
    for sid in refs:
        cand = by_id.get(sid)
        if cand:
            keys.add(topic_key(cand.get("title") or ""))
    return keys


def _composed_text_and_refs(q: Any, valid_ids: set[str]) -> tuple[str, list[str]] | None:
    if not isinstance(q, dict):
        return None
    text = str(q.get("text") or "").strip()
    if not text:
        return None
    refs = [sid for sid in (q.get("source_signal_ids") or []) if sid in valid_ids]
    if not refs:
        return None
    return text, refs


def _take_composed_question(
    q: Any,
    i: int,
    *,
    valid_ids: set[str],
    by_id: dict[str, dict[str, Any]],
    recent: set[str],
    recent_signal_ids: set[str],
    recent_topics: set[str],
    used_topics: set[str],
    used_signals: set[str],
) -> dict[str, Any] | None:
    parsed = _composed_text_and_refs(q, valid_ids)
    if parsed is None:
        return None
    text, refs = parsed
    if _norm_text(text) in recent:
        return None
    if any(sid in recent_signal_ids for sid in refs):
        return None
    topics = _question_topics(refs, by_id)
    if topics & used_topics or topics & recent_topics:
        return None
    used_signals.update(refs)
    used_topics.update(topics)
    return {
        "id": str(q.get("id") or f"q{i + 1}"),
        "text": text,
        "rationale": (str(q["rationale"]).strip() or None) if q.get("rationale") else None,
        "source_signal_ids": refs,
        "persona_slug": q.get("persona_slug"),
    }


async def _llm_compose_questions(
    state: QuestionGraphState,
    candidates: list[dict[str, Any]],
    flags: list[str],
) -> list[Any]:
    if not candidates or not has_llm_credentials():
        return []
    voice = state.get("voice") or {}
    system = prompts.COMPOSE_SYSTEM.format(voice_block=prompts.voice_block(voice))
    user = "\n\n".join(
        [
            _fingerprint_summary(state, _fingerprint_keywords(state)),
            "Candidates (with fact_summary, implied_public_mood, matched_products):",
            _candidates_brief(candidates),
            "Recently served questions (do not repeat or lightly rephrase):",
            json.dumps((state.get("recent_texts") or [])[:20], ensure_ascii=False),
            "Recently used signal_ids (avoid repeating):",
            json.dumps((state.get("recent_signal_ids") or [])[:20], ensure_ascii=False),
        ]
    )
    try:
        raw = await complete_json(tier=ModelTier.CHEAP, system=system, user=user)
        questions = json.loads(raw).get("questions") or []
        mark_last_call(parse_ok=True)
    except LlmProviderError:
        mark_last_call(fallback_used=True)
        flags.append("compose_llm_failed")
        return []
    except Exception:
        mark_last_call(parse_ok=False, fallback_used=True)
        flags.append("compose_llm_failed")
        return []
    else:
        return questions


def _accepted_questions(
    raw_questions: list[Any],
    *,
    valid_ids: set[str],
    by_id: dict[str, dict[str, Any]],
    recent: set[str],
    recent_signal_ids: set[str],
    recent_topics: set[str],
    used_topics: set[str],
    used_signals: set[str],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for i, q in enumerate(raw_questions[:7]):
        item = _take_composed_question(
            q,
            i,
            valid_ids=valid_ids,
            by_id=by_id,
            recent=recent,
            recent_signal_ids=recent_signal_ids,
            recent_topics=recent_topics,
            used_topics=used_topics,
            used_signals=used_signals,
        )
        if item is not None:
            normalized.append(item)
    return normalized


def _extend_with_pad(
    normalized: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    recent: set[str],
    raw_questions: list[Any],
    flags: list[str],
    *,
    used_topics: set[str],
    recent_signal_ids: set[str],
    recent_topics: set[str],
    used_signals: set[str],
) -> None:
    if len(normalized) < 5:
        pad = _pad_questions(
            candidates,
            recent,
            len(normalized),
            used_topics=used_topics,
            recent_signal_ids=recent_signal_ids,
            recent_topics=recent_topics,
        )
        for p in pad:
            used_signals.update(p["source_signal_ids"])
        normalized.extend(pad)
        if pad:
            flags.append("template_only" if not raw_questions else "template_pad")


async def compose_questions(state: QuestionGraphState) -> dict[str, Any]:
    """Step 3: 5-7 zh-HK questions with voice; real signal refs; dedupe vs recent serves."""
    candidates = state.get("matched") or state.get("selected") or []
    recent = {_norm_text(t) for t in (state.get("recent_texts") or [])}
    flags: list[str] = []
    raw_questions = await _llm_compose_questions(state, candidates, flags)

    valid_ids = {c["signal_id"] for c in candidates}
    by_id = _candidate_by_id(candidates)
    recent_signal_ids = {str(sid) for sid in (state.get("recent_signal_ids") or []) if sid}
    recent_topics = {topic_key(t) for t in (state.get("recent_texts") or [])}
    used_topics: set[str] = set()
    used_signals: set[str] = set()
    normalized = _accepted_questions(
        raw_questions,
        valid_ids=valid_ids,
        by_id=by_id,
        recent=recent,
        recent_signal_ids=recent_signal_ids,
        recent_topics=recent_topics,
        used_topics=used_topics,
        used_signals=used_signals,
    )
    _extend_with_pad(
        normalized,
        candidates,
        recent,
        raw_questions,
        flags,
        used_topics=used_topics,
        recent_signal_ids=recent_signal_ids,
        recent_topics=recent_topics,
        used_signals=used_signals,
    )

    return {
        "questions": normalized[:7],
        "used_signal_ids": sorted(used_signals),
        "quality_flags": _flags(state, *flags),
    }


PIPELINE = [
    ("select_signals", select_signals),
    ("product_match", product_match),
    ("compose_questions", compose_questions),
]
