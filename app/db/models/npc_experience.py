"""每次互动按观察者分别记一行。双向关系快照及其个人记忆跟随来源回合。"""

from sqlalchemy import BigInteger, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import PkInt


class NpcExperience(Base):
    __tablename__ = "npc_experiences"
    __table_args__ = (
        Index("ix_npc_relations", "session_id", "actor", "other", "id"),
        Index("ix_npc_information", "session_id", "origin", "actor"),
        Index("ix_npc_experience_reply", "reply_id"),
        {"comment": "人物各自的关系、动机与互动经历"},
    )
    id: Mapped[int] = mapped_column(PkInt, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("narrative_sessions.id", ondelete="CASCADE")
    )
    reply_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="CASCADE")
    )
    stamp: Mapped[int] = mapped_column(BigInteger)
    step: Mapped[int] = mapped_column(BigInteger)
    actor: Mapped[str] = mapped_column(String(48))
    other: Mapped[str] = mapped_column(String(48))
    affinity: Mapped[int] = mapped_column(Integer)
    trust: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(12))
    method: Mapped[str] = mapped_column(String(12))
    experience: Mapped[str] = mapped_column(String(180))
    intention: Mapped[str] = mapped_column(String(120))
    plan: Mapped[str] = mapped_column(String(100))
    origin: Mapped[str | None] = mapped_column(String(32))
