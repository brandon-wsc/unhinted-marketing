"""Unit tests for shared SMTP delivery (STARTTLS vs implicit TLS)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from internal.instance.config import InstanceSnapshot
from internal.notify import smtp


def _snap(
    *,
    smtp_host: str = "smtp.mx.cloudflare.net",
    smtp_port: int = 465,
    smtp_user: str = "api_token",
    smtp_password: str = "cf-token",
    smtp_tls: bool = True,
) -> InstanceSnapshot:
    return InstanceSnapshot(
        email_backend="smtp",
        email_from="admin@unhinted.hk",
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_user=smtp_user,
        smtp_password=smtp_password,
        smtp_tls=smtp_tls,
    )


@pytest.mark.asyncio
async def test_send_smtp_port_465_uses_smtp_ssl() -> None:
    ssl_smtp = MagicMock()
    ssl_cm = MagicMock()
    ssl_cm.__enter__.return_value = ssl_smtp
    ssl_cm.__exit__.return_value = False

    with (
        patch.object(smtp, "get_snapshot", return_value=_snap(smtp_port=465)),
        patch.object(smtp.smtplib, "SMTP_SSL", return_value=ssl_cm) as smtp_ssl,
        patch.object(smtp.smtplib, "SMTP") as smtp_plain,
    ):
        await smtp.send_smtp(
            to_email="member@example.com",
            subject="Join Org on Unhinted",
            body="body",
        )

    smtp_ssl.assert_called_once_with("smtp.mx.cloudflare.net", 465, timeout=30)
    smtp_plain.assert_not_called()
    ssl_smtp.starttls.assert_not_called()
    ssl_smtp.login.assert_called_once_with("api_token", "cf-token")
    ssl_smtp.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_send_smtp_port_465_ignores_smtp_tls_flag() -> None:
    ssl_smtp = MagicMock()
    ssl_cm = MagicMock()
    ssl_cm.__enter__.return_value = ssl_smtp
    ssl_cm.__exit__.return_value = False

    with (
        patch.object(
            smtp,
            "get_snapshot",
            return_value=_snap(smtp_port=465, smtp_tls=False),
        ),
        patch.object(smtp.smtplib, "SMTP_SSL", return_value=ssl_cm) as smtp_ssl,
        patch.object(smtp.smtplib, "SMTP") as smtp_plain,
    ):
        await smtp.send_smtp(
            to_email="member@example.com",
            subject="x",
            body="y",
        )

    smtp_ssl.assert_called_once_with("smtp.mx.cloudflare.net", 465, timeout=30)
    smtp_plain.assert_not_called()
    ssl_smtp.starttls.assert_not_called()
    ssl_smtp.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_send_smtp_port_587_uses_starttls() -> None:
    plain_smtp = MagicMock()
    plain_cm = MagicMock()
    plain_cm.__enter__.return_value = plain_smtp
    plain_cm.__exit__.return_value = False

    with (
        patch.object(
            smtp,
            "get_snapshot",
            return_value=_snap(
                smtp_host="smtp.resend.com",
                smtp_port=587,
                smtp_user="resend",
                smtp_password="re_xxx",
            ),
        ),
        patch.object(smtp.smtplib, "SMTP", return_value=plain_cm) as smtp_plain,
        patch.object(smtp.smtplib, "SMTP_SSL") as smtp_ssl,
    ):
        await smtp.send_smtp(
            to_email="member@example.com",
            subject="Join Org on Unhinted",
            body="body",
        )

    smtp_plain.assert_called_once_with("smtp.resend.com", 587, timeout=30)
    smtp_ssl.assert_not_called()
    plain_smtp.starttls.assert_called_once()
    plain_smtp.login.assert_called_once_with("resend", "re_xxx")
    plain_smtp.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_send_smtp_skips_when_host_unset() -> None:
    with (
        patch.object(smtp, "get_snapshot", return_value=_snap(smtp_host="")),
        patch.object(smtp.smtplib, "SMTP_SSL") as smtp_ssl,
        patch.object(smtp.smtplib, "SMTP") as smtp_plain,
    ):
        await smtp.send_smtp(
            to_email="member@example.com",
            subject="x",
            body="y",
        )
    smtp_ssl.assert_not_called()
    smtp_plain.assert_not_called()


def test_use_implicit_tls_ports() -> None:
    assert smtp._use_implicit_tls(465) is True
    assert smtp._use_implicit_tls(587) is False
    assert smtp._use_implicit_tls(25) is False
