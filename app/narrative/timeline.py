"""把消息前缀、状态、摘要和自动记忆的边界放在一起处理。"""

from __future__ import annotations

import json

from loguru import logger
from sqlalchemy import delete, select

from app.db import chroma
from app.db.models import CardState, Message, NarrativeSession
from app.narrative import summary
from app.services import imagegen_service

CARD_FIELDS = (
    "schema_hash",
    "data_json",
    "source",
    "raw_json",
    "message_id",
    "updates",
    "prev_hash",
    "drift_json",
)
SUMMARY_FIELDS = (
    "rolling_summary",
    "summary_from_round",
    "summary_to_round",
    "summary_history_json",
    "summarized_until_message_id",
)


def capture(db, session) -> str:
    """记录本轮输入之前的状态，记忆锚点及用户设置仍跟随会话。"""
    rows = db.scalars(
        select(CardState)
        .where(CardState.session_id == session.id)
        .order_by(CardState.updated_at, CardState.id)
    )
    return json.dumps(
        {
            "state": session.state_json,
            **({"game": session.game_json} if session.game_rev else {}),
            "cards": [{k: getattr(row, k) for k in CARD_FIELDS} for row in rows],
        },
        ensure_ascii=False,
    )


def remap(checkpoint: str | None, mapping: dict[int, int]) -> str | None:
    if not checkpoint:
        return None
    data = json.loads(checkpoint)
    for row in data["cards"]:
        row["message_id"] = mapping.get(row["message_id"])
    return json.dumps(data, ensure_ascii=False)


def restore_state(db, session, checkpoint: str | None) -> None:
    # 旧档没有对应历史快照时，不把当前状态冒充过去的状态。
    data = json.loads(checkpoint) if checkpoint else {}
    session.timeline_warning = (
        None
        if checkpoint or session.kind == "chat"
        else ("旧存档缺少该轮状态快照，未沿用后续状态，请核对并手动纠正状态栏。")
    )
    session.state_json = data.get("state")
    if session.game_rev and data.get("game"):
        from app.narrative.game.core import token

        session.game_json = data["game"]
        session.game_rev = token()
    db.execute(delete(CardState).where(CardState.session_id == session.id))
    for row in data.get("cards", []):
        db.add(CardState(session_id=session.id, **{k: row[k] for k in CARD_FIELDS}))
    db.flush()


def candidate(session, prefix: list[Message]) -> NarrativeSession:
    """构建未加入 ORM 的临时会话。上游失败时没有持久化副作用。"""
    draft = NarrativeSession(
        **{c.key: getattr(session, c.key) for c in session.__table__.columns}
    )
    snap = prefix[-1].checkpoint_json
    draft.state_json = json.loads(snap)["state"] if snap else None
    if snap and draft.game_rev:
        draft.game_json = json.loads(snap).get("game", draft.game_json)
    summary.clip_history(draft, prefix)
    return draft


def truncate(db, session, prefix, targets, checkpoint, draft=None):
    """调用者负责提交。替换回复时，删除和新回复落在同一个短事务。"""
    stale = [imagegen_service.load_images(m) for m in targets if m.images_json]
    ids = {m.id for m in targets}
    if draft is None:
        summary.clip_history(session, prefix)
    else:
        for field in SUMMARY_FIELDS:
            setattr(session, field, getattr(draft, field))
    restore_state(db, session, checkpoint)
    session.message_count = len(prefix)
    session.total_tokens = sum(int(m.token_count or 0) for m in prefix)
    for row in targets:
        db.delete(row)
    db.flush()
    return stale, ids


def remove_unreferenced(db, batches):
    """分支可能仍然使用相同图片。提交成功后才清理最后一个引用。"""
    for images in batches:
        for item in images:
            url = item.get("url")
            if url and not db.scalar(
                select(Message.id)
                .where(Message.images_json.contains(url, autoescape=True))
                .limit(1)
            ):
                imagegen_service.remove_files([item])


def after_commit(db, session, stale, removed):
    try:
        remove_unreferenced(db, stale)
        if not removed or not chroma.has_user_collection(session.user_id):
            return
        collection = chroma.get_user_collection(session.user_id, create=False)
        got = collection.get(where={"session_id": session.id}, include=["metadatas"])
        ids = [
            mid
            for mid, meta in zip(got["ids"], got["metadatas"])
            if meta
            and meta.get("kind") == "dialogue"
            and (
                meta.get("assistant_message_id") in removed
                or meta.get("user_message_id") in removed
            )
        ]
        for i in range(0, len(ids), 500):
            collection.delete(ids=ids[i : i + 500])
    except Exception as exc:
        logger.warning(
            "清理已失效记忆或配图失败 | session_id={} | {}",
            session.id,
            type(exc).__name__,
        )
