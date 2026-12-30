"""只保存可在现场验证的结果。人员、动机和原文留在各自的记忆中。"""

from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import PkInt


class WorldChange(Base):
    __tablename__ = "world_changes"
    __table_args__ = (
        Index("ix_change_object", "session_id", "site", "subject", "minute"),
        Index("ix_change_site", "session_id", "site", "minute"),
        Index("ix_change_time", "session_id", "minute"),
        Index("ix_change_stamp", "session_id", "stamp"),
        {"comment": "地点沿革，游戏发生时间和存档提交版本独立"},
    )
    id: Mapped[int] = mapped_column(PkInt, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("narrative_sessions.id", ondelete="CASCADE")
    )
    reply_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    stamp: Mapped[int] = mapped_column(BigInteger)
    minute: Mapped[int] = mapped_column(BigInteger)
    site: Mapped[str] = mapped_column(String(48))
    subject: Mapped[str] = mapped_column(String(48))
    status: Mapped[str] = mapped_column(String(12))
    source: Mapped[str] = mapped_column(String(8))
    origin: Mapped[str | None] = mapped_column(String(32))
