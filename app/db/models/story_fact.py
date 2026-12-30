"""有原文证据的剧情记忆。修订追加，删除源回复时随之撤销。"""

from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import PkInt


class StoryFact(Base):
    __tablename__ = "story_facts"
    __table_args__ = (
        Index("ix_story_fact_actor", "session_id", "actor"),
        Index("ix_story_fact_version", "session_id", "topic", "id"),
        Index("ix_story_fact_stamp", "session_id", "stamp"),
        Index("ix_story_fact_time", "session_id", "actor", "kind", "occurred_minute"),
        {"comment": "剧情与人物记忆，按会话、来源、版本隔离"},
    )
    id: Mapped[int] = mapped_column(PkInt, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("narrative_sessions.id", ondelete="CASCADE")
    )
    reply_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    player_id: Mapped[int] = mapped_column(BigInteger)
    stamp: Mapped[int] = mapped_column(BigInteger)
    topic: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(48))
    kind: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(8))
    detail: Mapped[str] = mapped_column(String(180))
    evidence: Mapped[str] = mapped_column(String(140))
    origin: Mapped[str | None] = mapped_column(
        String(32), nullable=True, comment="消息传播链起点，不含原始文本"
    )
    learned_from: Mapped[str | None] = mapped_column(String(48), nullable=True)
    speaker: Mapped[str] = mapped_column(String(12))
    occurred_minute: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="共同经历发生的游戏分钟"
    )
    participants_json: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="共同经历的实际在场者"
    )
