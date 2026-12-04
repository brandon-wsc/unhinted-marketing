"""On-prem first-run setup + instance settings (ADR 0026).

`POST /api/setup` claims the first user (platform SUPERADMIN + org owner) and
seals the deployment by stamping `instance_settings.setup_completed_at`. The
row is locked `FOR UPDATE` so a concurrent second claim loses cleanly.
`GET/PUT /api/instance/settings` is the platform-gated post-setup edit path.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cmd.api.routes.auth import _token_response
from internal.auth.rate_limit import enforce_auth_rate_limit
from internal.auth.roles import PlatformLevel, require_platform_level
from internal.auth.service import AuthError, get_user_with_memberships, register_user
from internal.config import settings
from internal.instance.config import load_snapshot
from internal.llm.keys import ByokEncryptionError, encrypt_key, mask_key
from internal.memory import repos
from internal.memory.database import get_db
from internal.memory.models import InstanceSettings, User
from schemas.auth import TokenResponse
from schemas.setup import (
    InstanceSettingsResponse,
    InstanceSettingsUpdate,
    SetupEmailConfig,
    SetupRequest,
    SetupStatusResponse,
)

router = APIRouter(tags=["setup"])

AdminRead = Annotated[User, Depends(require_platform_level(PlatformLevel.ADMIN))]
SuperAdmin = Annotated[User, Depends(require_platform_level(PlatformLevel.SUPERADMIN))]


async def _setup_pending(db: AsyncSession) -> bool:
    row = await repos.get_instance_settings(db)
    return row is None or row.setup_completed_at is None


def _settings_out(row: InstanceSettings | None) -> InstanceSettingsResponse:
    from internal.auth.meta_oauth import meta_platform_callback_urls, oauth_callback_url

    callback_url = oauth_callback_url()
    platform_urls = meta_platform_callback_urls()
    if row is None:
        return InstanceSettingsResponse(
            web_base_url="",
            email_backend="link",
            email_from="",
            smtp_host="",
            smtp_port=587,
            smtp_user="",
            smtp_password_last4=None,
            smtp_tls=True,
            meta_app_id="",
            meta_app_secret_last4=None,
            meta_oauth_mode="byo",
            meta_oauth_callback_url=callback_url,
            meta_oauth_deauthorize_url=platform_urls["deauthorize_url"],
            meta_oauth_data_deletion_url=platform_urls["data_deletion_url"],
            meta_oauth_relay_url="",
            meta_oauth_instance_id="",
            meta_oauth_relay_secret_last4=None,
            scheduler_hot_search_interval_minutes=settings.scheduler_hot_search_interval_minutes,
            scheduler_questions_interval_hours=settings.scheduler_questions_interval_hours,
            news_promote_window_hours=settings.news_promote_window_hours,
            news_promote_trends_rank_max=settings.news_promote_trends_rank_max,
            scheduler_hot_search_enabled=settings.scheduler_hot_search_enabled,
            setup_completed=False,
        )
    return InstanceSettingsResponse(
        web_base_url=row.web_base_url or "",
        email_backend=row.email_backend,
        email_from=row.email_from or "",
        smtp_host=row.smtp_host or "",
        smtp_port=row.smtp_port or 587,
        smtp_user=row.smtp_user or "",
        smtp_password_last4=row.smtp_password_last4,
        smtp_tls=row.smtp_tls,
        meta_app_id=row.meta_app_id or "",
        meta_app_secret_last4=row.meta_app_secret_last4,
        meta_oauth_mode=row.meta_oauth_mode,
        meta_oauth_callback_url=callback_url,
        meta_oauth_deauthorize_url=platform_urls["deauthorize_url"],
        meta_oauth_data_deletion_url=platform_urls["data_deletion_url"],
        meta_oauth_relay_url=row.meta_oauth_relay_url or "",
        meta_oauth_instance_id=row.meta_oauth_instance_id or "",
        meta_oauth_relay_secret_last4=row.meta_oauth_relay_secret_last4,
        # ADR 0050 — NULL means "follow env"; the response reports the effective value.
        scheduler_hot_search_interval_minutes=(
            row.scheduler_hot_search_interval_minutes
            or settings.scheduler_hot_search_interval_minutes
        ),
        scheduler_questions_interval_hours=(
            row.scheduler_questions_interval_hours
            or settings.scheduler_questions_interval_hours
        ),
        news_promote_window_hours=(
            row.news_promote_window_hours or settings.news_promote_window_hours
        ),
        news_promote_trends_rank_max=(
            row.news_promote_trends_rank_max or settings.news_promote_trends_rank_max
        ),
        scheduler_hot_search_enabled=(
            settings.scheduler_hot_search_enabled
            if row.scheduler_hot_search_enabled is None
            else row.scheduler_hot_search_enabled
        ),
        setup_completed=row.setup_completed_at is not None,
    )


def _email_fields(email: SetupEmailConfig) -> dict:
    fields: dict = {
        "email_backend": email.backend,
        "email_from": email.email_from or None,
        "smtp_host": email.smtp_host or None,
        "smtp_port": email.smtp_port,
        "smtp_user": email.smtp_user or None,
        "smtp_tls": email.smtp_tls,
    }
    if email.smtp_password:
        try:
            fields["smtp_password_encrypted"] = encrypt_key(email.smtp_password)
            fields["smtp_password_last4"] = mask_key(email.smtp_password)
        except ByokEncryptionError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
    return fields


@router.get("/setup/status", response_model=SetupStatusResponse)
async def setup_status(db: Annotated[AsyncSession, Depends(get_db)]) -> SetupStatusResponse:
    snap = await load_snapshot(db)
    pending = await _setup_pending(db)
    return SetupStatusResponse(
        deployment_mode=settings.deployment_mode,
        setup_required=settings.deployment_mode == "onprem" and pending,
        web_base_url=snap.web_base_url,
    )


@router.post("/setup", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def run_setup(
    body: SetupRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    if settings.deployment_mode != "onprem":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    await enforce_auth_rate_limit(request, bucket="register")

    # Row lock serializes first-user claims; a missing row is claimed by insert.
    row = await db.scalar(
        select(InstanceSettings).where(InstanceSettings.id == 1).with_for_update()
    )
    if row is not None and row.setup_completed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Setup already completed"
        )

    fields: dict = {"setup_completed_at": datetime.now(UTC)}
    if body.web_base_url:
        fields["web_base_url"] = body.web_base_url
    if body.email_config is not None:
        fields.update(_email_fields(body.email_config))
    try:
        await repos.upsert_instance_settings(db, **fields)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Setup already completed"
        ) from exc

    try:
        user, access, refresh = await register_user(
            db,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
            organization_name=body.organization_name,
            platform_level=int(PlatformLevel.SUPERADMIN),
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    await load_snapshot(db)

    user = await get_user_with_memberships(db, user.id)
    assert user is not None
    return _token_response(user, access, refresh, response)


@router.get("/instance/settings", response_model=InstanceSettingsResponse)
async def get_instance_settings(
    _admin: AdminRead,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InstanceSettingsResponse:
    return _settings_out(await repos.get_instance_settings(db))


def _meta_app_id_fields(body: InstanceSettingsUpdate, row: InstanceSettings | None) -> dict:
    if body.meta_app_id is None:
        return {}
    # "" clears; the stored secret only survives an unchanged app id.
    new_app_id = body.meta_app_id.strip()
    fields: dict = {"meta_app_id": new_app_id}
    current_app_id = (row.meta_app_id or "") if row is not None else ""
    if new_app_id != current_app_id:
        fields["meta_app_secret_encrypted"] = None
        fields["meta_app_secret_last4"] = None
    return fields


def _secret_fields(raw: str | None, encrypted_key: str, last4_key: str) -> dict:
    if not raw:
        return {}
    try:
        return {
            encrypted_key: encrypt_key(raw),
            last4_key: mask_key(raw),
        }
    except ByokEncryptionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


def _schedule_fields(body: InstanceSettingsUpdate) -> dict:
    # ADR 0050 — ingest schedule knobs.
    fields: dict = {}
    if body.scheduler_hot_search_interval_minutes is not None:
        fields["scheduler_hot_search_interval_minutes"] = (
            body.scheduler_hot_search_interval_minutes
        )
    if body.scheduler_questions_interval_hours is not None:
        fields["scheduler_questions_interval_hours"] = (
            body.scheduler_questions_interval_hours
        )
    if body.news_promote_window_hours is not None:
        fields["news_promote_window_hours"] = body.news_promote_window_hours
    if body.news_promote_trends_rank_max is not None:
        fields["news_promote_trends_rank_max"] = body.news_promote_trends_rank_max
    if body.scheduler_hot_search_enabled is not None:
        fields["scheduler_hot_search_enabled"] = body.scheduler_hot_search_enabled
    return fields


@router.put("/instance/settings", response_model=InstanceSettingsResponse)
async def put_instance_settings(
    body: InstanceSettingsUpdate,
    _super: SuperAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InstanceSettingsResponse:
    row = await repos.get_instance_settings(db)
    fields: dict = {}
    if body.web_base_url is not None:
        fields["web_base_url"] = body.web_base_url
    if body.email_config is not None:
        fields.update(_email_fields(body.email_config))
    fields.update(_meta_app_id_fields(body, row))
    fields.update(
        _secret_fields(
            body.meta_app_secret,
            "meta_app_secret_encrypted",
            "meta_app_secret_last4",
        )
    )
    if body.meta_oauth_mode is not None:
        fields["meta_oauth_mode"] = body.meta_oauth_mode
    # ADR 0034 — the secret the relay issued at registration; rotates only
    # on a non-empty value (same rule as meta_app_secret).
    fields.update(
        _secret_fields(
            body.meta_oauth_relay_secret,
            "meta_oauth_relay_secret_encrypted",
            "meta_oauth_relay_secret_last4",
        )
    )
    fields.update(_schedule_fields(body))
    if fields:
        row = await repos.upsert_instance_settings(db, **fields)
    await db.commit()
    await load_snapshot(db)
    return _settings_out(row)
