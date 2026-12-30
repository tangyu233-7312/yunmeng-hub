"""开放世界的版本化实体。查询按会话和存档时间线隔离。"""

from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import LongText


class WorldEntry(Base):
    __tablename__ = "world_entries"
    __table_args__ = (
        Index("ix_world_name", "session_id", "line", "norm"),
        Index("ix_world_prefix", "session_id", "line", "prefix"),
        Index("ix_world_site", "session_id", "line", "site", "number"),
        Index("ix_world_pins", "session_id", "line", "pinned"),
        Index("ix_world_version", "session_id", "line", "born"),
        {"comment": "开放世界实体及其各版进度"},
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("narrative_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    line: Mapped[str] = mapped_column(String(32), primary_key=True)
    number: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    born: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    until: Mapped[int | None] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(12))
    prefix: Mapped[str] = mapped_column(String(2))
    norm: Mapped[str] = mapped_column(String(192))
    site: Mapped[str] = mapped_column(String(192))
    pinned: Mapped[bool] = mapped_column(Boolean)
    terms: Mapped[str] = mapped_column(LongText)
    body: Mapped[str] = mapped_column(LongText)
    progress: Mapped[str] = mapped_column(LongText)
