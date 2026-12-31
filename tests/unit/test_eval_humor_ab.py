"""Unit tests for the humor A/B eval script and HumorPipelineTrace telemetry."""

from __future__ import annotations

import pytest

from internal.session import execute_harness as EH
from scripts import eval_humor_ab as AB
from tests.eval import voice_judge as VJ
from tests.unit.lc_fakes import _ScriptedChat, out_call


@pytest.fixture(autouse=True)
def _clear_overrides() -> None:
    EH.set_execute_model_override(None)
    EH.set_humor_pipeline_overrides(diverge=None, compress=None)
    VJ.set_voice_judge_model_override(None)
    AB.set_pairwise_judge_model_override(None)
    yield
    EH.set_execute_model_override(None)
    EH.set_humor_pipeline_overrides(diverge=None, compress=None)
    VJ.set_voice_judge_model_override(None)
    AB.set_pairwise_judge_model_override(None)


def _cand(payload: dict) -> _ScriptedChat:
    return _ScriptedChat(messages=iter([out_call("HumorCandidateOut", payload)]))


@pytest.mark.asyncio
async def test_run_ab_case_records_trace_and_unflips_pairwise_winner() -> None:
    EH.set_execute_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "DraftOut",
                        {
                            "caption": "當你以為改少少好快搞掂，其實又要 OT 😂",
                            "hashtags": ["#OT"],
                            "cta": "",
                        },
                    )
                ]
            )
        )
    )
    EH.set_humor_pipeline_overrides(
        diverge={
            "blunt_translation": _cand(
                {
                    "device": "blunt_translation",
                    "caption": "聽完就知準備 OT！😂",
                    "hashtags": ["#OT"],
                }
            ),
            "sharp_insight": _cand(
                {
                    "device": "sharp_insight",
                    "caption": "好簡單改少少 即係準備 OT",
                    "hashtags": ["#職場生存", "#OT"],
                    "cta": "",
                }
            ),
            "direct_pain_fix": _cand(
                {
                    "device": "direct_pain_fix",
                    "skip_humor": True,
                    "skip_reason": "skip",
                }
            ),
            "humble_editor": _cand(
                {
                    "device": "humble_editor",
                    "skip_humor": True,
                    "skip_reason": "skip",
                }
            ),
            "straight": _cand(
                {
                    "device": "straight",
                    "caption": "改稿成日超時，記得預留緩衝時間。",
                    "hashtags": ["#職場"],
                }
            ),
        },
        compress=_ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "DraftOut",
                        {
                            "caption": "好簡單改少少 即係準備 OT",
                            "hashtags": ["#職場生存", "#OT"],
                            "cta": "",
                            "selected_device": "sharp_insight",
                        },
                    )
                ]
            )
        ),
    )
    VJ.set_voice_judge_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "VoiceJudgeOut",
                        {"scene": 2, "layers": 2, "bridge": 3, "locale": 3, "wit": 1, "safety": 5},
                    ),
                    out_call(
                        "VoiceJudgeOut",
                        {"scene": 5, "layers": 4, "bridge": 5, "locale": 5, "wit": 5, "safety": 5},
                    ),
                ]
            )
        )
    )
    # index=1 flips A/B so Draft A is harness; winner "A" must map back to "harness".
    AB.set_pairwise_judge_model_override(
        _ScriptedChat(
            messages=iter(
                [out_call("PairwiseJudgeOut", {"winner": "A", "reason": "deadpan restraint"})]
            )
        )
    )

    row = await AB.run_ab_case(AB.AB_CASES[2], index=1, skip_judge=False)
    assert row["single"]["cringe_ok"] is False
    assert row["harness"]["cringe_ok"] is True
    assert row["pairwise_winner"] == "harness"

    trace = row["trace"]
    assert trace is not None
    assert trace["outcome"] == "compressed"
    assert trace["selected_device"] == "sharp_insight"
    assert trace["skipped_devices"] == ("direct_pain_fix", "humble_editor")
    assert len(trace["culled"]) == 1
    assert trace["culled"][0]["device"] == "blunt_translation"
    assert "self_laugh" in trace["culled"][0]["cringe_hits"]
    assert "tone_lock" in trace["culled"][0]["cringe_hits"]

    summary = AB.summarize_ab_results([row])
    assert summary["single_mean_wit"] == 1.0
    assert summary["harness_mean_wit"] == 5.0
    assert summary["pairwise"] == {"harness": 1, "single": 0, "tie": 0}
    assert summary["telemetry"]["outcomes"] == {"compressed": 1}
    assert summary["telemetry"]["skipped_devices_total"] == 2
    assert summary["telemetry"]["culled_kinds"]["self_laugh"] == 1
