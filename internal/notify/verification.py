"""Best-effort verification email delivery."""

import logging

from internal.auth.verification import build_verification_url
from internal.instance.config import get_snapshot
from internal.notify.smtp import send_smtp

logger = logging.getLogger(__name__)

SUBJECT = "Verify your Unhinted email"


def verification_body(*, verification_url: str) -> str:
    return (
        "Welcome to Unhinted.\n\n"
        "Confirm this email address to activate your account:\n"
        f"{verification_url}\n\n"
        "This link expires in 24 hours. If you did not create this account, "
        "you can ignore this email."
    )


async def deliver_verification_email(
    *, to_email: str, raw_token: str, next_path: str | None = None
) -> None:
    try:
        verification_url = build_verification_url(raw_token, next_path=next_path)
        snap = get_snapshot()
        backend = snap.email_backend
        body = verification_body(verification_url=verification_url)
        if backend == "console":
            logger.info("verification email console fallback to=%s url=%s", to_email, verification_url)
        elif backend == "smtp":
            await send_smtp(to_email=to_email, subject=SUBJECT, body=body)
        else:
            logger.info("verification email link fallback to=%s url=%s", to_email, verification_url)
    except Exception:
        logger.exception("verification email delivery failed for %s", to_email)
