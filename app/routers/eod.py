from datetime import date
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature, user_has_hr_feature
from app.models.eod_report import EODReport
from app.models.user import User, UserRole
from app.services.file_service import save_upload_file
from app.services.notification_service import notify_admins_and_permitted_hr

router = APIRouter(prefix="/eod", tags=["EOD Reports"])


class EODSubmitRequest(BaseModel):
    work_done: Optional[str] = None
    report_date: Optional[date] = None
    task_details: Optional[str] = None
    challenges: Optional[str] = None
    worked_hours: Optional[float] = None
    attachment_url: Optional[str] = None


class EODUpdateRequest(BaseModel):
    work_done: str
    attachment_url: Optional[str] = None


@router.post("/upload-attachment")
async def upload_eod_attachment(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Allow uploading validated image, PDF, or document proof with EOD report."""
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    rel_path = await save_upload_file(file, "eod")
    return {"url": f"/uploads/{rel_path}", "filename": file.filename}


@router.post("", status_code=201)
async def submit_eod(
    payload: EODSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    content = (payload.work_done or payload.task_details or "").strip()
    if payload.challenges and payload.challenges.strip():
        content += f"\n\n[Blockers / Challenges]: {payload.challenges.strip()}"
    if payload.worked_hours:
        content += f"\n[Worked Hours]: {payload.worked_hours}h"

    if not content.strip():
        raise HTTPException(status_code=400, detail="EOD work details are required")

    r_date = payload.report_date or date.today()
    res = await db.execute(
        select(EODReport).where(
            EODReport.employee_id == current_user.employee_id,
            EODReport.report_date == r_date,
        )
    )
    eod = res.scalar_one_or_none()
    if eod:
        eod.work_done = content
        if payload.attachment_url:
            eod.attachment_url = payload.attachment_url
    else:
        eod = EODReport(
            employee_id=current_user.employee_id,
            report_date=r_date,
            work_done=content,
            attachment_url=payload.attachment_url,
        )
        db.add(eod)

    await db.flush()
    await notify_admins_and_permitted_hr(
        db,
        from_employee_id=current_user.employee_id,
        notif_type="eod_submitted",
        title="EOD Report Submitted",
        message=f"{current_user.user_name} submitted EOD report for {r_date}.",
        reference_id=eod.id,
        hr_permission_key="view_eod_reports",
    )

    await db.commit()
    await db.refresh(eod)
    return {
        "id": eod.id,
        "employee_id": eod.employee_id,
        "report_date": eod.report_date,
        "work_done": eod.work_done,
        "attachment_url": eod.attachment_url,
        "created_at": eod.created_at,
    }


@router.put("/{eod_id}")
async def update_eod_report(
    eod_id: int,
    payload: EODUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(select(EODReport).where(EODReport.id == eod_id))
    eod = res.scalar_one_or_none()
    if not eod:
        raise HTTPException(status_code=404, detail="EOD report not found")
    if eod.employee_id != current_user.employee_id:
        raise HTTPException(status_code=403, detail="You can only edit your own EOD reports")
    if eod.report_date != date.today():
        raise HTTPException(status_code=400, detail="Only today's EOD report can be edited")
    cleaned = (payload.work_done or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="EOD work details are required")

    eod.work_done = cleaned
    if payload.attachment_url is not None:
        eod.attachment_url = payload.attachment_url.strip() or None
    await db.commit()
    await db.refresh(eod)
    return {
        "id": eod.id,
        "employee_id": eod.employee_id,
        "report_date": eod.report_date,
        "work_done": eod.work_done,
        "attachment_url": eod.attachment_url,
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
    return [
        {
            "id": e.id,
            "employee_id": e.employee_id,
            "report_date": e.report_date,
            "work_done": e.work_done,
            "attachment_url": e.attachment_url,
            "created_at": e.created_at,
        }
        for e in res.scalars().all()
    ]


@router.get("/all")
async def all_eod_reports(
    employee_id: Optional[str] = Query(default=None),
    report_date: Optional[date] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("view_eod_reports", allow_manager=True)),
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
            "attachment_url": e.attachment_url,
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

    if eod.employee_id != current_user.employee_id and not await user_has_hr_feature(
        db, current_user, "view_eod_reports", allow_manager=True
    ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    return {
        "id": eod.id,
        "employee_id": eod.employee_id,
        "user_name": uname,
        "report_date": eod.report_date,
        "work_done": eod.work_done,
        "attachment_url": eod.attachment_url,
        "created_at": eod.created_at,
    }
