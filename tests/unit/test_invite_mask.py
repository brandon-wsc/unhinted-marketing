"""Unit tests for invite preview email masking (ADR 0070)."""

from internal.auth.invites import mask_invite_email


def test_mask_invite_email_standard() -> None:
    assert mask_invite_email("ada@example.com") == "a***@example.com"


def test_mask_invite_email_single_char_local_part() -> None:
    assert mask_invite_email("a@example.com") == "a***@example.com"


def test_mask_invite_email_keeps_full_domain() -> None:
    assert mask_invite_email("john.doe@mail.acme.com.hk") == "j***@mail.acme.com.hk"


def test_mask_invite_email_without_at_sign_returns_mask_only() -> None:
    assert mask_invite_email("not-an-email") == "***"
