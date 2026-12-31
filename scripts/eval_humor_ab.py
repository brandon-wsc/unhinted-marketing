"""On-demand A/B eval comparing single-pass EXECUTOR_POST vs 3-stage humor harness.

Not a PR gate. Run from repo root with live LLM credentials in .env:

    python -m scripts.eval_humor_ab
    python -m scripts.eval_humor_ab --skip-judge
    python -m scripts.eval_humor_ab --out reports/eval/humor_ab.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import patch

from pydantic import BaseModel, Field

from internal.config import settings
from internal.llm.recorder import track
from internal.llm.router import LlmProviderError, ModelTier, has_llm_credentials
from internal.session import execute_harness as EH
from internal.session import harness as H
from internal.session.anti_cringe import scan_anti_cringe
from internal.session.voice import scan_draft_voice
from schemas.tools import QueryMarketTrendsResponse
from tests.eval.voice_judge import judge_draft

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from langchain_core.language_models import BaseChatModel

    from internal.session.io import DraftOut

logger = logging.getLogger(__name__)

_pairwise_model_override: BaseChatModel | None = None

PAIRWISE_JUDGE_SYSTEM = """You are a Hong Kong IG/Threads chief editor judging two candidate captions (Draft A vs Draft B) written for the same brief.

Pick the caption that reads more like a sharp, real Hong Kong social editor with zero AI cringe:
- Concrete micro-scene, deadpan restraint, or biting human observation beats generic puns, hype slogans, or joke explanations.
- Respects brief intent: soft-sells naturally when selling; stops cleanly on the punchline for pure seek-attention; stays clean and non-joking on serious/maintenance notices.
- Zero mainland marketingese, zero brochure tone, zero self-laughing emojis.

Return JSON only matching PairwiseJudgeOut: winner is "A", "B", or "tie", with a brief reason.
"""

AB_CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "holdout_soft_sell_earbuds_r1",
        "brief_label": "降噪耳機通勤 soft sell (roast 1)",
        "payload": {
            "company": {"name": "QuietPod HK"},
            "voice_pack": {"roast_level": 1},
            "user_request": "幫我寫個輕鬆 IG post 推主動降噪耳機，對象係每朝搭車要聽隔籬開最大聲睇片或者大聲講電話嘅香港通勤族。",
            "primary_product": {
                "name": "QuietPod Air 降噪耳機",
                "search_document": "QuietPod Air 降噪耳機 | 主動降噪，一戴隔絕車廂雜音",
            },
            "image_format": "single",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
    {
        "id": "holdout_soft_sell_laundry_r2",
        "brief_label": "回南天乾衣機 soft sell (roast 2)",
        "payload": {
            "company": {"name": "DryNest HK"},
            "voice_pack": {"roast_level": 2},
            "user_request": "香港回南天潮濕到件衫晾三日都仲係噏味，想帶點港式自嘲抽水語氣推廣迷你乾衣機。",
            "primary_product": {
                "name": "DryNest 迷你乾衣機",
                "search_document": "DryNest 迷你乾衣機 | 室內快速烘乾，細單位啱放",
            },
            "image_format": "single",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
    {
        "id": "holdout_seek_attention_gym_r2",
        "brief_label": "純抽水健身室年卡 (roast 2)",
        "payload": {
            "company": {"name": "Unhinted"},
            "voice_pack": {"roast_level": 2},
            "user_request": "純粹出個 Threads 互動抽水 post，講香港人買完健身室年卡之後嘅心理變化，唔使推任何產品。",
            "image_format": "single",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
    {
        "id": "holdout_seek_attention_cha_chaan_teng_r3",
        "brief_label": "純抽水茶餐廳凍飲加三蚊雙標 (roast 3)",
        "payload": {
            "company": {"name": "Unhinted"},
            "voice_pack": {"roast_level": 3},
            "user_request": "寫條夠串但貼地嘅純互動 post，講香港人食茶餐廳對「凍飲加三蚊」同去日本旅行狂買手信嘅消費雙重標準，唔使賣嘢。",
            "image_format": "single",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
    {
        "id": "holdout_comic_4panel_suitcase_r2",
        "brief_label": "四格漫畫可拉闊行李喼 soft sell (roast 2)",
        "payload": {
            "company": {"name": "RollMate HK"},
            "voice_pack": {"roast_level": 2},
            "user_request": "去日本最後一日酒店房壓極都拉唔埋個喼條拉鍊，配合 4 格漫畫推廣可拉闊輕量行李喼，caption 唔好重複分格劇情。",
            "primary_product": {
                "name": "RollMate 可拉闊行李喼",
                "search_document": "RollMate 可拉闊行李喼 | 一拉掰大，靜音萬向輪",
            },
            "image_format": "comic_4panel",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
    {
        "id": "holdout_serious_fee_notice_r2",
        "brief_label": "海外簽賬手續費調整通知應 SKIP 幽默 (roast 2)",
        "payload": {
            "company": {"name": "ClearPay HK"},
            "voice_pack": {"roast_level": 2},
            "user_request": "下月一號起海外簽賬手續費由 1.95% 調整至 2.1%，出個清楚穩陣、零玩笑嘅正式客戶通知 post。",
            "image_format": "single",
            "signals_trusted": False,
            "allowed_signal_ids": [],
        },
    },
)


class PairwiseJudgeOut(BaseModel):
    winner: Literal["A", "B", "tie"]
    reason: str = Field(default="", max_length=300)


def set_pairwise_judge_model_override(model: BaseChatModel | None) -> None:
    """Test hook for blind pairwise judge."""
    global _pairwise_model_override
    _pairwise_model_override = model


def _resolve_pairwise_winner(
    winner: Literal["A", "B", "tie"],
    *,
    flip: bool,
) -> Literal["single", "harness", "tie"]:
    if winner == "tie":
        return "tie"
    if flip:
        return "harness" if winner == "A" else "single"
    return "single" if winner == "A" else "harness"


async def judge_pairwise(
    *,
    brief: str,
    single_caption: str,
    harness_caption: str,
    flip: bool = False,
) -> tuple[Literal["single", "harness", "tie"], str]:
    """Blind pairwise judge with deterministic position counterbalancing."""
    if _pairwise_model_override is not None:
        chat, label = _pairwise_model_override, H.model_label(_pairwise_model_override)
    else:
        chat, label = H.live_lc_model(ModelTier.CHEAP)

    draft_a = harness_caption if flip else single_caption
    draft_b = single_caption if flip else harness_caption
    user = json.dumps(
        {"brief": brief, "draft_a": draft_a, "draft_b": draft_b},
        ensure_ascii=False,
    )
    try:
        with track(
            kind="chat_json",
            tier=ModelTier.CHEAP,
            model=label,
            system=PAIRWISE_JUDGE_SYSTEM,
            user=user,
        ) as rec:
            parsed = await H.run_lc_tool_loop(
                chat=chat,
                system=PAIRWISE_JUDGE_SYSTEM,
                user_prompt=user,
                tools=[],
                out_type=PairwiseJudgeOut,
                rec=rec,
            )
            if parsed is None:
                return "tie", "pairwise parse miss"
            rec.response_text = parsed.model_dump_json()
    except LlmProviderError:
        raise
    except Exception:
        logger.exception("pairwise judge failed")
        return "tie", "pairwise error"

    return _resolve_pairwise_winner(parsed.winner, flip=flip), parsed.reason


async def _score_arm(
    draft: DraftOut | None,
    *,
    brief: str,
    skip_judge: bool,
    device: str | None = None,
) -> dict[str, Any]:
    if draft is None:
        return {
            "caption": "",
            "hashtags": [],
            "cta": "",
            "voice_ok": False,
            "cringe_ok": False,
            "cringe_hits": ["missing_draft"],
            "judge": None,
        }
    draft_dict = {
        "caption": draft.caption,
        "hashtags": list(draft.hashtags),
        "cta": draft.cta,
    }
    voice_res = scan_draft_voice(draft_dict)
    cringe_res = scan_anti_cringe(draft_dict, device=device)
    judge_payload = None
    if not skip_judge:
        judged = await judge_draft(
            caption=draft.caption,
            hashtags=list(draft.hashtags),
            cta=draft.cta,
            brief=brief,
        )
        judge_payload = judged.scores_payload() if judged is not None else None
    return {
        "caption": draft.caption,
        "hashtags": list(draft.hashtags),
        "cta": draft.cta,
        "voice_ok": not voice_res.hard_hits,
        "cringe_ok": cringe_res.passed,
        "cringe_hits": [h.kind for h in cringe_res.hits],
        "judge": judge_payload,
    }


async def run_ab_case(
    case: dict[str, Any],
    *,
    index: int,
    skip_judge: bool = False,
) -> dict[str, Any]:
    prompt = json.dumps(case["payload"], ensure_ascii=False)
    brief = str(case["payload"].get("user_request") or case["brief_label"])

    single_draft = await EH._run_single_pass_executor(prompt)
    with EH.capture_humor_traces() as traces:
        harness_draft = await EH.run_humor_draft_pipeline(prompt)

    trace_obj = traces[-1] if traces else None
    is_notice = EH._is_explicit_no_joke_request(case["payload"])
    single_device = "straight" if is_notice else None
    harness_device = (
        trace_obj.selected_device
        if trace_obj and trace_obj.selected_device
        else single_device
    )

    single_arm = await _score_arm(
        single_draft, brief=brief, skip_judge=skip_judge, device=single_device
    )
    harness_arm = await _score_arm(
        harness_draft, brief=brief, skip_judge=skip_judge, device=harness_device
    )

    pairwise_winner: str | None = None
    pairwise_reason = ""
    if not skip_judge and single_arm["caption"] and harness_arm["caption"]:
        pairwise_winner, pairwise_reason = await judge_pairwise(
            brief=brief,
            single_caption=single_arm["caption"],
            harness_caption=harness_arm["caption"],
            flip=(index % 2 == 1),
        )

    return {
        "id": case["id"],
        "brief_label": case["brief_label"],
        "single": single_arm,
        "harness": harness_arm,
        "trace": traces[-1].to_dict() if traces else None,
        "pairwise_winner": pairwise_winner,
        "pairwise_reason": pairwise_reason,
    }


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 3)


def _collect_telemetry(
    rows: Sequence[dict[str, Any]],
) -> tuple[dict[str, int], dict[str, int], int]:
    outcomes: Counter[str] = Counter()
    culled_kinds: Counter[str] = Counter()
    skipped_total = 0
    for row in rows:
        trace = row.get("trace")
        if not isinstance(trace, dict):
            continue
        outcomes[str(trace.get("outcome") or "unknown")] += 1
        skipped_total += len(trace.get("skipped_devices") or [])
        for rec in trace.get("culled") or []:
            culled_kinds.update(str(kind) for kind in (rec.get("cringe_hits") or []))
            culled_kinds.update(f"voice:{rule}" for rule in (rec.get("voice_hits") or []))
    return dict(outcomes), dict(culled_kinds), skipped_total


def summarize_ab_results(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    single_judges = [
        j for r in rows if isinstance((j := (r.get("single") or {}).get("judge")), dict)
    ]
    harness_judges = [
        j for r in rows if isinstance((j := (r.get("harness") or {}).get("judge")), dict)
    ]
    pairwise = Counter(str(w) for r in rows if (w := r.get("pairwise_winner")))
    outcomes, culled_kinds, skipped_total = _collect_telemetry(rows)
    total = len(rows) or 1
    return {
        "cases": len(rows),
        "single_mean_wit": _mean([float(j["wit"]) for j in single_judges]),
        "harness_mean_wit": _mean([float(j["wit"]) for j in harness_judges]),
        "single_mean_overall": _mean([float(j["overall"]) for j in single_judges]),
        "harness_mean_overall": _mean([float(j["overall"]) for j in harness_judges]),
        "single_cringe_pass_rate": round(
            sum(1 for r in rows if (r.get("single") or {}).get("cringe_ok")) / total, 3
        ),
        "harness_cringe_pass_rate": round(
            sum(1 for r in rows if (r.get("harness") or {}).get("cringe_ok")) / total, 3
        ),
        "pairwise": {
            "harness": pairwise["harness"],
            "single": pairwise["single"],
            "tie": pairwise["tie"],
        },
        "telemetry": {
            "outcomes": outcomes,
            "culled_kinds": culled_kinds,
            "skipped_devices_total": skipped_total,
        },
    }


def _silence_recording() -> None:
    os.environ["LLM_RECORD_ENABLED"] = "false"
    os.environ["NODE_TRACE_ENABLED"] = "false"
    settings.llm_record_enabled = False
    settings.node_trace_enabled = False


def _print_summary(rows: Sequence[dict[str, Any]], summary: dict[str, Any]) -> None:
    print("\n=== Humor A/B Eval: Single-Pass vs 3-Stage Parallel Harness ===")
    for row in rows:
        sw = ((row["single"].get("judge") or {}).get("wit"))
        hw = ((row["harness"].get("judge") or {}).get("wit"))
        outcome = (row.get("trace") or {}).get("outcome", "-")
        winner = row.get("pairwise_winner") or "-"
        print(
            f"- {row['id']}: wit single={sw} harness={hw} | "
            f"cringe single={row['single']['cringe_ok']} harness={row['harness']['cringe_ok']} | "
            f"outcome={outcome} | pairwise={winner}"
        )
    print("\nSummary:", json.dumps(summary, ensure_ascii=False, indent=2))


@contextmanager
def _stub_market_trends() -> Generator[None]:
    async def fake_lookup(region: str = "HK", limit: int = 20) -> QueryMarketTrendsResponse:
        del limit
        return QueryMarketTrendsResponse(
            region=region,
            signals=[],
            ranked_signal_ids=[],
            notes="eval stub (no DB required)",
        )

    with patch("internal.session.harness.lookup_market_trends", fake_lookup):
        yield


def _write_report(out_file: str, summary: dict[str, Any], rows: Sequence[dict[str, Any]]) -> None:
    out_path = Path(out_file)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "summary": summary,
        "rows": rows,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote report to {out_path}")


async def _run_cli(args: argparse.Namespace) -> int:
    _silence_recording()
    if not has_llm_credentials():
        print("Missing LLM credentials in environment/.env.", file=sys.stderr)
        return 2

    wanted = {c.strip() for c in (args.cases or "").split(",") if c.strip()}
    selected_cases = [c for c in AB_CASES if not wanted or c["id"] in wanted]
    if not selected_cases:
        print("No matching cases selected.", file=sys.stderr)
        return 2

    rows: list[dict[str, Any]] = []
    with _stub_market_trends():
        for idx, case in enumerate(selected_cases):
            print(
                f"[{idx + 1}/{len(selected_cases)}] running {case['id']} ...",
                flush=True,
            )
            rows.append(await run_ab_case(case, index=idx, skip_judge=args.skip_judge))

    summary = summarize_ab_results(rows)
    _print_summary(rows, summary)

    if args.out:
        await asyncio.to_thread(_write_report, args.out, summary, rows)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A/B eval for Unhinted humor harness.")
    parser.add_argument("--cases", default="", help="Comma-separated case ids to run.")
    parser.add_argument("--skip-judge", action="store_true", help="Skip LLM voice/pairwise judges.")
    parser.add_argument("--out", default="", help="Optional JSON output report path.")
    args = parser.parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
