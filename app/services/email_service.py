import asyncio
import logging
from typing import Optional
import httpx
from app.config import settings

logger = logging.getLogger(__name__)


async def send_email(to_email: Optional[str], subject: str, html_body: str) -> bool:
    """Send transactional email via Resend REST API (https://api.resend.com/emails)."""
    if not to_email or not settings.RESEND_API_KEY or settings.RESEND_API_KEY.startswith("re_test_placeholder"):
        logger.info("Resend test/unconfigured mode — skipped email to %s (%s)", to_email, subject)
        return False

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": settings.RESEND_FROM_EMAIL,
                    "to": [to_email],
                    "subject": subject,
                    "html": html_body,
                },
            )
            if resp.status_code in (200, 201):
                return True
            logger.warning("Resend API returned %s: %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.warning("Resend email error: %s", exc)
    return False


def queue_email(to_email: Optional[str], subject: str, html_body: str) -> None:
    """Fire-and-forget email dispatch so API responses never block on Resend."""
    if not to_email or not settings.RESEND_API_KEY or settings.RESEND_API_KEY.startswith("re_test_placeholder"):
        return
    try:
        asyncio.create_task(send_email(to_email, subject, html_body))
    except RuntimeError:
        pass
