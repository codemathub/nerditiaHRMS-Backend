from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_role
from app.models.audit_log import AuditLog
from app.models.user import User, UserRole

router = APIRouter(prefix="/admin/audit-logs", tags=["Audit Logs"])


@router.get("")
async def list_audit_logs(
    category: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    """Master-Admin-only plain-English activity log."""
    stmt = select(AuditLog).order_by(desc(AuditLog.id)).limit(limit)
    if category and category != "all":
        stmt = stmt.where(AuditLog.category == category)
    if search and search.strip():
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            AuditLog.summary.ilike(like) | AuditLog.actor_name.ilike(like)
        )
    res = await db.execute(stmt)
    rows = res.scalars().all()
    return [
        {
            "id": r.id,
            "actor_employee_id": r.actor_employee_id,
            "actor_name": r.actor_name,
            "category": r.category,
            "summary": r.summary,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
