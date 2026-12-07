from datetime import datetime
from typing import Optional
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class LeaveMessage(Base):
    __tablename__ = "leave_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    leave_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("leave_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sender_employee_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("users.employee_id", ondelete="CASCADE"), nullable=False
    )
    sender_role: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attachment_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
