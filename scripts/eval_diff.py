"""Diff a committed eval baseline against the latest eval report.

Not a PR gate — a local before/after tool for prompt/node work.

Usage (repo root, after `python -m scripts.eval_agent`):

    python -m scripts.eval_diff                      # baseline vs latest
    python -m scripts.eval_diff --latest other.json
    python -m scripts.eval_diff --accept             # latest -> baseline.json

Regression thresholds (defaults; each flag overrides):

    * any case that passed in baseline and fails now    -> fail
    * mean_voice drop  > --max-voice-drop   (0.05)      -> fail
    * p95_ms           > --max-p95-ratio x baseline (1.5)
                       AND > --max-p95-abs-ms over (+500) -> fail
    * total_tokens     > --max-token-ratio x baseline (1.5) -> fail

Exit codes: 0 ok / 1 regression / 2 missing or invalid files.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = REPO_ROOT / "reports" / "eval" / "baseline.json"
DEFAULT_LATEST = REPO_ROOT / "reports" / "eval" / "latest.json"


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"eval_diff: {path} not found", file=sys.stderr)
        return None
    except json.JSONDecodeError as exc:
        print(f"eval_diff: {path} is not valid JSON: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict) or "cases" not in data:
        print(f"eval_diff: {path} does not look like an eval report", file=sys.stderr)
        return None
    return data


def _cases_by_id(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(c.get("id")): c for c in report.get("cases") or [] if c.get("id")}


def _num(report: dict[str, Any], key: str) -> float | None:
    value = report.get(key)
    return float(value) if isinstance(value, (int, float)) else None


def compute_deltas(
    baseline: dict[str, Any], latest: dict[str, Any]
) -> dict[str, Any]:
    """Metric deltas + per-case flips between two eval report dicts."""
    base_cases = _cases_by_id(baseline)
    new_cases = _cases_by_id(latest)
    regressions = sorted(
        cid
        for cid, base in base_cases.items()
        if base.get("passed") and not (new_cases.get(cid) or {}).get("passed", True)
    )
    fixed = sorted(
        cid
        for cid, base in base_cases.items()
        if not base.get("passed") and (new_cases.get(cid) or {}).get("passed", False)
    )
    added = sorted(cid for cid in new_cases if cid not in base_cases)
    dropped = sorted(cid for cid in base_cases if cid not in new_cases)
    metrics: dict[str, dict[str, Any]] = {}
    for key in (
        "pass_rate",
        "mean_voice",
        "p50_ms",
        "p95_ms",
        "total_tokens",
        "total_usd",
    ):
        before = _num(baseline, key)
        after = _num(latest, key)
        metrics[key] = {
            "baseline": before,
            "latest": after,
            "delta": (after - before) if (before is not None and after is not None) else None,
        }
    metrics["passed"] = {
        "baseline": baseline.get("passed"),
        "latest": latest.get("passed"),
        "delta": (latest.get("passed") or 0) - (baseline.get("passed") or 0),
    }
    base_models = baseline.get("models_used")
    new_models = latest.get("models_used")
    return {
        "metrics": metrics,
        "regressions": regressions,
        "fixed": fixed,
        "added": added,
        "dropped": dropped,
        "models": {
            "baseline": base_models,
            "latest": new_models,
            "changed": bool(
                isinstance(base_models, list)
                and isinstance(new_models, list)
                and sorted(base_models) != sorted(new_models)
            ),
        },
        "status_counts": {
            "baseline": baseline.get("status_counts") or {},
            "latest": latest.get("status_counts") or {},
        },
    }


def _case_failures(deltas: dict[str, Any]) -> list[str]:
    """pass->fail case flips — always a regression, even across model changes."""
    return [
        f"case {cid!r} passed in baseline, fails now" for cid in deltas["regressions"]
    ]


def _metric_failures(
    deltas: dict[str, Any],
    *,
    max_voice_drop: float,
    max_p95_ratio: float,
    max_p95_abs_ms: int,
    max_token_ratio: float,
) -> list[str]:
    """Metric threshold failures (voice/p95/tokens); empty = none."""
    failures: list[str] = []
    voice = deltas["metrics"]["mean_voice"]
    if voice["delta"] is not None and voice["delta"] < -max_voice_drop:
        failures.append(
            f"mean_voice dropped {voice['delta']:+.3f} (allowed -{max_voice_drop})"
        )
    p95 = deltas["metrics"]["p95_ms"]
    if (
        p95["baseline"]
        and p95["latest"] is not None
        and p95["latest"] > p95["baseline"] * max_p95_ratio
        and p95["latest"] - p95["baseline"] > max_p95_abs_ms
    ):
        failures.append(
            f"p95_ms {p95['baseline']:.0f} -> {p95['latest']:.0f}"
            f" (>{max_p95_ratio}x and >+{max_p95_abs_ms}ms)"
        )
    toks = deltas["metrics"]["total_tokens"]
    if (
        toks["baseline"]
        and toks["latest"] is not None
        and toks["latest"] > toks["baseline"] * max_token_ratio
    ):
        failures.append(
            f"total_tokens {toks['baseline']:.0f} -> {toks['latest']:.0f}"
            f" (>{max_token_ratio}x)"
        )
    return failures


def check_regressions(
    deltas: dict[str, Any],
    *,
    max_voice_drop: float,
    max_p95_ratio: float,
    max_p95_abs_ms: int,
    max_token_ratio: float,
) -> list[str]:
    """Human-readable failure lines; empty list = no regression."""
    return _case_failures(deltas) + _metric_failures(
        deltas,
        max_voice_drop=max_voice_drop,
        max_p95_ratio=max_p95_ratio,
        max_p95_abs_ms=max_p95_abs_ms,
        max_token_ratio=max_token_ratio,
    )


def _fmt(value: Any, *, money: bool = False) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"${value:.4f}" if money else f"{value:.3f}"
    return str(value)


def _fmt_counts(counts: dict[str, Any] | None) -> str:
    if not counts:
        return "—"
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))


def _fmt_models(models: Any) -> str:
    if not isinstance(models, list) or not models:
        return "—"
    return ", ".join(str(m) for m in models)


def _print_model_note(models: dict[str, Any]) -> None:
    if models.get("changed"):
        print(
            f"MODEL CHANGED: {_fmt_models(models.get('baseline'))}"
            f" -> {_fmt_models(models.get('latest'))}"
        )
        print("cross-model metric deltas are informational; case flips still fail")
        print()
    elif bool(models.get("latest")) != bool(models.get("baseline")):
        which = "baseline" if models.get("latest") else "latest"
        print(f"note: {which} predates models_used — model guard skipped")
        print()


def _print_metrics(deltas: dict[str, Any]) -> None:
    print(f"{'metric':<14} {'baseline':>10} {'latest':>10} {'delta':>10}")
    print("-" * 48)
    for key, row in deltas["metrics"].items():
        money = key == "total_usd"
        print(
            f"{key:<14} {_fmt(row['baseline'], money=money):>10}"
            f" {_fmt(row['latest'], money=money):>10}"
            f" {_fmt(round(row['delta'], 4) if isinstance(row['delta'], float) else row['delta'], money=money):>10}"
        )
    status = deltas.get("status_counts") or {}
    if status.get("baseline") or status.get("latest"):
        print(
            f"{'status_counts':<14} {_fmt_counts(status.get('baseline')):>10}"
            f" {_fmt_counts(status.get('latest')):>10}"
        )


def _print_id_lists(deltas: dict[str, Any]) -> None:
    for label in ("regressions", "fixed", "added", "dropped"):
        ids = deltas[label]
        if ids:
            print(f"\n{label}: {', '.join(ids)}")


def _print_findings(warnings: list[str] | None, failures: list[str]) -> None:
    if warnings:
        print("WARNINGS (downgraded — model changed):")
        for line in warnings:
            print(f"  - {line}")
    if failures:
        print("REGRESSION:")
        for line in failures:
            print(f"  - {line}")
    else:
        print("no regression past thresholds")


def _print(
    deltas: dict[str, Any],
    failures: list[str],
    warnings: list[str] | None = None,
) -> None:
    _print_model_note(deltas.get("models") or {})
    _print_metrics(deltas)
    _print_id_lists(deltas)
    print()
    _print_findings(warnings, failures)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Diff committed baseline.json vs latest.json eval reports",
        epilog="Defaults: voice drop 0.05, p95 1.5x & +500ms, tokens 1.5x;"
        " any pass->fail case is always a regression.",
    )
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--latest", type=Path, default=DEFAULT_LATEST)
    parser.add_argument("--max-voice-drop", type=float, default=0.05)
    parser.add_argument("--max-p95-ratio", type=float, default=1.5)
    parser.add_argument("--max-p95-abs-ms", type=int, default=500)
    parser.add_argument("--max-token-ratio", type=float, default=1.5)
    parser.add_argument(
        "--allow-case-flips",
        action="store_true",
        help="Do not fail on pass->fail case flips (metric thresholds still apply)",
    )
    parser.add_argument(
        "--strict-models",
        action="store_true",
        help="Fail on metric regressions even when models_used differs between"
        " baseline and latest (default: model change downgrades metric"
        " regressions to warnings; case flips still fail)",
    )
    parser.add_argument(
        "--accept",
        action="store_true",
        help="Copy --latest over --baseline (accept current run as the new anchor)",
    )
    args = parser.parse_args(argv)

    if args.accept:
        if not args.latest.exists():
            print(f"eval_diff: {args.latest} not found", file=sys.stderr)
            return 2
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.latest, args.baseline)
        print(f"baseline updated: {args.baseline}")
        return 0

    baseline = _load(args.baseline)
    latest = _load(args.latest)
    if baseline is None or latest is None:
        return 2
    deltas = compute_deltas(baseline, latest)
    if args.allow_case_flips:
        deltas["regressions"] = []
    thresholds = {
        "max_voice_drop": args.max_voice_drop,
        "max_p95_ratio": args.max_p95_ratio,
        "max_p95_abs_ms": args.max_p95_abs_ms,
        "max_token_ratio": args.max_token_ratio,
    }
    warnings: list[str] = []
    if deltas["models"]["changed"] and not args.strict_models:
        # Cross-model metric deltas are informational — warn, don't fail.
        failures = _case_failures(deltas)
        warnings = _metric_failures(deltas, **thresholds)
    else:
        failures = check_regressions(deltas, **thresholds)
    _print(deltas, failures, warnings)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
