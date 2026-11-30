import asyncio
import logging
from typing import Optional
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_token import DeviceToken
from app.models.notification import Notification

logger = logging.getLogger(__name__)


async def send_expo_push_batch(tokens: list[str], title: str, body: str, data: Optional[dict] = None) -> None:
    """Send push notifications via Expo Push API."""
    if not tokens:
        return
    messages = [
        {
            "to": t,
            "sound": "default",
            "title": title,
            "body": body,
            "data": data or {},
            "priority": "high",
            "channelId": "nerditia-alerts",
        }
        for t in tokens
        if t.startswith("ExponentPushToken") or t.startswith("ExpoPushToken")
    ]
    if not messages:
        return

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post("https://exp.host/--/api/v2/push/send", json=messages)
            if resp.status_code != 200:
                logger.warning(f"Expo push notification returned {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.warning(f"Failed to deliver Expo push notification: {e}")


async def create_notification(
    db: AsyncSession,
    from_employee_id: str,
    to_employee_id: str,
    notif_type: str,
    title: str,
    message: str,
    reference_id: Optional[int] = None,
) -> Notification:
    notif = Notification(
        from_employee_id=from_employee_id,
        to_employee_id=to_employee_id,
        type=notif_type,
        title=title,
        message=message,
        reference_id=reference_id,
        is_read=0,
        is_dismissed=0,
    )
    db.add(notif)

    # Deliver push notification to registered devices in background
    try:
        res = await db.execute(
            select(DeviceToken.expo_push_token).where(DeviceToken.employee_id == to_employee_id)
        )
        tokens = res.scalars().all()
        if tokens:
            asyncio.create_task(
                send_expo_push_batch(
                    tokens=list(tokens),
                    title=title,
                    body=message,
                    data={"type": notif_type, "reference_id": reference_id},
                )
            )
    except Exception as ex:
        logger.warning(f"Error querying device tokens: {ex}")

    return notif
