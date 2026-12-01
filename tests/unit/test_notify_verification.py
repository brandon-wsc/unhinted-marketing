"""Unit tests for verification email backend dispatch."""

from __future__ import annotations

import logging

import pytest

import internal.auth.verification as auth_verification
from internal.instance.config import EmailBackend, InstanceSnapshot
from internal.notify import verification


def _snap(backend: EmailBackend) -> InstanceSnapshot:
    return InstanceSnapshot(
        web_base_url="https://app.unhinted.hk",
        email_backend=backend,
        email_from="admin@unhinted.hk",
    )


def _patch_snapshot(monkeypatch: pytest.MonkeyPatch, backend: EmailBackend) -> None:
    snap = _snap(backend)
    monkeypatch.setattr(verification, "get_snapshot", lambda: snap)
    monkeypatch.setattr(auth_verification, "get_snapshot", lambda: snap)


@pytest.mark.asyncio
async def test_smtp_backend_sends_url_bearing_body(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict] = []

    async def capture(**kwargs) -> None:
        sent.append(kwargs)

    _patch_snapshot(monkeypatch, "smtp")
    monkeypatch.setattr(verification, "send_smtp", capture)

    await verification.deliver_verification_email(to_email="ada@example.com", raw_token="raw-abc")

    assert len(sent) == 1
    assert sent[0]["to_email"] == "ada@example.com"
    assert sent[0]["subject"] == verification.SUBJECT
    assert "https://app.unhinted.hk/verify-email/raw-abc" in sent[0]["body"]


@pytest.mark.asyncio
async def test_console_backend_logs_instead_of_sending(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail_send(**kwargs) -> None:
        raise AssertionError("send_smtp must not run for console backend")

    _patch_snapshot(monkeypatch, "console")
    monkeypatch.setattr(verification, "send_smtp", fail_send)

    with caplog.at_level(logging.INFO, logger="internal.notify.verification"):
        await verification.deliver_verification_email(
            to_email="ada@example.com", raw_token="raw-abc"
        )

    assert "ada@example.com" in caplog.text
    assert "https://app.unhinted.hk/verify-email/raw-abc" in caplog.text


@pytest.mark.asyncio
async def test_link_backend_degrades_to_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail_send(**kwargs) -> None:
        raise AssertionError("send_smtp must not run for link backend")

    _patch_snapshot(monkeypatch, "link")
    monkeypatch.setattr(verification, "send_smtp", fail_send)

    with caplog.at_level(logging.INFO, logger="internal.notify.verification"):
        await verification.deliver_verification_email(
            to_email="ada@example.com", raw_token="raw-abc"
        )

    assert "https://app.unhinted.hk/verify-email/raw-abc" in caplog.text


@pytest.mark.asyncio
async def test_delivery_failure_is_swallowed_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(**kwargs) -> None:
        raise RuntimeError("smtp down")

    _patch_snapshot(monkeypatch, "smtp")
    monkeypatch.setattr(verification, "send_smtp", boom)

    with caplog.at_level(logging.ERROR, logger="internal.notify.verification"):
        await verification.deliver_verification_email(
            to_email="ada@example.com", raw_token="raw-abc"
        )

    assert "ada@example.com" in caplog.text
    assert "smtp down" in caplog.text
