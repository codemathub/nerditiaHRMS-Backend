from datetime import date
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.eod_report import EODReport
from app.models.user import User, UserRole

router = APIRouter(prefix="/eod", tags=["EOD Reports"])


class EODSubmitRequest(BaseModel):
    work_done: str
    report_date: Optional[date] = None


@router.post("", status_code=201)
async def submit_eod(
    payload: EODSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    r_date = payload.report_date or date.today()
    res = await db.execute(
        select(EODReport).where(
            EODReport.employee_id == current_user.employee_id,
            EODReport.report_date == r_date,
        )
    )
    eod = res.scalar_one_or_none()
    if eod:
        eod.work_done = payload.work_done.strip()
    else:
        eod = EODReport(
            employee_id=current_user.employee_id,
            report_date=r_date,
            work_done=payload.work_done.strip(),
        )
        db.add(eod)

    await db.commit()
    await db.refresh(eod)
    return {
        "id": eod.id,
        "employee_id": eod.employee_id,
        "report_date": eod.report_date,
        "work_done": eod.work_done,
        "created_at": eod.created_at,
    }


@router.get("/my")
async def my_eod_reports(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(EODReport)
        .where(EODReport.employee_id == current_user.employee_id)
        .order_by(EODReport.report_date.desc())
    )
    return res.scalars().all()


@router.get("/all")
async def all_eod_reports(
    employee_id: Optional[str] = Query(default=None),
    report_date: Optional[date] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR, UserRole.MANAGER)),
):
    stmt = select(EODReport, User.user_name, User.designation).join(
        User, User.employee_id == EODReport.employee_id
    )
    if employee_id:
        stmt = stmt.where(EODReport.employee_id == employee_id)
    if report_date:
        stmt = stmt.where(EODReport.report_date == report_date)

    res = await db.execute(stmt.order_by(EODReport.report_date.desc(), EODReport.id.desc()))
    return [
        {
            "id": e.id,
            "employee_id": e.employee_id,
            "user_name": uname,
            "designation": desig,
            "report_date": e.report_date,
            "work_done": e.work_done,
            "created_at": e.created_at,
        }
        for e, uname, desig in res.all()
    ]


@router.get("/{eod_id}")
async def get_eod(
    eod_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(EODReport, User.user_name)
        .join(User, User.employee_id == EODReport.employee_id)
        .where(EODReport.id == eod_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="EOD report not found")
    eod, uname = row

    if eod.employee_id != current_user.employee_id and current_user.user_type not in (
        UserRole.MASTER_ADMIN,
        UserRole.HR,
        UserRole.MANAGER,
    ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    return {
        "id": eod.id,
        "employee_id": eod.employee_id,
        "user_name": uname,
        "report_date": eod.report_date,
        "work_done": eod.work_done,
        "created_at": eod.created_at,
    }
