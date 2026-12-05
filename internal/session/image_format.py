"""Visual format for executor_image_plan / gen — single image or 4-panel comic strip."""

from __future__ import annotations

import re
from typing import Any, Literal

ImageFormat = Literal["single", "comic_4panel"]
DEFAULT_IMAGE_FORMAT: ImageFormat = "single"
IMAGE_FORMAT_OPTIONS: tuple[ImageFormat, ...] = ("single", "comic_4panel")
_VALID: frozenset[str] = frozenset(IMAGE_FORMAT_OPTIONS)

# Brief can_do / cannot_do lines that pick a vehicle (not tone).
_FORMAT_CONSTRAINT = re.compile(
    r"(格式|漫畫分格|4\s*格漫畫|四格漫畫|comic_4panel|單圖|"
    r"carousel|4-panel|four-panel|唔需要漫畫)",
    re.I,
)
_LOCK_CAN_DO: dict[ImageFormat, str] = {
    "comic_4panel": (
        "格式鎖定 4 格漫畫：每個 angle 用起、承、轉、合四格節奏寫；"
        "第 1 格一秒出畫面，第 4 格先圓回品牌。語氣／抽水可改，格式唔改。"
    ),
    "single": "格式鎖定單圖：一張主視覺 + caption；語氣／抽水可改，格式唔改做漫畫。",
}
_LOCK_CANNOT_DO: dict[ImageFormat, str] = {
    "comic_4panel": (
        "唔可以因為想溫柔／少抽水／改語氣而將已鎖定嘅 4 格漫畫"
        "改做單圖、生活照、長圖拼貼或 6–8 格"
    ),
    "single": "唔可以將已鎖定嘅單圖改做 4 格漫畫",
}

DEFAULT_COMIC_PANELS: tuple[dict[str, Any], ...] = (
    {"index": 1, "beat": "hook scene — instant everyday recognition; no product"},
    {"index": 2, "beat": "escalate human friction / absurdity"},
    {"index": 3, "beat": "peak pain — still no hard sell"},
    {"index": 4, "beat": "product as soft remedy; attitude, not feature list"},
)
COMIC_COMPOSITION = "2x2 comic grid, equal panels, reading L→R then top→bottom"
COMIC_STYLE = "clean line comic, contemporary HK urban"
SINGLE_COMPOSITION = "subject centered, negative space for optional caption overlay"
SINGLE_STYLE = (
    "clean line contemporary Hong Kong comic illustration, natural daylight, "
    "flat natural colors, not photoreal"
)
# Pre-comic single default — stored plans still carry it.
_LEGACY_SINGLE_STYLE = "bright, contemporary, editorial"
SCENE_LOGIC = (
    "Scene logic: any product shown is clearly held by a character's hand at a "
    "natural chest/waist height (condensation OK on iced drinks) — never floating "
    "with no holder and never set alone on the ground."
)
SCENE_AVOID: tuple[str, ...] = (
    "floating props or product with no holder",
    "product alone on the ground or pavement with no owner",
    "haze, fog, smoke, heat shimmer or rippling air",
    "teal-orange or amber-cyan color grade",
    "glowing cyan or blue tint on drinks",
    "steam on iced drinks",
    "sweat stains or wet pavement as the focal point",
    "logos",
    "watermarks",
    "real celebrity faces",
    "dense readable text",
)
PHOTOREAL_AVOID: tuple[str, ...] = (
    "photoreal street photo",
    "cinematic film grain look",
)
# Photoreal stays opt-in: a planner style that asks for it keeps it.
_PHOTO_OPT_IN = re.compile(
    r"(photo|documentary|cinematic|film still|寫實|街拍|實拍|相片|照片)",
    re.I,
)
_NEGATED = re.compile(r"\b(?:not|no|non|avoid)[\s-]+[\w-]+|(?:唔要|唔好|不要|避免)\S{1,4}", re.I)
_COMIC_VEHICLE = re.compile(
    r"(4-panel|four-panel|4\s*panel|comic strip|2x2 comic|comic grid|"
    r"4\s*格|四格|漫畫分格)",
    re.I,
)
# Layout vocabulary for composition/style fields only — broader than
# _COMIC_VEHICLE ("solar panels" in a prompt must not trip the rewrite).
_COMIC_LAYOUT = re.compile(
    r"(\bpanels?\b|\bgrids?\b|\bgutters?\b|2x2|panel order|格仔|分格)",
    re.I,
)
_INSPIRED_BY = re.compile(
    r"inspired by:\s*(.+?)(?:,\s*(?:clear gutters|no logos)|$)",
    re.I,
)


def normalize_image_format(raw: Any) -> ImageFormat:
    if isinstance(raw, str) and raw.strip() in _VALID:
        return raw.strip()  # type: ignore[return-value]
    return DEFAULT_IMAGE_FORMAT


def lock_brief_to_format(brief: dict[str, Any], fmt: Any) -> dict[str, Any]:
    """Replace vehicle lines so a sticky pick cannot be rewritten as 單圖/漫畫."""
    locked = normalize_image_format(fmt)
    out = dict(brief)

    def _keep(lines: Any) -> list[str]:
        if not isinstance(lines, list):
            return []
        kept: list[str] = []
        for line in lines:
            if not isinstance(line, str):
                continue
            if _FORMAT_CONSTRAINT.search(line):
                continue
            kept.append(line)
        return kept

    out["can_do"] = [_LOCK_CAN_DO[locked], *_keep(out.get("can_do"))]
    out["cannot_do"] = [_LOCK_CANNOT_DO[locked], *_keep(out.get("cannot_do"))]
    return out


def _has_panel_beats(panels: Any) -> bool:
    if not isinstance(panels, list):
        return False
    return any(
        isinstance(p, dict) and str(p.get("beat") or "").strip() for p in panels
    )


def _single_prompt_from_comic(prompt: str) -> str:
    inspired = ""
    match = _INSPIRED_BY.search(prompt)
    if match:
        inspired = match.group(1).strip().rstrip(",")
    if inspired:
        return (
            "Clean-line Hong Kong comic illustration, single panel, "
            f"inspired by: {inspired}, no logos, no unreadable text"
        )
    return (
        "Clean-line Hong Kong comic illustration, single panel, "
        "no logos, no unreadable text"
    )


def default_avoid(style: Any = "") -> list[str]:
    """Scene-logic bans always; photoreal bans unless the style opts in."""
    text = _NEGATED.sub("", style) if isinstance(style, str) else ""
    photo = bool(_PHOTO_OPT_IN.search(text))
    return [*SCENE_AVOID, *(() if photo else PHOTOREAL_AVOID)]


def merge_default_avoid(plan: dict[str, Any]) -> dict[str, Any]:
    """Append default bans the planner left out (case-insensitive dedupe)."""
    out = dict(plan)
    raw = out.get("avoid")
    avoid = [str(a).strip() for a in raw if str(a).strip()] if isinstance(raw, list) else []
    seen = {a.lower() for a in avoid}
    for item in default_avoid(out.get("style")):
        if item.lower() not in seen:
            avoid.append(item)
            seen.add(item.lower())
    out["avoid"] = avoid
    return out


def _adapt_comic_plan(out: dict[str, Any]) -> dict[str, Any]:
    if not _has_panel_beats(out.get("panels")):
        out["panels"] = [dict(p) for p in DEFAULT_COMIC_PANELS]
    composition = str(out.get("composition") or "").strip()
    if not composition or "subject centered" in composition.lower():
        out["composition"] = COMIC_COMPOSITION
    style = str(out.get("style") or "").strip()
    if not style or style in (SINGLE_STYLE, _LEGACY_SINGLE_STYLE):
        out["style"] = COMIC_STYLE
    return out


def _adapt_single_plan(out: dict[str, Any], *, switched: bool) -> dict[str, Any]:
    out["panels"] = []
    composition = str(out.get("composition") or "").strip()
    if (
        not composition
        or _COMIC_VEHICLE.search(composition)
        or _COMIC_LAYOUT.search(composition)
    ):
        out["composition"] = SINGLE_COMPOSITION
    style = str(out.get("style") or "").strip()
    # Comic line art is the single default too — only drop grid/strip vocabulary.
    if (
        style == COMIC_STYLE
        or (style and (_COMIC_VEHICLE.search(style) or _COMIC_LAYOUT.search(style)))
        or (switched and not style)
    ):
        out["style"] = SINGLE_STYLE
    prompt = str(out.get("prompt") or "").strip()
    if prompt and _COMIC_VEHICLE.search(prompt):
        out["prompt"] = _single_prompt_from_comic(prompt)
    return out


def adapt_plan_to_format(
    plan: dict[str, Any],
    fmt: Any,
    *,
    previous_format: Any = None,
) -> dict[str, Any]:
    """Rewrite vehicle fields so regen follows the chosen format (UAT S2).

    Stamping ``format`` alone leaves comic panels / 4-panel prompt on a
    ``single`` row — ``compose_generation_prompt`` then still paints a strip.
    """
    target = normalize_image_format(fmt)
    prev = (
        normalize_image_format(previous_format)
        if previous_format is not None
        else normalize_image_format(plan.get("format"))
    )
    out = dict(plan)
    out["format"] = target
    switched = prev != target
    if target == "comic_4panel":
        return _adapt_comic_plan(out)
    return _adapt_single_plan(out, switched=switched)


def image_format_from_text(text: str) -> ImageFormat | None:
    """Detect explicit user request for comic strip; None = leave default."""
    lower = text.lower()
    if any(k in text for k in ("4格", "四格", "四格漫畫", "4格漫畫")):
        return "comic_4panel"
    if any(k in lower for k in ("comic strip", "4-panel", "four panel", "four-panel")):
        return "comic_4panel"
    if any(k in text for k in ("單圖", "普通圖", "一張圖")) or "single image" in lower:
        return "single"
    return None


def _panel_beats(plan: dict[str, Any]) -> str:
    panels = plan.get("panels") or []
    if not isinstance(panels, list):
        return ""
    parts: list[str] = []
    for panel in panels:
        if isinstance(panel, dict):
            parts.append(str(panel.get("beat") or "").strip())
    return "|".join(parts)


def plan_direction_changed(previous: dict[str, Any] | None, new: dict[str, Any] | None) -> bool:
    """True when prompt, format, layout, or panel beats differ (ADR 0036)."""
    prev = previous or {}
    nxt = new or {}
    if normalize_image_format(prev.get("format")) != normalize_image_format(nxt.get("format")):
        return True
    for key in ("prompt", "composition", "style"):
        if str(prev.get(key) or "").strip() != str(nxt.get(key) or "").strip():
            return True
    return _panel_beats(prev) != _panel_beats(nxt)


def _panel_beat_lines(panels: list[Any]) -> list[str]:
    beats: list[str] = []
    for p in panels[:4]:
        if isinstance(p, dict):
            idx = p.get("index", len(beats) + 1)
            beat = str(p.get("beat") or "").strip()
            if beat:
                beats.append(f"Panel {idx}: {beat}")
    return beats


def _comic_prompt_parts(plan: dict[str, Any]) -> list[str]:
    parts = [
        "Create ONE image that is a 4-panel comic strip (2x2 or horizontal), "
        "clear gutters, left-to-right then top-to-bottom reading order, "
        "Hong Kong everyday mood. Story arc: panels 1-3 build situational empathy "
        "and unnamed pain with NO product; panel 4 only soft-introduces the product "
        "as a remedy (native integration, no feature list, minimal/no readable text)."
    ]
    panels = plan.get("panels") or []
    if isinstance(panels, list) and panels:
        beats = _panel_beat_lines(panels)
        if beats:
            parts.append("Panel beats: " + " | ".join(beats))
    return parts


def _append_prompt_fields(
    parts: list[str],
    base: str,
    composition: str,
    style: str,
    avoid_s: str,
) -> None:
    if base:
        parts.extend((base, SCENE_LOGIC))
    if composition:
        parts.append(f"Composition: {composition}")
    if style:
        parts.append(f"Style: {style}")
    if avoid_s:
        parts.append(f"Avoid: {avoid_s}")


def compose_generation_prompt(plan: dict[str, Any]) -> str:
    """Build the string passed to the image model (one image either way)."""
    fmt = normalize_image_format(plan.get("format"))
    base = str(plan.get("prompt") or "").strip()
    composition = str(plan.get("composition") or "").strip()
    style = str(plan.get("style") or "").strip()
    avoid = plan.get("avoid") or []
    avoid_s = ", ".join(str(a) for a in avoid if a) if isinstance(avoid, list) else ""
    parts: list[str] = _comic_prompt_parts(plan) if fmt == "comic_4panel" else []
    _append_prompt_fields(parts, base, composition, style, avoid_s)
    return " ".join(parts).strip()


_IMAGE_WORDS = ("圖", "图片", "圖片", "image", "photo", "visual", "封面", "畫面", "背景")
_DIRECTION_CUES = ("唔要", "不要", "改成", "換成", "改做", "instead of", "change to")
# Caption-only edits must not force a new image (ADR 0036).
_COPY_ONLY = (
    "caption",
    "文案",
    "hashtag",
    "cta",
    "短",
    "長",
    "語氣",
    "抽水",
    "tone",
    "搞笑",
    "認真",
)


def wants_image_change(text: str) -> bool:
    """True when the user is changing the picture, not only the words.

    「唔要黃色雨傘，改成藍色天空」 is a direction change even without 圖.
    「改成短啲」 stays caption-only.
    """
    lower = text.lower()
    if any(k.lower() in lower for k in _IMAGE_WORDS):
        return True
    if image_format_from_text(text):
        return True
    if any(k in text or k in lower for k in _DIRECTION_CUES):
        return not any(k in lower for k in _COPY_ONLY)
    return False


def image_still_pending(state: dict[str, Any]) -> bool:
    """An image was already demanded for this version and never generated.

    ``EditOut.need_image`` only means "this edit changes the picture" — a
    reviewer-retry caption edit must not silently drop the image pipeline
    ``executor_post`` already owed the draft. The ``hold_image_park`` revise
    (ADR 0036) decides from the edit alone: a caption-only answer keeps the
    locked plan via ``hold_locked_plan``.
    """
    return bool(state.get("need_image")) and not state.get("hold_image_park")
