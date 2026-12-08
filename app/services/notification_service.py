import asyncio
import logging
from typing import Optional
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_token import DeviceToken
from app.models.notification import Notification
from app.models.user import User, UserRole
from app.services.settings_service import get_hr_permissions, get_or_create_settings
from app.services.sync_service import bump_domains

logger = logging.getLogger(__name__)


async def send_expo_push_batch(tokens: list[str], title: str, body: str, data: Optional[dict] = None) -> None:
    """Send push notifications via Expo Push API."""
    if not tokens:
        return
    notif_type = str((data or {}).get("type") or "").lower()
    is_buzzer = notif_type in ("break_ended", "break_auto_closed")
    messages = [
        {
            "to": t,
            "sound": "buzzer.wav" if is_buzzer else "default",
            "title": title,
            "body": body,
            "data": data or {},
            "priority": "high",
            "channelId": "nerditia-break-buzzer" if is_buzzer else "nerditia-alerts",
            "ttl": 86400,
            "interruptionLevel": "time-sensitive",
            "_displayInForeground": True,
        }
        for t in tokens
        if t.startswith("ExponentPushToken") or t.startswith("ExpoPushToken")
    ]
    if not messages:
        return

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post("https://exp.host/--/api/v2/push/send", json=messages)
            if resp.status_code != 200:
                logger.warning(f"Expo push notification returned {resp.status_code}: {resp.text}")
                return
            payload = resp.json()
            for ticket in payload.get("data", []):
                if isinstance(ticket, dict) and ticket.get("status") == "error":
                    logger.warning(
                        "Expo push ticket error: %s (%s)",
                        ticket.get("message"),
                        ticket.get("details"),
                    )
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
    await db.flush()
    bump_domains("notifications")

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
                    data={
                        "type": notif_type,
                        "reference_id": reference_id,
                        "notification_id": notif.id,
                    },
                )
            )
    except Exception as ex:
        logger.warning(f"Error querying device tokens: {ex}")

    return notif


async def notify_admins_and_permitted_hr(
    db: AsyncSession,
    from_employee_id: str,
    notif_type: str,
    title: str,
    message: str,
    reference_id: Optional[int] = None,
    hr_permission_key: Optional[str] = None,
    extra_recipients: Optional[list[str]] = None,
    exclude_employee_ids: Optional[set[str]] = None,
) -> list[Notification]:
    """
    Notify Master Admins (always) and HR users ONLY if Admin granted `hr_permission_key`,
    plus any explicit `extra_recipients` (e.g., assigning manager). Deduplicates recipients.
    """
    excluded = set(exclude_employee_ids) if exclude_employee_ids is not None else {from_employee_id}
    res = await db.execute(
        select(User).where(
            User.user_status == 1,
            User.user_type.in_([UserRole.MASTER_ADMIN, UserRole.HR]),
        )
    )
    admin_hr_users = res.scalars().all()

    hr_perms: dict[str, bool] = {}
    if hr_permission_key:
        app_cfg = await get_or_create_settings(db)
        hr_perms = get_hr_permissions(app_cfg, role=UserRole.HR)

    recipients: list[str] = []
    seen: set[str] = set()
    for u in admin_hr_users:
        eid = u.employee_id
        if eid in excluded or eid in seen:
            continue
        if int(u.user_type) == UserRole.HR and hr_permission_key and not hr_perms.get(hr_permission_key, False):
            continue
        seen.add(eid)
        recipients.append(eid)

    for eid in (extra_recipients or []):
        if eid and eid not in excluded and eid not in seen:
            seen.add(eid)
            recipients.append(eid)

    created: list[Notification] = []
    for target_eid in recipients:
        n = await create_notification(
            db,
            from_employee_id=from_employee_id,
            to_employee_id=target_eid,
            notif_type=notif_type,
            title=title,
            message=message,
            reference_id=reference_id,
        )
        created.append(n)
    return created
