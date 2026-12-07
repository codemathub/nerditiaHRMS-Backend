from sqlalchemy.ext.asyncio import AsyncSession
from app.models.audit_log import AuditLog
from app.models.user import User


async def log_activity(
    db: AsyncSession,
    actor: User,
    category: str,
    summary: str,
) -> None:
    """Record a plain-English activity entry for Master Admin review."""
    entry = AuditLog(
        actor_employee_id=getattr(actor, "employee_id", "SYSTEM"),
        actor_name=getattr(actor, "user_name", "System"),
        category=category,
        summary=summary,
    )
    db.add(entry)
