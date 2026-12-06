import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    delete,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    Attachment,
    InstanceSettings,
    MigrationDoneKey,
    PreviewDraft,
    PreviewImage,
    StorageConfig,
    StorageMigration,
)

OPEN_MIGRATION_STATES = (
    "validating",
    "copying",
    "verifying",
    "ready_to_flip",
    "flipping",
    "completed",
    "cleaning",
)

async def get_active_storage_config(db: AsyncSession) -> StorageConfig | None:
    return await db.scalar(select(StorageConfig).where(StorageConfig.active.is_(True)))

async def get_storage_config(db: AsyncSession, config_id: uuid.UUID) -> StorageConfig | None:
    return await db.get(StorageConfig, config_id)

async def list_storage_configs(db: AsyncSession) -> list[StorageConfig]:
    return list((await db.scalars(select(StorageConfig))).all())

async def insert_storage_config(
    db: AsyncSession,
    *,
    backend: str,
    bucket: str | None = None,
    endpoint_url: str | None = None,
    region: str = "us-east-1",
    public_base_url: str | None = None,
    access_key: str | None = None,
    secret_key_encrypted: str | None = None,
    secret_last4: str | None = None,
    seeded_from_env: bool = False,
    active: bool = False,
    company_id: uuid.UUID | None = None,
) -> StorageConfig:
    row = StorageConfig(
        company_id=company_id,
        backend=backend,
        bucket=bucket,
        endpoint_url=endpoint_url,
        region=region or "us-east-1",
        public_base_url=public_base_url,
        access_key=access_key,
        secret_key_encrypted=secret_key_encrypted,
        secret_last4=secret_last4,
        seeded_from_env=seeded_from_env,
        active=active,
    )
    db.add(row)
    await db.flush()
    return row

async def deactivate_storage_configs(db: AsyncSession) -> None:
    rows = (await db.scalars(select(StorageConfig).where(StorageConfig.active.is_(True)))).all()
    for row in rows:
        row.active = False
    await db.flush()

async def get_open_storage_migration(db: AsyncSession) -> StorageMigration | None:
    return await db.scalar(
        select(StorageMigration)
        .where(StorageMigration.state.in_(OPEN_MIGRATION_STATES))
        .order_by(StorageMigration.created_at.desc())
        .limit(1)
    )

async def get_latest_storage_migration(db: AsyncSession) -> StorageMigration | None:
    return await db.scalar(
        select(StorageMigration).order_by(StorageMigration.created_at.desc()).limit(1)
    )

async def get_storage_migration(
    db: AsyncSession, migration_id: uuid.UUID
) -> StorageMigration | None:
    return await db.get(StorageMigration, migration_id)

async def insert_storage_migration(
    db: AsyncSession,
    *,
    target_config_id: uuid.UUID,
    source_config_id: uuid.UUID | None,
) -> StorageMigration:
    row = StorageMigration(
        state="validating",
        target_config_id=target_config_id,
        source_config_id=source_config_id,
        stats={"scanned": 0, "copied": 0, "skipped": 0, "bytes": 0, "orphans": 0},
        error_keys=[],
    )
    db.add(row)
    await db.flush()
    return row

async def claim_storage_migration_lease(
    db: AsyncSession,
    migration_id: uuid.UUID,
    *,
    lease_until: datetime,
) -> StorageMigration | None:
    """Claim or renew a lease. NULL or expired leases are claimable."""
    now = datetime.now(UTC)
    result = await db.execute(
        select(StorageMigration)
        .where(
            StorageMigration.id == migration_id,
            or_(
                StorageMigration.lease_expires_at.is_(None),
                StorageMigration.lease_expires_at < now,
            ),
        )
        .with_for_update(skip_locked=True)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.lease_expires_at = lease_until
    await db.flush()
    return row

async def renew_storage_migration_lease(
    db: AsyncSession,
    migration_id: uuid.UUID,
    *,
    lease_until: datetime,
) -> None:
    row = await db.get(StorageMigration, migration_id)
    if row is None:
        return
    row.lease_expires_at = lease_until
    await db.flush()

async def mark_migration_key_done(db: AsyncSession, key: str, size: int) -> None:
    await db.execute(
        insert(MigrationDoneKey)
        .values(key=key, size=size)
        .on_conflict_do_nothing(index_elements=["key"])
    )

async def is_migration_key_done(db: AsyncSession, key: str) -> bool:
    row = await db.get(MigrationDoneKey, key)
    return row is not None

async def list_done_migration_keys(db: AsyncSession) -> list[str]:
    return list((await db.scalars(select(MigrationDoneKey.key))).all())

INSTANCE_SETTINGS_ID = 1

async def get_instance_settings(db: AsyncSession) -> InstanceSettings | None:
    return await db.get(InstanceSettings, INSTANCE_SETTINGS_ID)

async def upsert_instance_settings(db: AsyncSession, **fields) -> InstanceSettings:
    """Insert the singleton row when absent, then apply ``fields``."""
    row = await get_instance_settings(db)
    if row is None:
        row = InstanceSettings(id=INSTANCE_SETTINGS_ID)
        db.add(row)
        await db.flush()
    for key, value in fields.items():
        setattr(row, key, value)
    await db.flush()
    # ADR 0058 — settings write → kick the scheduler after commit so quiet
    # mode preserves the ~1-minute apply of ADR 0050 without a 60s poll.
    from internal.memory import wake

    wake.mark_settings_changed(db)
    return row

async def mark_instance_setup_complete(db: AsyncSession) -> InstanceSettings:
    return await upsert_instance_settings(db, setup_completed_at=datetime.now(UTC))

async def clear_migration_done_keys(db: AsyncSession) -> None:
    await db.execute(delete(MigrationDoneKey))

async def list_all_media_refs(db: AsyncSession) -> list[str]:
    """All stored preview_images.url + preview_drafts.image_url + attachment
    object keys (ADR 0025 enumerate; ADR 0047 — a local→S3 flip must carry
    scratch bytes too or every uploaded file strands behind the flip).
    OCR'd attachments also yield their ``transcript.json`` key (ADR 0048 §4 —
    the stored transcript is canonical parsed text and must migrate with the
    original bytes)."""
    from internal.media.storage import attachment_transcript_key

    images = (await db.scalars(select(PreviewImage.url).where(PreviewImage.url.is_not(None)))).all()
    drafts = (
        await db.scalars(select(PreviewDraft.image_url).where(PreviewDraft.image_url.is_not(None)))
    ).all()
    attachment_rows = (
        await db.execute(select(Attachment.id, Attachment.object_key, Attachment.doc_profile))
    ).all()
    attachments = [object_key for _id, object_key, _profile in attachment_rows]
    transcripts = [
        attachment_transcript_key(attachment_id)
        for attachment_id, _key, profile in attachment_rows
        if profile.get("ocr")
    ]
    return [u for u in (*images, *drafts, *attachments, *transcripts) if u]
