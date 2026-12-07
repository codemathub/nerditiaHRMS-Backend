from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.device_token import DeviceToken
from app.models.notification import Notification
from app.models.user import User

router = APIRouter(prefix="/notifications", tags=["Notifications"])


class DeviceTokenRegister(BaseModel):
    expo_push_token: str
    platform: Optional[str] = "mobile"


@router.get("")
async def list_notifications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(Notification)
        .where(
            Notification.to_employee_id == current_user.employee_id,
            Notification.is_dismissed == 0,
        )
        .order_by(Notification.id.desc())
        .limit(50)
    )
    return res.scalars().all()


@router.get("/unread-count")
async def unread_count(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(func.count(Notification.id)).where(
            Notification.to_employee_id == current_user.employee_id,
            Notification.is_read == 0,
            Notification.is_dismissed == 0,
        )
    )
    count = res.scalar() or 0
    return {"unread_count": count}


@router.post("/{notif_id}/read")
async def mark_notification_read(
    notif_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(Notification).where(
            Notification.id == notif_id,
            Notification.to_employee_id == current_user.employee_id,
        )
    )
    notif = res.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")

    notif.is_read = 1
    await db.commit()
    return {"message": "Notification marked as read"}


@router.post("/dismiss-all")
async def dismiss_all_notifications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await db.execute(
        update(Notification)
        .where(
            Notification.to_employee_id == current_user.employee_id,
            Notification.is_dismissed == 0,
        )
        .values(is_read=1, is_dismissed=1)
    )
    await db.commit()
    return {"message": "All notifications marked as read"}


@router.post("/{notif_id}/dismiss")
async def dismiss_notification(
    notif_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(Notification).where(
            Notification.id == notif_id,
            Notification.to_employee_id == current_user.employee_id,
        )
    )
    notif = res.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")

    notif.is_read = 1
    notif.is_dismissed = 1
    await db.commit()
    return {"message": "Notification dismissed"}


@router.post("/register-device")
async def register_device(
    payload: DeviceTokenRegister,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    token_str = payload.expo_push_token.strip()
    if not token_str:
        raise HTTPException(status_code=400, detail="Invalid push token")

    res = await db.execute(select(DeviceToken).where(DeviceToken.expo_push_token == token_str))
    existing = res.scalar_one_or_none()
    if existing:
        existing.user_id = current_user.user_id
        existing.employee_id = current_user.employee_id
        existing.platform = payload.platform
    else:
        dt = DeviceToken(
            user_id=current_user.user_id,
            employee_id=current_user.employee_id,
            expo_push_token=token_str,
            platform=payload.platform,
        )
        db.add(dt)
    await db.commit()
    return {"message": "Device token registered"}
