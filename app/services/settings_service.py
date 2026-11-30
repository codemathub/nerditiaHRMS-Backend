from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.app_setting import AppSetting


async def get_or_create_settings(db: AsyncSession) -> AppSetting:
    res = await db.execute(select(AppSetting).where(AppSetting.id == 1))
    setting = res.scalar_one_or_none()
    if not setting:
        setting = AppSetting(id=1)
        db.add(setting)
        await db.commit()
        await db.refresh(setting)
    return setting
