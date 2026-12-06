import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from internal.memory.models import (
    EmailVerificationToken,
    Entity,
    InviteRole,
    LlmCallRecord,
    OrganizationMember,
    OrgInvite,
    OrgRole,
    Product,
    User,
)


async def get_company(db: AsyncSession, company_id: uuid.UUID) -> Entity | None:
    return await db.scalar(
        select(Entity).where(Entity.id == company_id, Entity.entity_type == "company")
    )

async def list_companies(db: AsyncSession) -> list[Entity]:
    result = await db.scalars(select(Entity).where(Entity.entity_type == "company"))
    return list(result.all())

async def user_has_org_access(db: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID) -> bool:
    row = await db.scalar(
        select(OrganizationMember.id).where(
            OrganizationMember.user_id == user_id,
            OrganizationMember.organization_id == company_id,
        )
    )
    return row is not None

async def get_org_membership(
    db: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID
) -> OrganizationMember | None:
    return await db.scalar(
        select(OrganizationMember).where(
            OrganizationMember.user_id == user_id,
            OrganizationMember.organization_id == company_id,
        )
    )

async def list_org_members(
    db: AsyncSession, company_id: uuid.UUID
) -> list[tuple[OrganizationMember, User]]:
    result = await db.execute(
        select(OrganizationMember, User)
        .join(User, OrganizationMember.user_id == User.id)
        .where(OrganizationMember.organization_id == company_id)
        .order_by(OrganizationMember.created_at)
    )
    return list(result.all())

async def get_org_member_by_email(
    db: AsyncSession, company_id: uuid.UUID, email: str
) -> OrganizationMember | None:
    return await db.scalar(
        select(OrganizationMember)
        .join(User, OrganizationMember.user_id == User.id)
        .where(
            OrganizationMember.organization_id == company_id,
            func.lower(User.email) == email,
        )
    )

async def update_company_name(db: AsyncSession, company: Entity, name: str) -> Entity:
    company.name = name.strip()
    await db.flush()
    return company

async def update_org_member_role(
    db: AsyncSession, membership: OrganizationMember, role: OrgRole
) -> OrganizationMember:
    membership.role = role
    await db.flush()
    return membership

async def update_org_member_limit(
    db: AsyncSession, membership: OrganizationMember, monthly_token_limit: int | None
) -> OrganizationMember:
    """ADR 0041: set/clear a member's platform-key monthly cap (None = unlimited)."""
    membership.monthly_token_limit = monthly_token_limit
    await db.flush()
    return membership

def member_month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Current UTC calendar month as [start, end) — the ADR 0041 usage period."""
    now = now or datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start.replace(day=28) + timedelta(days=7)).replace(day=1)
    return start, end

async def sum_member_tokens_by_source(
    db: AsyncSession, *, user_id: uuid.UUID, company_id: uuid.UUID, since: datetime
) -> dict[str, int]:
    """Tokens per key_source spent by one member in one org since ``since`` (ADR 0041).

    The cap counts the member's whole spend — platform key ('env') and org BYOK
    ('org') are both the org's bill. Records flush asynchronously after the call,
    so this lags in-flight turns slightly.
    """
    rows = await db.execute(
        select(
            LlmCallRecord.key_source,
            func.coalesce(func.sum(LlmCallRecord.total_tokens), 0),
        )
        .where(
            LlmCallRecord.user_id == user_id,
            LlmCallRecord.company_id == company_id,
            LlmCallRecord.created_at >= since,
        )
        .group_by(LlmCallRecord.key_source)
    )
    return {src or "": int(total or 0) for src, total in rows.all()}

async def sum_org_tokens_by_source(
    db: AsyncSession, *, company_id: uuid.UUID, since: datetime
) -> dict[uuid.UUID, dict[str, int]]:
    """Tokens per member × key_source for the org since ``since`` (one grouped scan)."""
    rows = await db.execute(
        select(
            LlmCallRecord.user_id,
            LlmCallRecord.key_source,
            func.coalesce(func.sum(LlmCallRecord.total_tokens), 0),
        )
        .where(
            LlmCallRecord.company_id == company_id,
            LlmCallRecord.created_at >= since,
            LlmCallRecord.user_id.is_not(None),
        )
        .group_by(LlmCallRecord.user_id, LlmCallRecord.key_source)
    )
    out: dict[uuid.UUID, dict[str, int]] = {}
    for user_id, source, total in rows.all():
        if user_id is None:
            continue
        out.setdefault(user_id, {})[source or ""] = int(total or 0)
    return out

async def delete_org_member(db: AsyncSession, membership: OrganizationMember) -> None:
    await db.delete(membership)
    await db.flush()

async def user_has_any_org(db: AsyncSession, user_id: uuid.UUID) -> bool:
    row = await db.scalar(
        select(OrganizationMember.id).where(OrganizationMember.user_id == user_id)
    )
    return row is not None

async def list_user_memberships(db: AsyncSession, user_id: uuid.UUID) -> list[OrganizationMember]:
    result = await db.scalars(
        select(OrganizationMember).where(OrganizationMember.user_id == user_id)
    )
    return list(result.all())

async def count_org_members(db: AsyncSession, company_id: uuid.UUID) -> int:
    n = await db.scalar(
        select(func.count())
        .select_from(OrganizationMember)
        .where(OrganizationMember.organization_id == company_id)
    )
    return int(n or 0)

async def delete_company(db: AsyncSession, company: Entity) -> None:
    await db.delete(company)
    await db.flush()

async def _rehome_solo_products_to_mine(
    db: AsyncSession,
    *,
    from_company_id: uuid.UUID,
    to_company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Move all catalog rows onto dest as Mine (ADR 0015). Org SKU wins over Mine dupes."""
    rows = list(
        (await db.scalars(select(Product).where(Product.company_id == from_company_id))).all()
    )
    org_rows = [row for row in rows if row.owner_scope == "org"]
    mine_rows = [row for row in rows if row.owner_scope == "user"]
    taken_skus: set[str] = set()
    for row in org_rows:
        row.company_id = to_company_id
        row.owner_scope = "user"
        row.user_id = user_id
        taken_skus.add(row.sku)
    await db.flush()
    for row in mine_rows:
        if row.sku in taken_skus:
            await db.delete(row)
            continue
        row.company_id = to_company_id
        row.user_id = user_id
        taken_skus.add(row.sku)
    await db.flush()

async def clear_bootstrap_solo_org(
    db: AsyncSession, user_id: uuid.UUID, *, dest_company_id: uuid.UUID
) -> bool:
    """ADR 0013/0015: drop a register-bootstrap org so invite accept can proceed.

    Returns True if the user has no membership, or their only membership was
    sole owner of a single-member org (products rehomed to dest Mine, org
    deleted). Returns False if a real team membership blocks accept (caller
    should 409).
    """
    memberships = await list_user_memberships(db, user_id)
    if not memberships:
        return True
    if len(memberships) != 1:
        return False
    membership = memberships[0]
    if membership.role != "owner":
        return False
    if await count_org_members(db, membership.organization_id) != 1:
        return False
    company = await get_company(db, membership.organization_id)
    if company is None:
        return False
    await _rehome_solo_products_to_mine(
        db,
        from_company_id=company.id,
        to_company_id=dest_company_id,
        user_id=user_id,
    )
    await db.delete(membership)
    await db.flush()
    await delete_company(db, company)
    return True

async def create_org_member(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    role: OrgRole,
    monthly_token_limit: int | None = None,
) -> OrganizationMember:
    membership = OrganizationMember(
        user_id=user_id,
        organization_id=company_id,
        role=role,
        monthly_token_limit=monthly_token_limit,
    )
    db.add(membership)
    await db.flush()
    return membership

async def create_org_invite(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    email: str,
    role: InviteRole,
    token_hash: str,
    invited_by: uuid.UUID,
    expires_at: datetime,
    monthly_token_limit: int | None = None,
) -> OrgInvite:
    invite = OrgInvite(
        organization_id=organization_id,
        email=email,
        role=role,
        token_hash=token_hash,
        invited_by=invited_by,
        expires_at=expires_at,
        monthly_token_limit=monthly_token_limit,
    )
    db.add(invite)
    await db.flush()
    return invite

async def list_pending_org_invites(db: AsyncSession, company_id: uuid.UUID) -> list[OrgInvite]:
    result = await db.scalars(
        select(OrgInvite)
        .where(
            OrgInvite.organization_id == company_id,
            OrgInvite.accepted_at.is_(None),
            OrgInvite.revoked_at.is_(None),
        )
        .order_by(OrgInvite.created_at.desc())
    )
    return list(result.all())

async def get_org_invite(
    db: AsyncSession, company_id: uuid.UUID, invite_id: uuid.UUID
) -> OrgInvite | None:
    return await db.scalar(
        select(OrgInvite).where(
            OrgInvite.id == invite_id,
            OrgInvite.organization_id == company_id,
        )
    )

async def get_org_invite_by_token_hash(db: AsyncSession, token_hash: str) -> OrgInvite | None:
    return await db.scalar(
        select(OrgInvite)
        .options(selectinload(OrgInvite.organization))
        .where(OrgInvite.token_hash == token_hash)
    )

async def revoke_org_invite(db: AsyncSession, invite: OrgInvite) -> OrgInvite:
    invite.revoked_at = datetime.now(UTC)
    await db.flush()
    return invite

async def accept_org_invite(db: AsyncSession, invite: OrgInvite) -> OrgInvite:
    invite.accepted_at = datetime.now(UTC)
    await db.flush()
    return invite

async def get_email_verification_token_by_hash(
    db: AsyncSession, token_hash: str
) -> EmailVerificationToken | None:
    return await db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.token_hash == token_hash)
        .options(selectinload(EmailVerificationToken.user))
    )

async def get_latest_email_verification_token(
    db: AsyncSession, user_id: uuid.UUID
) -> EmailVerificationToken | None:
    return await db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.user_id == user_id)
        .order_by(EmailVerificationToken.created_at.desc())
        .limit(1)
    )

async def update_company_profile(db: AsyncSession, company: Entity, *, patch: dict) -> Entity:
    """Shallow-merge keys into company.profile JSONB (preserves unrelated keys)."""
    from sqlalchemy.orm.attributes import flag_modified

    profile = dict(company.profile or {})
    profile.update(patch)
    company.profile = profile
    flag_modified(company, "profile")
    await db.flush()
    return company
