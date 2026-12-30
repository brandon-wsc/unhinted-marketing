"""Broad except hygiene gate (scripts/check_except_hygiene.py) — no Postgres."""

from __future__ import annotations

import pytest

from scripts.check_except_hygiene import (
    BROAD_EXCEPT_BASELINE,
    ROOT,
    UNLOGGED_BROAD_ALLOW,
    check_source,
    scope_files,
)


def rules(source: str, filename: str = "internal/synthetic.py") -> list[tuple[str, str]]:
    return [(f.function, f.rule) for f in check_source(source, filename)]


@pytest.mark.parametrize(
    "source",
    [
        """
def handler():
    try:
        return work()
    except Exception:
        return []
""",
        """
def handler():
    try:
        return work()
    except:
        pass
""",
        """
def handler():
    try:
        return work()
    except (ValueError, Exception):
        return None
""",
        """
def handler():
    try:
        return work()
    except BaseException:
        return None
""",
    ],
)
def test_unlogged_broad_except_is_flagged_e1(source: str):
    findings = check_source(source, "internal/synthetic.py")
    assert [(f.function, f.rule) for f in findings] == [("handler", "E1")]
    assert "audit-allow" in findings[0].message


def test_logged_broad_except_in_new_file_is_flagged_e2():
    source = """
import logging

logger = logging.getLogger(__name__)

def handler():
    try:
        return work()
    except Exception as exc:
        logger.warning("work failed: %s", exc)
        return None
"""
    findings = check_source(source, "internal/new_module.py")
    assert [(f.function, f.rule) for f in findings] == [("handler", "E2")]
    assert "(1 > 0)" in findings[0].message


def test_audit_allow_with_reason_suppresses_e1_and_e2():
    unlogged_suppressed = """
def handler():
    try:
        return work()
    except Exception:  # audit-allow(ERR-01): intentional fallback
        return []
"""
    logged_suppressed = """
import logging

logger = logging.getLogger(__name__)

def handler():
    # audit-allow(ERR-03): optional cleanup best-effort
    try:
        return work()
    except Exception as exc:
        logger.warning("cleanup failed: %s", exc)
"""
    preceding_suppressed = """
def handler():
    try:
        return work()
    # audit-allow(*): fallback on any parse failure
    except Exception:
        return None
"""
    assert check_source(unlogged_suppressed, "internal/synthetic.py") == []
    assert check_source(logged_suppressed, "internal/synthetic.py") == []
    assert check_source(preceding_suppressed, "internal/synthetic.py") == []


def test_bare_audit_allow_without_reason_does_not_suppress():
    unlogged_bare = """
def handler():
    try:
        return work()
    except Exception:  # audit-allow(ERR-01):
        return []
"""
    logged_bare = """
import logging

logger = logging.getLogger(__name__)

def handler():
    try:
        return work()
    except Exception as exc:  # audit-allow(ERR-01):
        logger.warning("failed: %s", exc)
"""
    assert rules(unlogged_bare) == [("handler", "E1")]
    assert rules(logged_bare) == [("handler", "E2")]


def test_reraising_broad_except_passes():
    source = """
import logging

logger = logging.getLogger(__name__)

def handler():
    try:
        return work()
    except Exception:
        logger.exception("boom")
        raise
"""
    assert check_source(source, "internal/synthetic.py") == []


def test_typed_except_passes():
    source = """
def handler():
    try:
        return int(raw)
    except ValueError:
        return None
"""
    assert check_source(source, "internal/synthetic.py") == []


def test_unlogged_allowlist_entries_are_valid():
    assert UNLOGGED_BROAD_ALLOW
    for (rel, function), reason in UNLOGGED_BROAD_ALLOW.items():
        assert rel.startswith(("internal/", "cmd/"))
        assert (ROOT / rel).is_file()
        assert function
        assert reason.strip()


def test_broad_except_baseline_entries_are_positive_for_existing_files():
    assert BROAD_EXCEPT_BASELINE
    for rel, limit in BROAD_EXCEPT_BASELINE.items():
        assert rel.startswith(("internal/", "cmd/"))
        assert (ROOT / rel).is_file()
        assert isinstance(limit, int)
        assert limit > 0


def test_repo_tree_passes():
    failures = []
    for path in scope_files():
        rel = path.relative_to(ROOT).as_posix()
        findings = check_source(path.read_text(encoding="utf-8"), rel)
        failures.extend(
            f"{f.file}:{f.line} [{f.rule}] {f.function}: {f.message}"
            for f in findings
        )
    assert failures == []


def test_broad_contextlib_suppress_is_flagged_e1():
    source = """
import contextlib

def handler():
    with contextlib.suppress(Exception):
        cleanup()
"""
    findings = check_source(source, "internal/synthetic.py")
    assert [(f.function, f.rule) for f in findings] == [("handler", "E1")]
    assert "suppress" in findings[0].message


def test_documented_broad_suppress_passes_and_narrow_suppress_passes():
    documented = """
import contextlib

def handler():
    # audit-allow(ERR-03): cleanup failure must not block shutdown
    with contextlib.suppress(Exception):
        cleanup()
"""
    narrow = """
from contextlib import suppress

def handler():
    with suppress(ValueError):
        cleanup()
"""
    assert check_source(documented, "internal/synthetic.py") == []
    assert check_source(narrow, "internal/synthetic.py") == []


def test_raise_inside_nested_def_does_not_count_as_reraise():
    source = """
def handler():
    try:
        return work()
    except Exception:
        def inner():
            raise RuntimeError("later")
        return inner
"""
    assert rules(source) == [("handler", "E1")]


def test_audit_allow_marker_is_scoped_to_one_handler():
    source = """
import logging

logger = logging.getLogger(__name__)

def handler():
    try:
        first()
    except Exception:  # audit-allow(ERR-01): first failure is logged and skipped
        logger.warning("first failed")
    try:
        second()
    except Exception:
        logger.warning("second failed")
"""
    assert rules(source) == [("handler", "E2")]


def test_single_word_audit_allow_reason_is_rejected():
    source = """
def handler():
    try:
        return work()
    except Exception:  # audit-allow(ERR-01): x
        return None
"""
    assert rules(source) == [("handler", "E1")]


def test_log_call_inside_nested_def_does_not_count_as_logged():
    source = """
def handler():
    try:
        return work()
    except Exception:
        def inner():
            logger.warning("later")
        return inner
"""
    assert rules(source) == [("handler", "E1")]


def test_marker_on_previous_handler_does_not_exempt_next_handler():
    source = """
import logging

logger = logging.getLogger(__name__)

def handler():
    try:
        first()
    except Exception:
        logger.warning("a")  # audit-allow(ERR-01): first failure is logged
    except Exception:
        pass
"""
    assert rules(source) == [("handler", "E1")]
