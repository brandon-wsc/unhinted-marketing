import uuid
from datetime import UTC, datetime, timedelta

from internal.auth.verification import classify_token
from internal.memory.models import EmailVerificationToken, User


def _row(**overrides):
    values = {
        "user_id": uuid.uuid4(),
        "token_hash": "x" * 64,
        "consumed_at": None,
        "revoked_at": None,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    values.update(overrides)
    return EmailVerificationToken(**values)


def _user(**overrides):
    values = {
        "email": "user@example.com",
        "password_hash": "hash",
        "display_name": "User",
        "email_verified_at": None,
        "is_active": True,
    }
    values.update(overrides)
    return User(**values)


def test_classify_token_replay_is_already_verified() -> None:
    now = datetime.now(UTC)
    assert classify_token(_row(), _user(email_verified_at=now), now=now) == "already_verified"


def test_classify_token_expired_and_revoked() -> None:
    now = datetime.now(UTC)
    expired = _row(expires_at=now - timedelta(seconds=1))
    assert classify_token(expired, _user(), now=now) == "expired"
    assert classify_token(_row(revoked_at=now), _user(), now=now) == "invalid"
    assert classify_token(_row(consumed_at=now), _user(), now=now) == "invalid"


def test_classify_token_inactive_or_missing_is_invalid() -> None:
    now = datetime.now(UTC)
    assert classify_token(_row(), _user(is_active=False), now=now) == "invalid"
    assert classify_token(None, _user(), now=now) == "invalid"
    assert classify_token(_row(), None, now=now) == "invalid"


def test_classify_token_consumable() -> None:
    now = datetime.now(UTC)
    assert classify_token(_row(), _user(), now=now) == "consumable"
