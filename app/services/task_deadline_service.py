import asyncio
import logging
from datetime import datetime, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.notification import Notification
from app.models.task import Task
from app.models.user import User
from app.services.attendance_service import get_local_now
from app.services.notification_service import create_notification, notify_admins_and_permitted_hr

logger = logging.getLogger(__name__)


async def send_due_today_task_notifications(db: AsyncSession) -> int:
    """
    Send one daily 'Task Deadline Today' notification (in-app + Expo push)
    to the assigned employee AND to Master Admins / permitted HR for any
    non-completed task whose due_date is today.
    """
    now = get_local_now()
    today = now.date()
    today_start = datetime.combine(today, time.min)

    res = await db.execute(
        select(Task, User.user_name)
        .outerjoin(User, User.employee_id == Task.assigned_to)
        .where(Task.due_date == today, Task.status != "completed")
    )
    rows = res.all()
    if not rows:
        return 0

    sent_count = 0
    for task, assignee_name in rows:
        emp_label = assignee_name or task.assigned_to or "Unassigned"

        # 1. Notify assigned employee once per day
        if task.assigned_to:
            existing_emp = await db.execute(
                select(Notification.id).where(
                    Notification.type == "task_due_today",
                    Notification.to_employee_id == task.assigned_to,
                    Notification.reference_id == task.task_id,
                    Notification.created_at >= today_start,
                )
            )
            if not existing_emp.scalar_one_or_none():
                await create_notification(
                    db,
                    from_employee_id="SYSTEM",
                    to_employee_id=task.assigned_to,
                    notif_type="task_due_today",
                    title="Task Deadline Today",
                    message=f"Reminder: '{task.task_title}' is due today.",
                    reference_id=task.task_id,
                )
                sent_count += 1

        # 2. Notify Master Admins & permitted HR once per day per task
        existing_admin = await db.execute(
            select(Notification.id).where(
                Notification.type == "task_due_today_admin",
                Notification.reference_id == task.task_id,
                Notification.created_at >= today_start,
            )
        )
        if not existing_admin.scalar_one_or_none():
            created = await notify_admins_and_permitted_hr(
                db,
                from_employee_id="SYSTEM",
                notif_type="task_due_today_admin",
                title="Task Deadline Today",
                message=f"{emp_label}'s task '{task.task_title}' is due today.",
                reference_id=task.task_id,
                hr_permission_key="manage_tasks",
                exclude_employee_ids=set(),
            )
            sent_count += len(created)

    if sent_count:
        await db.commit()
    return sent_count


async def run_task_deadline_loop() -> None:
    """Background loop checking task deadlines every 30 minutes."""
    await asyncio.sleep(5)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await send_due_today_task_notifications(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Task deadline reminder loop error: %s", exc)
        await asyncio.sleep(1800)
