"""Org invite email delivery — pluggable backends (link / smtp / console)."""

from __future__ import annotations

import logging

from internal.instance.config import get_snapshot
from internal.notify.smtp import send_smtp

logger = logging.getLogger(__name__)


async def send_invite_email(
    *,
    to_email: str,
    invite_url: str,
    organization_name: str,
) -> None:
    """Best-effort invite delivery; failures are logged and never block the API."""
    snap = get_snapshot()
    backend = snap.email_backend
    subject = f"Join {organization_name} on Unhinted"
    body = (
        f"You have been invited to join {organization_name}.\n\n"
        f"Open this link to accept (register or log in with {to_email} first):\n"
        f"{invite_url}\n"
    )

    try:
        if backend == "console":
            logger.info(
                "invite email to=%s org=%s url=%s\n%s",
                to_email,
                organization_name,
                invite_url,
                body,
            )
        elif backend == "smtp":
            await send_smtp(to_email=to_email, subject=subject, body=body)
        # link: UI copies invite_url; no outbound email
    except Exception:
        logger.exception("invite email delivery failed for %s", to_email)
