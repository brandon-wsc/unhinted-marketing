"""HK social craft helpers — see docs/VOICE.md and docs/knowledge/MODEL.md."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

# Default when company.profile.roast_level is missing or invalid.
DEFAULT_ROAST_LEVEL = 1
MAX_ROAST_LEVEL = 3
DEFAULT_LOCALE = "zh-HK"
MAX_FORBIDDEN_PHRASES = 15
MAX_EXEMPLAR_CAPTIONS = 3
MAX_EXEMPLAR_CHARS = 150

ROAST_LEVEL_LABELS: dict[int, str] = {
    0: "穩陣 — clear benefit, soft CTA, light humour only",
    1: "輕鬆小編 — warm zh-HK spoken, scene hook, mild wit (default)",
    2: "港式抽水 — trend parody / local punchline; product still lands",
    3: "抽水王 — max meme energy; grounded; no cruelty or fake news",
}


def normalize_roast_level(raw: Any) -> int:
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_ROAST_LEVEL
    return max(0, min(MAX_ROAST_LEVEL, level))


def roast_level_from_profile(profile: dict[str, Any] | None) -> int:
    if not profile:
        return DEFAULT_ROAST_LEVEL
    return normalize_roast_level(profile.get("roast_level"))


def normalize_exemplar_captions(raw: Any) -> list[str]:
    """≤3 captions × ≤150 chars; drop empties; preserve order."""
    if not isinstance(raw, list):
        return []
    caps: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cap = item.strip()[:MAX_EXEMPLAR_CHARS]
        if not cap or cap in seen:
            continue
        seen.add(cap)
        caps.append(cap)
        if len(caps) >= MAX_EXEMPLAR_CAPTIONS:
            break
    return caps


def prepend_exemplar_caption(existing: list[str] | Any, caption: str) -> list[str]:
    """Promote a draft caption to the front of the exemplar list (K5)."""
    base = normalize_exemplar_captions(existing)
    cap = caption.strip()[:MAX_EXEMPLAR_CHARS]
    if not cap:
        return base
    return normalize_exemplar_captions([cap, *base])


def voice_pack(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Compressed brand voice for LLM payloads (MODEL voice_pack)."""
    profile = dict(profile or {})
    level = roast_level_from_profile(profile)
    locale_raw = profile.get("locale")
    locale = (
        locale_raw.strip()
        if isinstance(locale_raw, str) and locale_raw.strip()
        else DEFAULT_LOCALE
    )
    out: dict[str, Any] = {
        "craft": "hk_social_editor",
        "roast_level": level,
        "roast_level_label": ROAST_LEVEL_LABELS[level],
        "locale": locale,
    }

    phrases = profile.get("forbidden_phrases") or []
    if isinstance(phrases, list):
        cleaned = [str(p).strip() for p in phrases if str(p).strip()][:MAX_FORBIDDEN_PHRASES]
        if cleaned:
            out["forbidden_phrases"] = cleaned

    tone = profile.get("tone_notes")
    if isinstance(tone, str) and tone.strip():
        out["tone_notes"] = tone.strip()

    caps = normalize_exemplar_captions(profile.get("exemplar_captions"))
    if caps:
        out["exemplar_captions"] = caps

    return out


def voice_context(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Alias for voice_pack (legacy call sites)."""
    return voice_pack(profile)


def audience_catalog_entry(
    *,
    slug: str,
    name: str | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, str]:
    """One compressed audience row for session (MODEL audience_catalog)."""
    profile = dict(profile or {})
    label = str(profile.get("label") or name or slug).strip() or slug
    hook = profile.get("hook")
    if not isinstance(hook, str) or not hook.strip():
        prefs = profile.get("content_preferences") or []
        if isinstance(prefs, list) and prefs:
            hook = str(prefs[0]).strip()
        else:
            desc = profile.get("description")
            hook = str(desc).strip() if isinstance(desc, str) else ""
    if not hook:
        hook = "HK audience"
    return {"slug": slug, "label": label, "hook": hook[:160]}


def audience_catalog_from_entities(personas: list[Any]) -> list[dict[str, str]]:
    """Compress persona entities → audience_catalog (no raw profile dump)."""
    out: list[dict[str, str]] = []
    for persona in personas:
        slug = getattr(persona, "slug", None) or ""
        if not slug:
            continue
        out.append(
            audience_catalog_entry(
                slug=slug,
                name=getattr(persona, "name", None),
                profile=getattr(persona, "profile", None),
            )
        )
    return out


VoiceField = Literal["caption", "hashtags", "cta"]
VoiceSeverity = Literal["hard", "warning"]
VoiceSource = Literal["platform", "company"]

_VOICE_FIELDS: tuple[VoiceField, ...] = ("caption", "hashtags", "cta")


@dataclass(frozen=True, slots=True)
class VoiceLintRule:
    rule_id: str
    canonical: str
    variants: tuple[str, ...]
    severity: VoiceSeverity
    replacement_hint: str


@dataclass(frozen=True, slots=True)
class VoiceLintHit:
    rule_id: str
    field: VoiceField
    phrase: str
    matched_variant: str
    source: VoiceSource
    replacement_hint: str


@dataclass(frozen=True, slots=True)
class VoiceLintResult:
    hard_hits: tuple[VoiceLintHit, ...] = ()
    warnings: tuple[VoiceLintHit, ...] = ()


# ADR 0074: hard only when the phrase needs no semantic interpretation.
_PLATFORM_VOICE_RULES: tuple[VoiceLintRule, ...] = (
    VoiceLintRule("platform.empower", "賦能", ("賦能", "赋能"), "hard", "寫出具體幫助或效果"),
    VoiceLintRule("platform.closed_loop", "閉環", ("閉環", "闭环"), "hard", "寫出具體流程"),
    VoiceLintRule("platform.mutual_rush", "雙向奔赴", ("雙向奔赴", "双向奔赴"), "hard", "寫出人同品牌點樣相遇"),
    VoiceLintRule("platform.deep_link", "深度鏈接", ("深度鏈接", "深度链接"), "hard", "用連結 / deep link / 直接連到"),
    VoiceLintRule("platform.lever", "抓手", ("抓手",), "hard", "寫出實際切入點"),
    VoiceLintRule("platform.boost_traffic", "衝流量", ("衝流量", "冲流量"), "hard", "用曝光 / 人氣 / like / follow"),
    VoiceLintRule("platform.make_traffic", "做流量", ("做流量",), "hard", "用做內容 / 增加曝光"),
    VoiceLintRule("platform.grow_fans", "漲粉", ("漲粉", "涨粉"), "hard", "用多啲 fans / follow"),
    VoiceLintRule("platform.seed", "種草", ("種草", "种草"), "hard", "用推薦 / 令人想試"),
    VoiceLintRule("platform.break_circle", "破圈", ("破圈",), "hard", "用接觸新客群"),
    VoiceLintRule("platform.out_circle", "出圈", ("出圈",), "hard", "用傳開去 / 更多人識"),
    VoiceLintRule("platform.private_domain", "私域", ("私域",), "hard", "寫明 channel，例如 IG DM / WhatsApp"),
    VoiceLintRule("platform.public_domain", "公域", ("公域",), "hard", "寫明公開平台"),
    VoiceLintRule("platform.sell_goods", "帶貨", ("帶貨", "带货"), "hard", "用推產品 / sell"),
    VoiceLintRule("platform.hit_product", "爆款", ("爆款",), "hard", "用熱賣 / 好多人買"),
    VoiceLintRule("platform.expand_capacity", "擴容", ("擴容", "扩容"), "hard", "用拉闊 / 掰大 / 加大（行李或袋）或加容量"),
    VoiceLintRule("platform.trolley_box", "拉桿箱", ("拉桿箱", "拉杆箱"), "hard", "用個喼 / 行李喼"),
    VoiceLintRule("platform.pr_share", "今日想同大家分享", ("今日想同大家分享",), "hard", "用一個生活畫面開頭"),
    VoiceLintRule("platform.pr_debut", "驚喜登場", ("驚喜登場", "惊喜登场"), "hard", "直接講出場景"),
    VoiceLintRule("platform.pr_ready", "大家準備好未", ("大家準備好未", "大家准备好未"), "hard", "用一個生活畫面開頭"),
    VoiceLintRule("platform.traffic", "流量", ("流量",), "warning", "如果指曝光，用 like / follow / 曝光 / 人氣；指 data 用量可保留"),
    VoiceLintRule("platform.ecosystem", "生態", ("生態", "生态"), "warning", "如果係 corporate buzzword，寫出具體關係；字面生態可保留"),
    VoiceLintRule("platform.immersive", "沉浸式", ("沉浸式",), "warning", "用代入感 / immersive 等自然講法"),
    VoiceLintRule("platform.handle", "拿捏", ("拿捏",), "warning", "用掌握 / 搞掂 / 控制等自然講法"),
    VoiceLintRule("platform.track", "賽道", ("賽道", "赛道"), "warning", "用市場 / 類別 / 方向"),
    VoiceLintRule("platform.persona", "人設", ("人設", "人设"), "warning", "用形象 / character / 性格設定"),
    VoiceLintRule("platform.attract_fans", "吸粉", ("吸粉",), "warning", "用吸引 fans / follow"),
    VoiceLintRule("platform.funnel", "引流", ("引流",), "warning", "寫明點樣帶人入嚟，例如 click link / DM"),
    VoiceLintRule("platform.fans", "粉絲", ("粉絲", "粉丝"), "warning", "用 fans"),
    VoiceLintRule("platform.ops", "運營", ("運營", "运营"), "warning", "用打理 / 營運"),
    VoiceLintRule("platform.suitcase_box", "個箱", ("個箱", "个箱"), "warning", "如果指行李，香港口語用個喼；指紙箱或儲物箱可保留"),
    VoiceLintRule("platform.zhe", "這", ("這", "这"), "warning", "口語用呢"),
    VoiceLintRule("platform.women", "我們", ("我們", "我们"), "warning", "口語用我哋"),
    VoiceLintRule("platform.de", "的", ("的",), "warning", "口語用嘅；文言標語可保留"),
    VoiceLintRule("platform.le", "了", ("了",), "warning", "口語用咗 / 啦；文言標語可保留"),
    VoiceLintRule("platform.meiyou", "沒有", ("沒有", "没有"), "warning", "口語用冇"),
    VoiceLintRule("platform.bu", "不", ("不",), "warning", "口語用唔；文言標語可保留"),
)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


@dataclass(frozen=True, slots=True)
class _Needle:
    folded: str
    display: str
    rule_id: str
    phrase: str
    severity: VoiceSeverity
    source: VoiceSource
    replacement_hint: str


def _platform_needles() -> tuple[_Needle, ...]:
    needles: list[_Needle] = []
    for rule in _PLATFORM_VOICE_RULES:
        for variant in rule.variants:
            folded = _fold(variant)
            if not folded:
                continue
            needles.append(
                _Needle(
                    folded,
                    variant,
                    rule.rule_id,
                    rule.canonical,
                    rule.severity,
                    "platform",
                    rule.replacement_hint,
                )
            )
    return tuple(needles)


_PLATFORM_NEEDLES = _platform_needles()
# 人流 / 人流量 are physical-crowd words; the embedded 流量 is not a marketing warning.
_TRAFFIC_SHIELDS = tuple(sorted({_fold("人流"), _fold("人流量")}, key=len, reverse=True))


def _company_needles(company_forbidden: Iterable[Any] | str) -> tuple[_Needle, ...]:
    entries = (company_forbidden,) if isinstance(company_forbidden, str) else company_forbidden
    needles: list[_Needle] = []
    seen: set[str] = set()
    for raw in entries:
        if not isinstance(raw, str):
            continue
        phrase = raw.strip()
        folded = _fold(phrase)
        if not folded or folded in seen:
            continue
        seen.add(folded)
        needles.append(
            _Needle(
                folded,
                phrase,
                "company.forbidden",
                phrase,
                "hard",
                "company",
                "呢個係品牌禁用字，換個講法",
            )
        )
    return tuple(needles)


def _hashtag_surfaces(raw: Any) -> list[tuple[VoiceField, str]]:
    if not isinstance(raw, list):
        return []
    return [("hashtags", item) for item in raw if isinstance(item, str) and item.strip()]


def _surfaces(draft: Mapping[str, Any]) -> list[tuple[VoiceField, str]]:
    surfaces: list[tuple[VoiceField, str]] = []
    caption = draft.get("caption")
    if isinstance(caption, str) and caption.strip():
        surfaces.append(("caption", caption))
    surfaces.extend(_hashtag_surfaces(draft.get("hashtags")))
    cta = draft.get("cta")
    if isinstance(cta, str) and cta.strip():
        surfaces.append(("cta", cta))
    return surfaces


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < stop and end > begin for begin, stop in spans)


def _shielded(folded: str, start: int, end: int) -> bool:
    for shield in _TRAFFIC_SHIELDS:
        offset = 0
        while True:
            at = folded.find(shield, offset)
            if at < 0:
                break
            if at <= start and end <= at + len(shield):
                return True
            offset = at + 1
    return False


def _locate(folded: str, needles: Sequence[_Needle]) -> list[tuple[int, int, _Needle, str]]:
    found: list[tuple[int, int, _Needle, str]] = []
    for needle in needles:
        start = 0
        while True:
            idx = folded.find(needle.folded, start)
            if idx < 0:
                break
            found.append((idx, idx + len(needle.folded), needle, needle.display))
            start = idx + 1
    found.sort(
        key=lambda item: (
            item[0],
            -(item[1] - item[0]),
            item[2].severity != "hard",
            item[2].source != "company",
        )
    )
    return found


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _company_boundary_ok(folded: str, start: int, end: int, needle: _Needle) -> bool:
    if needle.source != "company":
        return True
    if _ascii_alnum(needle.folded[0]) and start > 0 and _ascii_alnum(folded[start - 1]):
        return False
    return not (
        _ascii_alnum(needle.folded[-1])
        and end < len(folded)
        and _ascii_alnum(folded[end])
    )


def _voice_hit(field: VoiceField, match: tuple[int, int, _Needle, str]) -> VoiceLintHit:
    _start, _end, needle, matched = match
    return VoiceLintHit(
        needle.rule_id,
        field,
        needle.phrase,
        matched,
        needle.source,
        needle.replacement_hint,
    )


def _hard_hits(
    field: VoiceField,
    matches: Sequence[tuple[int, int, _Needle, str]],
) -> tuple[list[VoiceLintHit], list[tuple[int, int]]]:
    hits: list[VoiceLintHit] = []
    spans: list[tuple[int, int]] = []
    seen: set[tuple[str, str]] = set()
    for match in matches:
        start, end, needle, _matched = match
        key = (needle.rule_id, needle.phrase)
        if needle.severity != "hard":
            continue
        spans.append((start, end))
        if key in seen:
            continue
        seen.add(key)
        hits.append(_voice_hit(field, match))
    return hits, spans


def _warning_hits(
    field: VoiceField,
    folded: str,
    matches: Sequence[tuple[int, int, _Needle, str]],
    hard_spans: list[tuple[int, int]],
) -> list[VoiceLintHit]:
    hits: list[VoiceLintHit] = []
    seen: set[tuple[str, str]] = set()
    for match in matches:
        start, end, needle, _matched = match
        key = (needle.rule_id, needle.phrase)
        shielded = needle.rule_id == "platform.traffic" and _shielded(folded, start, end)
        if (
            needle.severity != "warning"
            or shielded
            or _overlaps(start, end, hard_spans)
            or key in seen
        ):
            continue
        seen.add(key)
        hits.append(_voice_hit(field, match))
    return hits


def _accept_hit(
    field: VoiceField,
    folded: str,
    found: Sequence[tuple[int, int, _Needle, str]],
) -> tuple[list[VoiceLintHit], list[VoiceLintHit]]:
    matches = [
        match
        for match in found
        if _company_boundary_ok(folded, match[0], match[1], match[2])
    ]
    hard, hard_spans = _hard_hits(field, matches)
    return hard, _warning_hits(field, folded, matches, hard_spans)


def scan_draft_voice(
    draft: Mapping[str, Any] | None,
    *,
    company_forbidden: Iterable[Any] | str = (),
) -> VoiceLintResult:
    """Scan canonical caption / hashtags / cta. Missing fields are ignored."""
    if not isinstance(draft, Mapping):
        return VoiceLintResult()
    needles = (*_company_needles(company_forbidden), *_PLATFORM_NEEDLES)
    hard: list[VoiceLintHit] = []
    warnings: list[VoiceLintHit] = []
    for field, text in _surfaces(draft):
        folded = _fold(text)
        field_hard, field_warnings = _accept_hit(field, folded, _locate(folded, needles))
        hard.extend(field_hard)
        warnings.extend(field_warnings)
    return VoiceLintResult(tuple(hard), tuple(warnings))


def _quote(phrase: str, bucket: list[str]) -> None:
    label = f"「{phrase}」"
    if label not in bucket:
        bucket.append(label)


def _field_clause(field: VoiceField, labels: list[str], *, company: bool) -> str:
    kind = "品牌禁用字詞" if company else "禁用字詞"
    return f"{field} 用咗{kind}{'、'.join(labels)}"


def voice_lint_feedback(hard_hits: Sequence[VoiceLintHit]) -> str:
    """Edit note for a hard fail. Must not say lint or reviewer."""
    if not hard_hits:
        message = "voice check feedback needs at least one hit"
        raise ValueError(message)
    platform = {field: [] for field in _VOICE_FIELDS}
    company = {field: [] for field in _VOICE_FIELDS}
    for hit in hard_hits:
        _quote(hit.phrase, company[hit.field] if hit.source == "company" else platform[hit.field])
    parts = [
        _field_clause(field, platform[field], company=False)
        for field in _VOICE_FIELDS
        if platform[field]
    ]
    parts.extend(
        _field_clause(field, company[field], company=True)
        for field in _VOICE_FIELDS
        if company[field]
    )
    detail = "；".join(parts)
    return f"Voice check failed: {detail}。改用港式社交媒體講法，例如 like、follow、曝光、人氣。"


def voice_warning_payload(warnings: Sequence[VoiceLintHit]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for hit in warnings:
        key = (hit.rule_id, hit.field, hit.phrase)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "rule": hit.rule_id,
                "term": hit.matched_variant,
                "field": hit.field,
                "hint": hit.replacement_hint,
            }
        )
    return rows


def pick_active_persona(
    catalog: list[dict[str, str]],
    persona_slug: str | None,
) -> dict[str, str] | None:
    if not catalog:
        return None
    if persona_slug:
        for row in catalog:
            if row.get("slug") == persona_slug:
                return row
    return catalog[0]
