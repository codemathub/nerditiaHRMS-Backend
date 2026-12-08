import calendar
import re
from datetime import date, datetime
from typing import List, Optional
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature
from app.models.holiday import Holiday
from app.models.user import User
from app.schemas.leave import HolidayCreate, HolidayOut
from app.services.notification_service import create_notification

router = APIRouter(prefix="/holidays", tags=["Holidays"])


@router.get("", response_model=List[HolidayOut])
async def list_holidays(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    year: Optional[int] = Query(default=None),
    type: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Holiday)
    if type:
        stmt = stmt.where(Holiday.type == type)
    if month:
        y, m = map(int, month.split("-"))
        last_day = calendar.monthrange(y, m)[1]
        stmt = stmt.where(and_(Holiday.holiday_date >= date(y, m, 1), Holiday.holiday_date <= date(y, m, last_day)))
    elif year:
        stmt = stmt.where(and_(Holiday.holiday_date >= date(year, 1, 1), Holiday.holiday_date <= date(year, 12, 31)))

    res = await db.execute(stmt.order_by(Holiday.holiday_date.asc()))
    return [HolidayOut.model_validate(h) for h in res.scalars().all()]


@router.post("", response_model=HolidayOut, status_code=201)
async def create_holiday(
    payload: HolidayCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    hol = Holiday(holiday_date=payload.holiday_date, title=payload.title.strip(), type=payload.type)
    db.add(hol)
    await db.flush()
    users_res = await db.execute(select(User).where(User.user_status == 1))
    for u in users_res.scalars().all():
        if u.employee_id and u.employee_id != current_user.employee_id:
            await create_notification(
                db,
                from_employee_id=current_user.employee_id,
                to_employee_id=u.employee_id,
                notif_type="holiday_added",
                title="New Holiday Added",
                message=f"{hol.title} on {hol.holiday_date.strftime('%d %b %Y')}.",
                reference_id=hol.id,
            )
    await db.commit()
    await db.refresh(hol)
    return HolidayOut.model_validate(hol)


@router.delete("/{holiday_id}")
async def delete_holiday(
    holiday_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    res = await db.execute(select(Holiday).where(Holiday.id == holiday_id))
    hol = res.scalar_one_or_none()
    if not hol:
        raise HTTPException(status_code=404, detail="Holiday not found")
    await db.delete(hol)
    await db.commit()
    return {"message": "Holiday deleted"}


@router.post("/import-public")
async def import_public_holidays(
    year: int = Query(default_factory=lambda: date.today().year),
    country_code: str = Query(default="IN"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    """Fetch public holidays (Nager.Date API with Google Indian Holidays ICS fallback for IN)."""
    cc = country_code.upper()
    parsed_holidays: list[tuple[date, str]] = []
    source = "Nager.Date"

    url = f"https://date.nager.at/api/v3/PublicHolidays/{year}/{cc}"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                for item in resp.json():
                    h_date = datetime.strptime(item["date"], "%Y-%m-%d").date()
                    title = (item.get("localName") or item.get("name") or "Public Holiday")[:255]
                    parsed_holidays.append((h_date, title))
            elif resp.status_code == 204 and cc == "IN":
                source = "Google Indian Holidays Calendar"
                ics_url = "https://calendar.google.com/calendar/ical/en.indian%23holiday%40group.v.calendar.google.com/public/basic.ics"
                ics_resp = await client.get(ics_url)
                if ics_resp.status_code != 200:
                    raise HTTPException(status_code=502, detail="Failed to fetch Indian public holidays")
                for block in ics_resp.text.split("BEGIN:VEVENT")[1:]:
                    dm = re.search(r"DTSTART(?:;VALUE=DATE)?:(\d{8})", block)
                    sm = re.search(r"SUMMARY:([^\r\n]+)", block)
                    if dm and sm:
                        d = datetime.strptime(dm.group(1), "%Y%m%d").date()
                        if d.year == year:
                            title = sm.group(1).replace("\\,", ",").strip()[:255]
                            parsed_holidays.append((d, title))
            else:
                raise HTTPException(
                    status_code=400 if resp.status_code == 204 else 502,
                    detail=f"Public holiday API returned HTTP {resp.status_code} for {cc}",
                )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to reach Holiday API: {exc}")

    existing_res = await db.execute(
        select(Holiday.holiday_date).where(
            and_(Holiday.holiday_date >= date(year, 1, 1), Holiday.holiday_date <= date(year, 12, 31))
        )
    )
    existing_dates = {r[0] for r in existing_res.all()}

    added = 0
    for h_date, title in parsed_holidays:
        if h_date in existing_dates:
            continue
        db.add(Holiday(holiday_date=h_date, title=title, type="festival"))
        existing_dates.add(h_date)
        added += 1

    await db.commit()
    return {"year": year, "country": cc, "source": source, "fetched": len(parsed_holidays), "added": added}
