import uuid
from datetime import datetime

from sqlalchemy import (
    delete,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    SocialAccount,
)
from internal.memory.repos._common import affected_rows


async def get_social_account(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> SocialAccount | None:
    return await db.scalar(
        select(SocialAccount).where(
            SocialAccount.company_id == company_id,
            SocialAccount.platform == platform,
        )
    )

async def get_social_account_by_id(db: AsyncSession, row_id: uuid.UUID) -> SocialAccount | None:
    return await db.get(SocialAccount, row_id)

def social_account_is_connected(row: SocialAccount | None) -> bool:
    """True when Confirm can publish with this row (not an OAuth placeholder)."""
    if row is None:
        return False
    return bool((row.ig_user_id or "").strip() and (row.token_last4 or "").strip())

async def list_social_accounts(db: AsyncSession, company_id: uuid.UUID) -> list[SocialAccount]:
    stmt = (
        select(SocialAccount)
        .where(SocialAccount.company_id == company_id)
        .order_by(SocialAccount.created_at.asc())
    )
    result = await db.scalars(stmt)
    return list(result.all())

async def upsert_social_account(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    platform: str,
    ig_user_id: str,
    access_token_encrypted: str,
    token_last4: str,
    expires_at: datetime | None,
    created_by: uuid.UUID | None,
) -> SocialAccount:
    row = await get_social_account(db, company_id, platform)
    if row is None:
        row = SocialAccount(
            company_id=company_id,
            platform=platform,
            ig_user_id=ig_user_id,
            access_token_encrypted=access_token_encrypted,
            token_last4=token_last4,
            expires_at=expires_at,
            created_by=created_by,
            last_error_kind=None,
        )
        db.add(row)
    else:
        row.ig_user_id = ig_user_id
        row.access_token_encrypted = access_token_encrypted
        row.token_last4 = token_last4
        row.expires_at = expires_at
        row.last_error_kind = None
        row.last_verified_at = None
    await db.flush()
    return row

def social_pending_state_clear(row: SocialAccount) -> None:
    """Clear OAuth pending state after the exchange ends (success or failure)."""
    row.oauth_connect_state = None

async def abort_social_oauth_row(db: AsyncSession, row: SocialAccount) -> None:
    """Drop pending OAuth without disconnecting an already-linked account."""
    if social_account_is_connected(row):
        social_pending_state_clear(row)
    else:
        await db.delete(row)
    await db.flush()

async def cancel_social_oauth(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> None:
    """Editor abort of an in-flight connect (timeout, cancel, popup closed)."""
    row = await get_social_account(db, company_id, platform)
    if row is None or not row.oauth_connect_state:
        return
    await abort_social_oauth_row(db, row)

async def find_social_account_by_oauth_state(db: AsyncSession, state: str) -> SocialAccount | None:
    """Resolve the SocialAccount row from a callback state.

    BYO state is `{row_id}:{blob}`; relay state prefixes the registry slug —
    `{instance_id}:{row_id}:{blob}` — so take whichever segment parses as a
    UUID.
    """
    for segment in (state or "").split(":")[:2]:
        try:
            row_uuid = uuid.UUID(segment)
        except (ValueError, AttributeError):
            continue
        return await get_social_account_by_id(db, row_uuid)
    return None

async def clear_social_oauth_state_for_state(db: AsyncSession, state: str | None) -> None:
    """Clear pending OAuth state after a failed / aborted callback.

    First-time connect leaves an empty placeholder — delete it so list /
    Confirm stay not-connected. Rotate keeps the already-connected row.
    """
    if not state:
        return
    row = await find_social_account_by_oauth_state(db, state)
    if row is None:
        return
    await abort_social_oauth_row(db, row)

async def delete_social_account(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> bool:
    row = await get_social_account(db, company_id, platform)
    if row is None:
        return False
    await db.delete(row)
    return True

async def delete_social_accounts_by_ig_user_id(db: AsyncSession, ig_user_id: str) -> int:
    """Meta platform callbacks (ADR 0033): drop every connection an IG user
    has across orgs — the deauthorize/data-deletion payload only carries the
    user id, not a company."""
    result = await db.execute(delete(SocialAccount).where(SocialAccount.ig_user_id == ig_user_id))
    return affected_rows(result)
