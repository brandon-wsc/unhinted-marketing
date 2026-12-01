"""Email verification token lifecycle for cloud self-serve registration."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, TypeAlias
from urllib.parse import urlencode

from sqlalchemy import select, update

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth.jwt import hash_refresh_token
from internal.instance.config import get_snapshot
from internal.memory import repos
from internal.memory.models import EmailVerificationToken, User

VERIFICATION_TOKEN_TTL_HOURS = 24
RESEND_COOLDOWN_SECONDS = 60

TokenVerdict: TypeAlias = Literal["consumable", "already_verified", "expired", "invalid"]
VerifiedEmail: TypeAlias = tuple[Literal["verified"], User]
VerificationResult: TypeAlias = (
    VerifiedEmail | Literal["already_verified", "expired", "invalid"]
)


def generate_verification_token() -> str:
    return secrets.token_urlsafe(48)


def hash_verification_token(token: str) -> str:
    return hash_refresh_token(token)


def verification_expires_at(*, now: datetime | None = None) -> datetime:
    base = now or datetime.now(UTC)
    return base + timedelta(hours=VERIFICATION_TOKEN_TTL_HOURS)


def build_verification_url(raw_token: str, *, next_path: str | None = None) -> str:
    base = get_snapshot().web_base_url.rstrip("/")
    url = f"{base}/verify-email/{raw_token}"
    if next_path:
        url = f"{url}?{urlencode({'next': next_path})}"
    return url


def classify_token(
    row: EmailVerificationToken | None,
    user: User | None,
    *,
    now: datetime,
) -> TokenVerdict:
    if row is None or user is None or not user.is_active:
        return "invalid"
    if user.email_verified_at is not None:
        return "already_verified"
    if row.consumed_at is not None or row.revoked_at is not None:
        return "invalid"
    if row.expires_at < now:
        return "expired"
    return "consumable"


async def issue_verification_token(
    db: AsyncSession,
    user: User,
) -> str | None:
    now = datetime.now(UTC)
    locked_user = await db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_user is None or locked_user.email_verified_at is not None or not locked_user.is_active:
        return None

    latest = await repos.get_latest_email_verification_token(db, locked_user.id)
    if latest and (now - latest.created_at).total_seconds() < RESEND_COOLDOWN_SECONDS:
        return None

    await db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.consumed_at.is_(None),
            EmailVerificationToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )

    raw = generate_verification_token()
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=hash_verification_token(raw),
            expires_at=verification_expires_at(now=now),
        )
    )
    await db.flush()
    return raw


async def consume_verification_token(
    db: AsyncSession, *, raw_token: str
) -> VerificationResult:
    # Lock ordering is always user row -> token row so a concurrent verify and
    # resend/reissue (which locks the user first in issue_verification_token)
    # serialize instead of deadlocking.
    token_hash = hash_verification_token(raw_token)
    now = datetime.now(UTC)
    unlocked = await repos.get_email_verification_token_by_hash(db, token_hash)
    if unlocked is None:
        return "invalid"

    user = await db.scalar(
        select(User)
        .where(User.id == unlocked.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = await db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.id == unlocked.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None or row is None:
        return "invalid"

    verdict = classify_token(row, user, now=now)
    if verdict != "consumable":
        return verdict

    row.consumed_at = now
    user.email_verified_at = now
    await db.flush()
    return "verified", user


async def resend_verification(
    db: AsyncSession,
    *,
    email: str | None = None,
    raw_token: str | None = None,
) -> tuple[User, str] | None:
    user: User | None = None
    if email is not None:
        user = await db.scalar(select(User).where(User.email == email.strip().lower()))
    elif raw_token is not None:
        row = await repos.get_email_verification_token_by_hash(
            db, hash_verification_token(raw_token)
        )
        user = row.user if row else None

    if user is None or user.email_verified_at is not None or not user.is_active:
        return None
    raw = await issue_verification_token(db, user)
    if raw is None:
        return None
    await db.commit()
    return user, raw
