import json
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature, user_has_hr_feature
from app.models.eod_report import EODReport
from app.models.leave_request import LeaveRequest
from app.models.petty_cash import PettyCash
from app.models.task import Task
from app.models.user import User, UserRole
from app.services.email_service import queue_email
from app.services.file_service import save_multiple_files
from app.services.notification_service import create_notification, notify_admins_and_permitted_hr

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
    if await user_has_hr_feature(db, current_user, "manage_leaves", allow_manager=True):
        lr_res = await db.execute(select(LeaveRequest).where(LeaveRequest.status == "pending"))
        pending_leaves = len(lr_res.scalars().all())
    if await user_has_hr_feature(db, current_user, "manage_petty_cash", allow_manager=True):
        pc_res = await db.execute(select(PettyCash).where(PettyCash.status == "pending"))
        pending_petty_cash = len(pc_res.scalars().all())
    if await user_has_hr_feature(db, current_user, "view_eod_reports", allow_manager=True):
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
    if not await user_has_hr_feature(db, current_user, "manage_tasks", allow_manager=True):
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
    current_user: User = Depends(require_hr_feature("manage_tasks", allow_manager=True)),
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
    current_user: User = Depends(require_hr_feature("manage_tasks", allow_manager=True)),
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
        due_txt = f" (Due: {due_date.strftime('%d %b %Y')})" if due_date else ""
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=assigned_to,
            notif_type="task_assigned",
            title="New Task Assigned",
            message=f"You have been assigned: {task.task_title}{due_txt}",
            reference_id=task.task_id,
        )
        emp_res = await db.execute(select(User).where(User.employee_id == assigned_to))
        emp = emp_res.scalar_one_or_none()
        if emp:
            due_html = f"<p><strong>Due Date:</strong> {due_date.strftime('%d %b %Y')}</p>" if due_date else ""
            queue_email(
                emp.user_email,
                f"Task Assigned: {task.task_title}",
                f"<p>Hi {emp.user_name},</p><p>You have been assigned a task: <strong>{task.task_title}</strong>.</p>{due_html}",
            )
        emp_res = await db.execute(select(User).where(User.employee_id == assigned_to))
        emp = emp_res.scalar_one_or_none()
        if emp:
            due_html = f"<p><strong>Due Date:</strong> {due_date.strftime('%d %b %Y')}</p>" if due_date else ""
            desc_html = f"<p>{task.task_description}</p>" if task.task_description else ""
            queue_email(
                emp.user_email,
                f"New Task Assigned: {task.task_title}",
                f"<p>Hi {emp.user_name},</p><p>You have been assigned a new task: <strong>{task.task_title}</strong>.</p>{due_html}{desc_html}",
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

    if not await user_has_hr_feature(db, current_user, "manage_tasks", allow_manager=True):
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
    current_user: User = Depends(require_hr_feature("manage_tasks", allow_manager=True)),
):
    res = await db.execute(select(Task).where(Task.task_id == task_id))
    task = res.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    prev_assigned_to = task.assigned_to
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

    if assigned_to and assigned_to != prev_assigned_to:
        due_txt = f" (Due: {due_date.strftime('%d %b %Y')})" if due_date else ""
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=assigned_to,
            notif_type="task_assigned",
            title="New Task Assigned",
            message=f"You have been assigned: {task.task_title}{due_txt}",
            reference_id=task.task_id,
        )
        emp_res = await db.execute(select(User).where(User.employee_id == assigned_to))
        emp = emp_res.scalar_one_or_none()
        if emp:
            due_html = f"<p><strong>Due Date:</strong> {due_date.strftime('%d %b %Y')}</p>" if due_date else ""
            queue_email(
                emp.user_email,
                f"Task Assigned: {task.task_title}",
                f"<p>Hi {emp.user_name},</p><p>You have been assigned a task: <strong>{task.task_title}</strong>.</p>{due_html}",
            )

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

    is_admin = await user_has_hr_feature(db, current_user, "manage_tasks", allow_manager=True)
    if not is_admin and task.assigned_to != current_user.employee_id:
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    if not is_admin and payload.status == "submitted" and task.status not in ("in_progress", "revision"):
        raise HTTPException(status_code=400, detail="Only in-progress or revision tasks can be submitted")

    allowed = {"assigned", "pending", "in_progress", "submitted", "completed", "revision"}
    if payload.status not in allowed:
        raise HTTPException(status_code=400, detail="Invalid task status")

    if not is_admin and payload.status not in ("pending", "in_progress", "submitted"):
        raise HTTPException(status_code=403, detail="Employees can only set pending, in_progress, or submitted")

    task.status = payload.status

    extra = []
    if task.assigned_by:
        assigner_res = await db.execute(select(User.employee_id).where(User.user_id == task.assigned_by))
        assigner_eid = assigner_res.scalar_one_or_none()
        if assigner_eid:
            extra.append(assigner_eid)

    if task.assigned_to and task.assigned_to != current_user.employee_id:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=task.assigned_to,
            notif_type="task_status_updated",
            title=f"Task Marked {payload.status.replace('_', ' ').title()}",
            message=f"{current_user.user_name} updated '{task.task_title}' to {payload.status.replace('_', ' ')}.",
            reference_id=task.task_id,
        )

    await notify_admins_and_permitted_hr(
        db,
        from_employee_id=current_user.employee_id,
        notif_type="task_completed" if payload.status == "completed" else "task_status_updated",
        title=f"Task {payload.status.replace('_', ' ').title()}",
        message=f"{current_user.user_name} updated task #{task.task_id} ({task.task_title}) to {payload.status.replace('_', ' ')}.",
        reference_id=task.task_id,
        hr_permission_key="manage_tasks",
        extra_recipients=extra,
    )

    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)


@router.patch("/{task_id}/revision")
async def mark_task_revision(
    task_id: int,
    revision_note: str = Form(...),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_tasks", allow_manager=True)),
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


@router.post("/{task_id}/submit")
async def submit_task_with_proof(
    task_id: int,
    submission_note: Optional[str] = Form(default=None),
    proof_link: Optional[str] = Form(default=None),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(select(Task).where(Task.task_id == task_id))
    task = res.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    is_admin = await user_has_hr_feature(db, current_user, "manage_tasks", allow_manager=True)
    if not is_admin and task.assigned_to != current_user.employee_id:
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    if not is_admin and payload.status == "submitted" and task.status not in ("in_progress", "revision"):
        raise HTTPException(status_code=400, detail="Only in-progress or revision tasks can be submitted")

    new_docs = await save_multiple_files(files, "documents")
    existing_docs = _parse_docs(task.documents)
    if proof_link and proof_link.strip():
        existing_docs.append(proof_link.strip())
    if new_docs:
        existing_docs.extend(new_docs)

    task.documents = json.dumps(existing_docs) if existing_docs else None
    if submission_note and submission_note.strip():
        append_str = f"\n\n[Submission Note by {current_user.user_name}]: {submission_note.strip()}"
        task.task_description = (task.task_description or "") + append_str

    task.status = "submitted"

    # Notify assigner + Master Admin + HR permitted for manage_tasks
    extra = []
    if task.assigned_by:
        assigner_res = await db.execute(select(User.employee_id).where(User.user_id == task.assigned_by))
        assigner_eid = assigner_res.scalar_one_or_none()
        if assigner_eid:
            extra.append(assigner_eid)

    await notify_admins_and_permitted_hr(
        db,
        from_employee_id=current_user.employee_id,
        notif_type="task_submitted",
        title="Task Submitted for Review",
        message=f"{current_user.user_name} has submitted task #{task.task_id}: {task.task_title}",
        reference_id=task.task_id,
        hr_permission_key="manage_tasks",
        extra_recipients=extra,
    )

    await db.commit()
    await db.refresh(task)
    return _serialize_task(task)
