import json
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.eod_report import EODReport
from app.models.leave_request import LeaveRequest
from app.models.petty_cash import PettyCash
from app.models.task import Task
from app.models.user import User, UserRole
from app.services.email_service import send_email
from app.services.file_service import save_multiple_files
from app.services.notification_service import create_notification

router = APIRouter(prefix="/tasks", tags=["Tasks"])


@router.get("/dashboard-summary")
async def dashboard_summary(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Unified summary counts for the Dashboard cards."""
    today = date.today()
    eod_today_res = await db.execute(
        select(EODReport).where(
            EODReport.employee_id == current_user.employee_id,
            EODReport.report_date == today,
        )
    )
    my_eod_submitted = eod_today_res.scalar_one_or_none() is not None

    pending_leaves = 0
    pending_petty_cash = 0
    today_eods_count = 0
    if current_user.user_type in (UserRole.MASTER_ADMIN, UserRole.HR, UserRole.MANAGER):
        lr_res = await db.execute(select(LeaveRequest).where(LeaveRequest.status == "pending"))
        pending_leaves = len(lr_res.scalars().all())
        pc_res = await db.execute(select(PettyCash).where(PettyCash.status == "pending"))
        pending_petty_cash = len(pc_res.scalars().all())
        eod_all_res = await db.execute(select(EODReport).where(EODReport.report_date == today))
        today_eods_count = len(eod_all_res.scalars().all())

    return {
        "my_eod_submitted_today": my_eod_submitted,
        "pending_leaves_count": pending_leaves,
        "pending_petty_cash_count": pending_petty_cash,
        "today_eods_count": today_eods_count,
    }


class TaskStatusUpdate(BaseModel):
    status: str


def _parse_docs(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    except Exception:
        pass
    return [x.strip() for x in raw.split(",") if x.strip()]


def _serialize_task(t: Task, assignee_name: Optional[str] = None, assigner_name: Optional[str] = None) -> dict:
    return {
        "task_id": t.task_id,
        "task_title": t.task_title,
        "task_description": t.task_description,
        "assigned_to": t.assigned_to,
        "assigned_to_name": assignee_name,
        "assigned_by": t.assigned_by,
        "assigned_by_name": assigner_name,
        "due_date": t.due_date,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "documents": _parse_docs(t.documents),
        "status": t.status,
        "revision_documents": _parse_docs(t.revision_documents),
        "revision_note": t.revision_note,
    }


@router.get("/dashboard-stats")
async def task_dashboard_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Task)
    if current_user.user_type not in (UserRole.MASTER_ADMIN, UserRole.MANAGER):
        stmt = stmt.where(Task.assigned_to == current_user.employee_id)
    res = await db.execute(stmt)
    tasks = res.scalars().all()
    counts = {
        "total": len(tasks),
        "assigned": 0,
        "pending": 0,
        "in_progress": 0,
        "submitted": 0,
        "completed": 0,
        "revision": 0,
    }
    for t in tasks:
        if t.status in counts:
            counts[t.status] += 1
    return counts


@router.get("/my")
async def my_tasks(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Task).where(Task.assigned_to == current_user.employee_id)
    if status_filter:
        stmt = stmt.where(Task.status == status_filter)
    res = await db.execute(stmt.order_by(Task.task_id.desc()))
    return [_serialize_task(t, assignee_name=current_user.user_name) for t in res.scalars().all()]


@router.get("")
async def list_tasks(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    assigned_to: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    stmt = select(Task, User.user_name).outerjoin(User, User.employee_id == Task.assigned_to)
    if status_filter:
        stmt = stmt.where(Task.status == status_filter)
    if assigned_to:
        stmt = stmt.where(Task.assigned_to == assigned_to)
    res = await db.execute(stmt.order_by(Task.task_id.desc()))
    return [_serialize_task(t, assignee_name=uname) for t, uname in res.all()]


@router.post("", status_code=201)
async def create_task(
    task_title: str = Form(...),
    task_description: Optional[str] = Form(default=None),
    assigned_to: Optional[str] = Form(default=None),
    due_date: Optional[date] = Form(default=None),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    saved_docs = await save_multiple_files(files, "documents")
    task = Task(
        task_title=task_title.strip(),
        task_description=task_description,
        assigned_to=assigned_to,
        assigned_by=current_user.user_id,
        due_date=due_date,
        documents=json.dumps(saved_docs) if saved_docs else None,
        status="assigned",
    )
    db.add(task)
    await db.flush()

    if assigned_to:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=assigned_to,
            notif_type="task_assigned",
            title="New Task Assigned",
            message=f"You have been assigned: {task.task_title}",
            reference_id=task.task_id,
        )
        emp_res = await db.execute(select(User).where(User.employee_id == assigned_to))
        emp = emp_res.scalar_one_or_none()
        if emp:
            await send_email(
                emp.user_email,
                f"New Task Assigned: {task.task_title}",
                f"<p>Hi {emp.user_name},</p><p>You have been assigned a new task: <strong>{task.task_title}</strong>.</p>",
            )

    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)


@router.get("/{task_id}")
async def get_task(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(Task, User.user_name)
        .outerjoin(User, User.employee_id == Task.assigned_to)
        .where(Task.task_id == task_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    task, uname = row

    if current_user.user_type not in (UserRole.MASTER_ADMIN, UserRole.MANAGER):
        if task.assigned_to != current_user.employee_id:
            raise HTTPException(status_code=403, detail="Insufficient permissions")

    return _serialize_task(task, assignee_name=uname)


@router.put("/{task_id}")
async def update_task(
    task_id: int,
    task_title: str = Form(...),
    task_description: Optional[str] = Form(default=None),
    assigned_to: Optional[str] = Form(default=None),
    due_date: Optional[date] = Form(default=None),
    status: Optional[str] = Form(default=None),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    res = await db.execute(select(Task).where(Task.task_id == task_id))
    task = res.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    task.task_title = task_title.strip()
    task.task_description = task_description
    task.assigned_to = assigned_to
    task.due_date = due_date
    if status:
        task.status = status

    new_docs = await save_multiple_files(files, "documents")
    if new_docs:
        existing = _parse_docs(task.documents)
        task.documents = json.dumps(existing + new_docs)

    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)


@router.patch("/{task_id}/status")
async def update_task_status(
    task_id: int,
    payload: TaskStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(select(Task).where(Task.task_id == task_id))
    task = res.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    is_admin = current_user.user_type in (UserRole.MASTER_ADMIN, UserRole.MANAGER)
    if not is_admin and task.assigned_to != current_user.employee_id:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    allowed = {"assigned", "pending", "in_progress", "submitted", "completed", "revision"}
    if payload.status not in allowed:
        raise HTTPException(status_code=400, detail="Invalid task status")

    if not is_admin and payload.status not in ("pending", "in_progress", "submitted"):
        raise HTTPException(status_code=403, detail="Employees can only set pending, in_progress, or submitted")

    task.status = payload.status
    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)


@router.patch("/{task_id}/revision")
async def mark_task_revision(
    task_id: int,
    revision_note: str = Form(...),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    res = await db.execute(select(Task).where(Task.task_id == task_id))
    task = res.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    rev_docs = await save_multiple_files(files, "revision/files")
    existing = _parse_docs(task.revision_documents)
    task.revision_documents = json.dumps(existing + rev_docs) if (existing or rev_docs) else None
    task.revision_note = revision_note.strip()
    task.status = "revision"

    if task.assigned_to:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=task.assigned_to,
            notif_type="task_revision",
            title="Task Revision Requested",
            message=f"Revision requested on '{task.task_title}': {revision_note[:100]}",
            reference_id=task.task_id,
        )

    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)
