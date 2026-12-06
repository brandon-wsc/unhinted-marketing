"""Except-handler audit (scripts/except_audit.py) — extraction + rule mapping.

The LLM judge is never called here; these tests cover the deterministic
half: candidate extraction, hunk filtering, rule selection, suppression.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from scripts import except_audit
from scripts.except_audit import RULES, Candidate, find_candidates

SRC = '''
async def check_token(db, tok):
    try:
        return await verify(db, tok)
    except Exception:
        logger.warning("verify failed")
        return None


async def save_stuff(db, row):
    try:
        await db.add(row)
    except Exception:
        logger.exception("add failed")
        return {"ok": True}


def no_except():
    return 42
'''


def test_extracts_enclosing_function():
    cands = find_candidates(SRC, "internal/x.py", None)
    assert len(cands) == 2
    assert cands[0].fn_name == "check_token"
    assert cands[1].fn_name == "save_stuff"
    assert "return await verify" in cands[0].fn_source


def test_hunk_ranges_filter():
    # Hunk touching only lines 12-18 → only save_stuff's handler qualifies.
    cands = find_candidates(SRC, "internal/x.py", [(12, 18)])
    assert [c.fn_name for c in cands] == ["save_stuff"]
    # Hunk outside both functions → nothing.
    assert find_candidates(SRC, "internal/x.py", [(40, 50)]) == []


def test_empty_hunks_audit_nothing():
    # Deletion-only diff / pure rename — no added line can overlap.
    assert find_candidates(SRC, "internal/x.py", []) == []


def test_annot_line_clamps_into_diff():
    # The except line (13) is outside the hunk → annotation lands on the
    # nearest in-diff line so GitHub renders it inline.
    cands = find_candidates(SRC, "internal/x.py", [(10, 12)])
    assert cands[0].fn_name == "save_stuff"
    assert cands[0].line == 13  # the `except` line
    assert cands[0].annot_line == 12


def test_guard_name_gets_err02():
    cands = find_candidates(SRC, "internal/x.py", None)
    check = next(c for c in cands if c.fn_name == "check_token")
    assert "ERR-02" in check.rules


def test_guard_file_gets_err02():
    cands = find_candidates(SRC, "internal/auth/deps.py", None)
    assert all("ERR-02" in c.rules for c in cands)


def test_err03_only_when_no_exit():
    cands = find_candidates(SRC, "internal/x.py", None)
    # Both handlers return → ERR-03 off.
    assert all("ERR-03" not in c.rules for c in cands)


def test_err03_on_blackhole():
    src = """
def f():
    try:
        work()
    except Exception:
        pass
"""
    cands = find_candidates(src, "internal/x.py", None)
    assert cands[0].rules == ["ERR-01", "ERR-03"]


def test_audit_allow_suppression():
    src = """
def f():
    try:
        work()
    except Exception:
        # audit-allow(ERR-01): intentionally returns the optimistic shape
        return {"ok": True}
"""
    cands = find_candidates(src, "internal/x.py", None)
    assert cands == []  # ERR-01 suppressed; no ERR-03 (returns)


def test_audit_allow_without_reason_does_not_suppress():
    src = """
def f():
    try:
        work()
    except Exception:
        # audit-allow(ERR-01)
        return {"ok": True}
"""
    cands = find_candidates(src, "internal/x.py", None)
    assert cands and "ERR-01" in cands[0].rules


def test_audit_allow_star_suppresses_all():
    src = """
def f():
    # audit-allow(*): legacy shim
    try:
        work()
    except Exception:
        pass
"""
    assert find_candidates(src, "internal/x.py", None) == []


def test_module_level_except():
    src = """
try:
    import optional_thing
except ImportError:
    optional_thing = None
"""
    cands = find_candidates(src, "internal/x.py", None)
    assert cands and cands[0].fn_name == "<module>"


@pytest.mark.asyncio
async def test_score_except_candidates_uses_judge_reason_with_rule_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = Candidate(
        file="internal/x.py",
        line=10,
        annot_line=10,
        fn_name="save",
        fn_source="def save(): pass",
        handler_source="except Exception:\n    return {'ok': True}",
        rules=["ERR-01", "ERR-03"],
    )
    monkeypatch.setattr(
        except_audit,
        "_judge",
        AsyncMock(
            return_value={
                "ERR-01": {
                    "verdict": True,
                    "confidence": 0.9,
                    "reason": "Returns ok=True after swallowing DB write failure.",
                },
                "ERR-03": {
                    "verdict": True,
                    "confidence": 0.85,
                    "reason": "   ",
                },
            }
        ),
    )

    findings, errors = await except_audit._score_except_candidates([cand])

    assert errors == []
    assert len(findings) == 2
    assert findings[0]["message"] == (
        "ERR-01 (p=0.90): Returns ok=True after swallowing DB write failure."
    )
    assert findings[1]["message"] == f"ERR-03 (p=0.85): {RULES['ERR-03']}"
