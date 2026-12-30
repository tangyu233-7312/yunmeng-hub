"""独立视角下每一轮的听众与世界活动。原始对白只保存在消息表。"""

from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base
from app.db.types import LongText


class NpcTurn(Base):
    __tablename__ = "npc_turns"
    __table_args__ = (
        Index("ix_npc_stamp", "session_id", "stamp"),
        Index("ix_npc_audience", "session_id", "audience", "reply_id"),
        {"comment": "会话内的听众和离场动态"},
    )
    reply_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("messages.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("narrative_sessions.id", ondelete="CASCADE")
    )
    player_id: Mapped[int] = mapped_column(BigInteger)
    stamp: Mapped[int] = mapped_column(BigInteger)
    step: Mapped[int] = mapped_column(BigInteger)
    audience: Mapped[str] = mapped_column(String(48))
    event_json: Mapped[str | None] = mapped_column(LongText)
