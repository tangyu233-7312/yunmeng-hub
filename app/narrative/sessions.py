"""叙事会话的增删改查与序列化。

==================== 越权规则（与本项目其它模块故意不同）====================
    会话：别人的一律 **404**（连"这个 id 存在"都不透露）

会话里装着用户与角色之间的私人对话，没有"公开"这个概念，
所以不存在角色卡那种"能看不能改"的 403 中间态，直接用 404 最干净。

==================== 为什么 message_count 不每次 count(*) ====================
narrative_sessions.message_count 是**冗余字段**，在写消息时一起维护。
会话列表每行都要显示消息数，如果按行去 count(*)，20 个会话就是 20 条 SQL。
代价是"统计必须与消息表保持同步"——本项目所有对 messages 的写操作
都集中在 app/narrative/engine.py 的三处（开场白、用户消息、助手回复），
这比到处 count(*) 更容易保证正确。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from loguru import logger
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, load_only

from app.core.exceptions import BadRequestError, NotFoundError
from app.narrative import branch as branch_mod
from app.narrative import dice as dice_mod
from app.narrative import plugin_runtime
from app.narrative import presets
from app.narrative import state as state_mod
from app.narrative import card_state as card_state_mod
from app.narrative import state_schema as state_schema_mod
from app.narrative import streaming, timeline
from app.narrative import translate as translate_mod
from app.narrative import vn as vn_mod
from app.db.models import (
    CharacterCard,
    LLMProvider,
    Message,
    NarrativeSession,
    PromptPreset,
    User,
    WorldBook,
)
from app.schemas.narrative import (
    MessageOut,
    SessionBrief,
    SessionDetail,
)
from app.services import character_card_service, imagegen_service, plugin_service, provider_service

#: 会话列表默认/最大分页
DEFAULT_LIMIT = 12
MAX_LIMIT = 100

#: 详情接口默认返回多少条消息（从**最新**往前取，避免超长会话把响应撑爆）
DEFAULT_MESSAGE_LIMIT = 200
MAX_MESSAGE_LIMIT = 1000

#: 列表里的最后一条消息预览截多长
PREVIEW_CHARS = 60


def now() -> datetime:
    """统一的"现在"。

    ★ 与 provider_service 保持一致：数据库时间字段用 server_default=func.now()
      （数据库所在机器的本地时间），所以这里也用本地朴素时间，
      避免同一张表里混进两种时区。
    """
    return datetime.now()


# ==================================================================
#  查询
# ==================================================================
def get_owned_session(db: Session, user_id: int, session_id: int) -> NarrativeSession:
    """取会话，且必须属于该用户；否则 404（见模块文档的越权规则）。"""
    row = db.scalar(
        select(NarrativeSession).where(
            NarrativeSession.id == session_id, NarrativeSession.user_id == user_id
        )
    )
    if row is None:
        raise NotFoundError("会话不存在", detail={"session_id": session_id})
    return row


def round_count_map(db: Session, session_ids: list[int]) -> dict[int, int]:
    """每个会话完成了多少**轮**（一问一答算一轮）。

    ==================== ★ 为什么不是"数用户消息"====================
    判据必须与 `summary.count_rounds()` **逐字一致**：那边是"一问一答
    **都齐了**才算一轮"（开场白不算、最后那句还没被回复的用户消息也不算）。
    若这里图省事写 `用户消息数`（或 `用户数 - 最后一条是用户 ? 1 : 0`），
    遇到"连着两条用户消息、只有后一条被回复"的情况就会多算一轮 ——
    界面上显示"3 轮"而总结逻辑认为只有 2 轮，同一份数据两个口径，正是本项目
    最反对的那种不一致。所以这里用与逐条遍历**等价**的 SQL 写法：

        轮 = "前一条是用户消息"的**角色回复**条数

    它与 `count_rounds` 的遍历完全等价（开场白前面没有用户消息，故不计；
    连着两条 user 时只有紧邻的那条能配上；连着两条 assistant 时只有第一条算）。
    用窗口函数 `LAG` 取前一条的 role，两种后端（MySQL 8 / SQLite）都支持。
    """
    if not session_ids:
        return {}
    prev_role = func.lag(Message.role).over(
        partition_by=Message.session_id, order_by=Message.id
    )
    inner = (
        select(
            Message.session_id.label("session_id"),
            Message.role.label("role"),
            prev_role.label("prev_role"),
        )
        .where(Message.session_id.in_(session_ids))
        .subquery()
    )
    rows = db.execute(
        select(inner.c.session_id, func.count())
        .where(inner.c.role == "assistant", inner.c.prev_role == "user")
        .group_by(inner.c.session_id)
    ).all()
    return {int(sid): int(n) for sid, n in rows}


def _last_message_map(db: Session, session_ids: list[int]) -> dict[int, Message]:
    """一次性取出每个会话的最后一条消息（避免 N+1 查询）。

    ★ 这里踩过一个 MySQL 的坑：最初用的是相关子查询
      `select(Message.id).where(...).order_by(desc).limit(1).scalar_subquery()`
      再配 `Message.id.in_(...)`，MySQL 直接报
      `1235 This version of MySQL doesn't yet support 'LIMIT & IN/ALL/ANY/SOME subquery'`。
      改成「先按会话分组取 max(id)，再按这批 id 取消息」两步走，
      在 MySQL 5.7/8.0 上都能跑，而且走的是 (session_id, id) 复合索引。
    """
    if not session_ids:
        return {}

    latest_ids = (
        select(func.max(Message.id))
        .where(Message.session_id.in_(session_ids))
        .group_by(Message.session_id)
        .subquery()
    )
    rows = db.scalars(
        select(Message).options(load_only(Message.id, Message.session_id, Message.content, Message.role, Message.translation_json))
        .where(Message.id.in_(select(latest_ids.c[0])))
    ).all()
    return {row.session_id: row for row in rows}


def _preview(message: Message | None) -> str | None:
    if message is None:
        return None
    # ★ 翻译中间件：列表预览要显示**给人看的那一份**（否则气泡里是中文译文、
    #   左边的列表却是一行外语，界面自相矛盾）。
    #   不变量：`translation.text` 就是"给人看的文本"（输出侧=译文，输入侧=用户原话），
    #   `display` 只是把这个规则显式写出来（`display=content` 时才用 content）。
    data = translate_mod.loads(getattr(message, "translation_json", None))
    text = message.content or ""
    if data and data.get("text") and data.get("display") != "content":
        text = str(data["text"])
    # 换行会让列表行高乱跳，压成单行再截断
    flat = " ".join(text.split())
    return flat[:PREVIEW_CHARS] + ("…" if len(flat) > PREVIEW_CHARS else "")


def card_reference(db: Session, card_id: int | None) -> dict | None:
    """角色卡的精简引用（只带 id/name/avatar，不带 4 个 MEDIUMTEXT）。"""
    if not card_id:
        return None
    # 用 db.get 而不是 join：卡片可能已被删除，这里只取存在的那部分
    card = db.get(CharacterCard, card_id)
    if card is None:
        return None
    return {
        "id": card.id,
        "name": card.name,
        "avatar_url": card.avatar_url,
    }


def _card_reference_map(
    db: Session, card_ids: set[int]
) -> dict[int, dict[str, Any]]:
    """一次读取列表页引用的角色卡，避免每个会话额外查询一次。"""
    if not card_ids:
        return {}

    rows = db.execute(
        select(CharacterCard.id, CharacterCard.name, CharacterCard.avatar_url).where(
            CharacterCard.id.in_(card_ids)
        )
    ).all()
    return {
        card_id: {"id": card_id, "name": name, "avatar_url": avatar_url}
        for card_id, name, avatar_url in rows
    }


def _session_warnings(session: NarrativeSession) -> list[str]:
    """会话自身的问题（列表上就要能看出来，别等用户点进去才发现）。"""
    warnings: list[str] = []
    # ★ 只有"叙事会话"才提示"人设丢了"；纯聊天本来就没有角色卡（那是用户主动选的）
    if session.character_card_id is None and not is_pure_chat(session):
        warnings.append("关联的角色卡已被删除，对话将不再注入人设设定")
    if session.llm_provider_id is None:
        warnings.append("尚未选择模型配置（或原配置已被删除），无法继续对话")
    if session.timeline_warning:
        warnings.append(session.timeline_warning)
    return warnings


def list_sessions(
    db: Session,
    user_id: int,
    *,
    status: str | None = "active",
    q: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> tuple[list[SessionBrief], int]:
    """分页列出会话，按最后活跃时间倒序。

    status 传 None 表示"全部"（界面上「已归档」标签页就是这么用）。
    """
    conditions = [NarrativeSession.user_id == user_id]
    if status in ("active", "archived"):
        conditions.append(NarrativeSession.status == status)
    if q:
        conditions.append(NarrativeSession.title.like(f"%{q}%"))
    # ★ 世界线只在左边的会话列表里**留一条代表**（用户 2026-10-13 的要求）。
    #   为什么：平行线和主线的标题、角色卡、模型**全都一样**，两条并排放在
    #   列表里，用户根本分不清谁是谁（实测：用户以为"平行世界没有删除按钮"，
    #   其实列表里那第二条就是它）。
    #   现在的约定：**只显示组内序号最小的那条**（= 主线），平行线一律从
    #   会话上方的「世界线」切换器进入 —— 那里既能切换、也能删除。
    #   ★ 配套两条不变式（在下面的归档/删除里维持），否则平行线会变成
    #     "列表里看不到、也没有入口"的孤儿：
    #       ① 删除一条线后，剩下的线要重新编号（幸存者一定变成 0）；
    #       ② 归档/恢复一条线时，同组一起归档/恢复（组是个整体）。
    conditions.append(
        or_(
            NarrativeSession.branch_group_id.is_(None),
            NarrativeSession.branch_index == 0,
        )
    )

    total = db.scalar(
        select(func.count()).select_from(NarrativeSession).where(*conditions)
    ) or 0

    rows = list(
        db.scalars(
            select(NarrativeSession)
            .where(*conditions)
            # ★ 排序要能兜住 last_active_at 为 NULL 的会话（刚建但还没说过话），
            #   否则它们会被 MySQL 排到最后甚至随机位置
            .order_by(
                NarrativeSession.last_active_at.desc(),
                NarrativeSession.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        ).all()
    )

    lasts = _last_message_map(db, [row.id for row in rows])
    cards = _card_reference_map(
        db,
        {row.character_card_id for row in rows if row.character_card_id is not None},
    )
    provider_names = _provider_name_map(db, [row.llm_provider_id for row in rows])
    # ★ 轮次：界面上显示"N 轮"而不是"N 条消息"（用户 2026-10-13 的要求）。
    #   一次查询算完这一页，避免逐行去数。
    rounds = round_count_map(db, [row.id for row in rows])
    # ★ 世界线组里有几条线（1 = 普通会话）。列表上只显示**条数**，不显示
    #   "主线/平行线" —— 用户 2026-10-13 的原话："别让用户还要注意是主线还是平行"。
    #   一次查询算完这一页，避免逐行去数（列表页最容易踩 N+1）。
    line_counts = _branch_line_counts(
        db,
        user_id,
        {row.branch_group_id for row in rows if row.branch_group_id is not None},
    )

    items = [
        SessionBrief(
            id=row.id,
            title=row.title,
            status=row.status,
            character_card=cards.get(row.character_card_id or 0),
            provider_name=provider_names.get(row.llm_provider_id or 0),
            model_name=provider_names.get(("model", row.llm_provider_id or 0)),
            message_count=row.message_count,
            round_count=rounds.get(row.id, 0),
            branch_line_count=line_counts.get(branch_mod.group_id_of(row) or 0, 1),
            total_tokens=row.total_tokens,
            last_message_preview=_preview(lasts.get(row.id)),
            last_message_role=lasts[row.id].role if row.id in lasts else None,
            last_active_at=row.last_active_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
            warnings=_session_warnings(row),
            # ★ 只有**这个组真的有第二条线**时才给线名；单条会话不该被叫「主线」
            #   （那是个用户还没用过的概念，凭空出现只会让人以为自己的会话被改过）。
            #   ★ 界面现在主要用 `branch_line_count`（显示"N 条世界线"），
            #     保留这个字段是为了接口层仍然能拿到线名（例如将来的重新命名入口）。
            branch_line=(
                branch_mod.label_of(row)
                if line_counts.get(branch_mod.group_id_of(row) or 0, 1) > 1
                else None
            ),
        )
        for row in rows
    ]
    return items, total


def _branch_line_counts(
    db: Session, user_id: int, group_ids: set[int]
) -> dict[int, int]:
    """每个世界线组里有几条线：`{group_id: 条数}`（只有一条的组不在结果里）。

    只查询当前页实际展示的分组；没有分支的页面无需访问分组统计。
    """
    if not group_ids:
        return {}

    rows = db.execute(
        select(
            NarrativeSession.branch_group_id,
            func.count().label("n"),
        )
        .where(
            NarrativeSession.user_id == user_id,
            NarrativeSession.branch_group_id.in_(group_ids),
        )
        .group_by(NarrativeSession.branch_group_id)
    ).all()
    return {int(gid): int(n) for gid, n in rows if gid is not None}


def _provider_name_map(db: Session, provider_ids: list[int | None]) -> dict:
    """批量只取列表展示所需的模型配置字段。

    键分别用于别名与模型名；不加载连接地址和 API 密钥等无关字段。
    """
    ids = {pid for pid in provider_ids if pid}
    if not ids:
        return {}
    out: dict = {}
    rows = db.execute(
        select(LLMProvider.id, LLMProvider.name, LLMProvider.model_name).where(
            LLMProvider.id.in_(ids)
        )
    ).all()
    for provider_id, name, model_name in rows:
        out[provider_id] = name
        out[("model", provider_id)] = model_name
    return out


def get_messages(
    db: Session,
    session_id: int,
    *,
    limit: int = DEFAULT_MESSAGE_LIMIT,
) -> tuple[list[Message], int, bool]:
    """取会话的消息历史。

    ★ 取的是**最近** limit 条（而不是最早 limit 条）：
      用户打开一个几百轮的长会话时，最需要看到的是最新剧情。
      返回顺序仍然是时间升序，前端直接渲染即可。
    """
    total = db.scalar(
        select(func.count()).select_from(Message).where(Message.session_id == session_id)
    ) or 0

    rows = list(
        db.scalars(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.id.desc())
            .limit(limit)
        ).all()
    )
    rows.reverse()
    return rows, total, total > len(rows)


def serialize_message(row: Message) -> MessageOut:
    return MessageOut(
        id=row.id,
        role=row.role,
        content=row.content,
        token_count=row.token_count or 0,
        model_name=row.model_name,
        latency_ms=row.latency_ms,
        # ★ 骰点直接读落库的那一份（不重掷）：界面刷新后点数必须还是同一个
        rolls=dice_mod.loads(getattr(row, "rolls_json", None)),
        # ★ 生图插件的配图（没有就是空数组）：界面按 URL 直接渲染，不从 content 反解
        images=imagegen_service.load_images(row),
        # ★ 翻译中间件：原文/译文 + 该显示哪一份（界面据此渲染切换按钮）
        translation=translate_mod.loads(getattr(row, "translation_json", None)),
        # ★ 模型输出的 <state> 原文（界面「看作者原格式」；解析成字段后原排版就没了）
        state_raw=getattr(row, "state_raw_json", None),
        # ★ 思考过程（2026-10-13）：落库的那一份，刷新后还能回看
        #   （以前只在流式期间显示一眼，过去就没了 —— 于是"换预设后思考变了没有"
        #     根本无法对比，而那正是用户要看它的原因）
        reasoning=getattr(row, "reasoning", None),
        created_at=row.created_at,
    )


def is_pure_chat(session: Any) -> bool:
    """这个会话是不是**纯聊天**（无角色）。

    ★ 判据是显式的 `kind` 列，而不是"character_card_id 是不是空"：
      角色卡被删除时会话的 character_card_id 会被置空（SET NULL），
      那属于"卡没了的故事会话"，要如实提示用户人设丢了 —— 与纯聊天长得一样，
      只能靠显式字段区分（见 models/narrative.py 里 kind 的说明）。
    """
    return str(getattr(session, "kind", "story") or "story") == "chat"


def summary_coverage(session: Any) -> dict[str, int] | None:
    """这份滚动总结覆盖第几轮到第几轮（没有总结 = None）。

    ★ 单独抽出来是为了让**界面与接口口径一致**：会话详情、提示词预览
      都读这一个函数，不会出现"这边说 1~10、那边说 1~20"。
    """
    to_round = int(getattr(session, "summary_to_round", 0) or 0)
    if to_round <= 0 or not str(getattr(session, "rolling_summary", "") or "").strip():
        return None
    from_round = int(getattr(session, "summary_from_round", 0) or 0) or 1
    return {"from_round": from_round, "to_round": to_round}


def _memory_summary_state(session: Any, messages: list[Any], rounds: int) -> dict[str, Any]:
    """给会话详情用的记忆总结状态（**不触发任何模型调用**）。

    ★ 为什么要放在会话详情里：横幅要在**打开会话时**就能出现，
      而"发送消息的响应"只在发完消息之后才有 —— 两者都要有。
    """
    from app.narrative import summary as summary_mod

    settings = summary_mod.load_settings(session)
    reminder = summary_mod.reminder_state(session, messages, settings, total_rounds=rounds)
    coverage = summary_coverage(session)
    return {
        "enabled": bool(settings.get("enabled")),
        "auto": bool(settings.get("auto")),
        "remind": bool(settings.get("remind")),
        "rounds": int(settings.get("rounds") or 0),
        "mode": settings.get("mode"),
        "mode_label": summary_mod.MODE_LABELS.get(str(settings.get("mode")), ""),
        "coverage": coverage,
        "chars": len(str(getattr(session, "rolling_summary", "") or "")),
        **reminder,
    }


# ==================================================================
#  酒馆正则：显示层（markdownOnly 那批）按需渲染
# ==================================================================
def regex_display_html(
    db: Session,
    session: NarrativeSession,
    message: Any,
    *,
    depth: int | None = None,
) -> tuple[str, str, str]:
    """把一条消息按预设的**显示层正则**渲染成 HTML 卡片（酒馆的"美化"）。

    ==================== 为什么是"按需"而不是随列表返回 ====================
    实测这份预设的美化脚本把一条 422 字符的消息变成 **74,137 字符**
    —— 因为每条脚本都内联一大段 `<style>`（膨胀 176 倍）。
    200 条消息就是 ~14 MB，随列表一起返回会把接口拖垮、也会让首屏卡住。

    ★ 而且这与酒馆本身一致：`markdownOnly` 的脚本是在**渲染那一刻**跑的，
      **不改存下来的数据**。本系统把"存"和"看"分得更清楚：
      数据库里永远是模型原话，界面要看清干净/美化过的样子时才来算。

    ==================== 只跑显示层 ====================
    这里 `is_markdown=True`，所以命中的是 `markdownOnly` 与"两个都开"的脚本；
    `promptOnly` 的（剥标签那批）**不会**跑 —— 它们改的是发给模型的内容，
    由装配层负责（`tavern_regex.apply_to_plan`）。

    返回 `(正文HTML, 思考HTML, 说明)`。正文 HTML 为空表示"没有可渲染的美化结果"
    （界面保持原样显示）；说明用于界面如实告知（例如"这份预设没有显示层脚本"）。
    """
    from app.narrative import tavern_regex

    row = _effective_preset_row(db, session)
    if row is None:
        return "", "", "这条会话没有生效的提示词预设，没有可用的显示层正则。"
    cfg = presets.from_config(getattr(row, "config", None) or {})
    extensions = getattr(cfg, "raw_extensions", None) or {}
    scripts = tavern_regex.load_scripts(extensions)
    if not scripts:
        return "", "", "这份预设里没有正则脚本，界面保持原样。"

    body = str(getattr(message, "content", "") or "")
    if not body.strip():
        return "", "", "这条消息是空的，没什么可渲染的。"

    placement = (
        tavern_regex.PLACEMENT_USER_INPUT
        if str(getattr(message, "role", "")) == "user"
        else tavern_regex.PLACEMENT_AI_OUTPUT
    )
    html, stats = tavern_regex.apply_to_text(
        body,
        extensions,
        placement=placement,
        is_markdown=True,
        depth=depth,
    )
    # 思考过程也过一遍（预设里有针对 REASONING 的美化/折叠）
    reasoning = str(getattr(message, "reasoning", "") or "")
    reasoning_html = ""
    if reasoning:
        reasoning_html, _ = tavern_regex.apply_to_text(
            reasoning,
            extensions,
            placement=tavern_regex.PLACEMENT_REASONING,
            is_markdown=True,
            depth=depth,
        )

    if stats.replacements:
        note = f"跑了 {stats.scripts_run} 条显示层正则，替换 {stats.replacements} 处"
    else:
        note = "这份预设的显示层正则没有匹配到这条消息（看起来就是原样）"
    if stats.errors:
        note += "；部分正则没能执行：" + "；".join(stats.errors[:3])
    return html, reasoning_html, note


def _effective_preset_row(db: Session, session: NarrativeSession) -> Any:
    """取这条会话**实际生效**的预设行（会话绑定 > 全局默认）。

    ★ 必须与装配时用的是同一份，否则"界面美化的样子"与"实际发出去的内容"
      来自两套规则，用户会看到自相矛盾的结果。
    """
    if session.prompt_preset_id:
        row = db.get(PromptPreset, session.prompt_preset_id)
        if row is not None:
            return row
    return db.scalar(
        select(PromptPreset).where(
            PromptPreset.user_id == session.user_id,
            PromptPreset.is_active.is_(True),
        )
    )


def regex_view_state(db: Session, session: NarrativeSession) -> dict[str, Any] | None:
    """这条会话生效预设的显示层正则状态（**公开入口**）。

    ★ 为什么要有它：批量美化接口（默认美化）也要报同一套状态，
      而"取生效预设行"这件事必须只有一份实现 —— 否则
      「会话详情的 regex_view」与「批量美化返回的 state」可能给出不同答案，
      用户就会看到自相矛盾的界面。内部实现仍是 `_regex_view_state`。
    """
    return _regex_view_state(_effective_preset_row(db, session))


def _regex_view_state(row: Any) -> dict[str, Any] | None:
    """这份预设的显示层正则能不能用（界面据此决定显不显示「看美化」入口）。

    ★ 逐项如实报告，而不是只给一个 bool：
      · `display_count`  —— 显示层脚本条数（0 = 没有可美化的，界面不该给按钮）
      · `prompt_count`   —— 只发送层的条数（那些**不**影响界面，但用户该知道它们在跑）
      · `unwired`        —— 作用于我们没接钩子的 placement 的脚本（不生效，要说出来）
      · `unsupported`    —— 支持不了的（如 substituteRegex≠0）
    """
    from app.narrative import tavern_regex

    if row is None:
        return None
    cfg = presets.from_config(getattr(row, "config", None) or {})
    extensions = getattr(cfg, "raw_extensions", None) or {}
    scripts = tavern_regex.load_scripts(extensions)
    if not scripts:
        return None

    enabled = [s for s in scripts if not s.disabled]
    # 显示层 = 会跑在"渲染成 HTML"那一遍的脚本（markdownOnly，含两个都开的）。
    # 只看它是否作用于我们能渲染的两类：模型输出 / 思考过程。
    display = [
        s
        for s in enabled
        if s.markdown_only
        and (
            tavern_regex.PLACEMENT_AI_OUTPUT in s.placement
            or tavern_regex.PLACEMENT_REASONING in s.placement
        )
    ]
    prompt_only = [s for s in enabled if s.prompt_only and not s.markdown_only]
    return {
        "preset_id": getattr(row, "id", None),
        "total": len(scripts),
        "enabled": len(enabled),
        "display_count": len(display),
        "prompt_count": len(prompt_only),
        "unwired": tavern_regex.describe_unwired_placements(scripts),
        "unsupported": tavern_regex.describe_unsupported(scripts),
        "has_timeout_engine": tavern_regex.HAS_TIMEOUT_ENGINE,
    }


def card_state_panel(db: Session, session: NarrativeSession) -> dict[str, Any]:
    """「卡自带状态」面板要的数据（第二状态存储，**不触发任何模型调用**）。

    ★ 这里只报事实，不做决定：界面按"有没有 value"决定作者状态优先还是系统状态优先。
      判据放在界面是因为它还取决于**用户**的显示偏好（他可能想看系统那份）。
    ★ 纯聊天一律返回空面板：那种会话压根没有卡，也没有作者的状态块可收。
    """
    if is_pure_chat(session):
        return {"enabled": False, "has_value": False}
    hit = card_state_mod.latest(session.id, db=db)
    if hit is None:
        return {
            "enabled": True,
            "has_value": False,
            "label": "",
            # 提示里要说明"为什么不显示"：不是没做，是还没收到过
            "hint": "这张卡还没有输出过自己的状态块。系统每轮都会检查回复末尾（"
            "JSON 围栏 / <state> / 酒馆 MVU 指令块 / 卡内嵌 JSON 脚本），收到就存在这里。",
        }
    return {
        "enabled": True,
        "has_value": True,
        "value": hit["value"],
        "raw": hit.get("raw"),
        "source": hit.get("source"),
        "label": hit.get("label"),
        "schema_hash": hit.get("schema_hash"),
        "updates": hit.get("updates") or 0,
        "drift": hit.get("drift") or {"missing": [], "retyped": [], "new": []},
        "updated_at": hit.get("updated_at"),
        "hint": (
            "这是**角色卡作者自己写的**状态（来源：%s），系统原样保管、不校验、"
            "不注入提示词；界面默认优先显示它，系统那份会收成一条细提示。"
            % (hit.get("label") or hit.get("source") or "未知")
        ),
    }


def translate_state(db: Session, session: NarrativeSession, messages: list[Any]) -> dict[str, Any]:
    """给「翻译」面板用的状态（**不触发任何模型调用**）。

    ★ 与记忆面板同样的口径：把"这一轮要花多少 token"如实算出来给用户看，
      点不点由他决定（本项目对"未经同意花 token"零容忍）。
    """
    state = translate_mod.state(session)
    settings = state["settings"]
    translated = [m for m in messages if translate_mod.loads(getattr(m, "translation_json", None))]
    spent = sum(
        int((translate_mod.loads(m.translation_json) or {}).get("tokens") or 0) for m in translated
    )
    latest = None
    for row in reversed(messages):
        data = translate_mod.loads(getattr(row, "translation_json", None))
        if data:
            latest = {
                "message_id": row.id,
                "direction": data.get("direction"),
                "lang": data.get("lang"),
                "used_model": bool(data.get("used_model")),
                "error": data.get("error") or "",
            }
            break
    state.update(
        {
            "cost_tokens": translate_mod.estimate_cost(settings),
            "translated_messages": len(translated),
            "spent_tokens": spent,
            "latest": latest,
            # 可选模型配置（面板里"翻译用哪个模型"的下拉框）
            "providers": [
                {
                    "id": row.id,
                    "name": row.name,
                    "model_name": row.model_name,
                    "is_active": bool(row.is_active),
                }
                for row in db.scalars(
                    select(LLMProvider)
                    .where(LLMProvider.user_id == session.user_id)
                    .order_by(LLMProvider.id.asc())
                )
            ],
        }
    )
    return state


def serialize_detail(
    db: Session,
    session: NarrativeSession,
    *,
    messages: list[Message],
    messages_total: int,
    messages_truncated: bool,
    prompt=None,
) -> SessionDetail:
    provider = None
    if session.llm_provider_id:
        row = db.get(LLMProvider, session.llm_provider_id)
        if row is not None:
            provider = {
                "id": row.id,
                "name": row.name,
                "model_name": row.model_name,
                "provider_type": row.provider_type,
                "context_window": row.context_window,
                "max_tokens": row.max_tokens,
                "reasoning_effort": row.reasoning_effort,
                # ★ 体检台要用：用户关掉流式之后，界面得如实说明"这一轮不是流式的"
                "stream_enabled": bool(getattr(row, "stream_enabled", True)),
                "fallback_provider_id": getattr(row, "fallback_provider_id", None),
            }

    pure_chat = is_pure_chat(session)

    # ---------------- VN 舞台（角色卡立绘/背景）----------------
    # ★ 由**后端**按"状态栏里的表情字段"算好当前该显示哪张立绘：
    #   "表情 → 立绘"的规则只有一份（app/narrative/vn.py），
    #   前端只负责画，测试与探针都能直接断言，不会出现两边各写一套映射。
    #   纯聊天没有角色卡，自然也没有舞台。
    vn_stage = None
    if not pure_chat and session.character_card_id:
        vn_card = db.get(CharacterCard, session.character_card_id)
        if vn_card is not None:
            vn_stage = vn_mod.stage(vn_card, state_mod.load_state(session))
            if vn_stage and vn_stage.get("warnings"):
                for note in vn_stage["warnings"]:
                    logger.info("VN 舞台提醒 | session_id={} note={}", session.id, note)

    # ---------------- 提示词预设 ----------------
    # ★ 这里要区分两个概念，否则用户会困惑"我明明没绑，模型行为怎么变了"：
    #     prompt_preset    —— 这条会话**显式绑定**的预设（可能为空）
    #     effective_preset —— 实际**生效**的预设（会话绑定 > 全局默认）
    bound = None
    if session.prompt_preset_id:
        row = db.get(PromptPreset, session.prompt_preset_id)
        if row is not None:
            bound = {"id": row.id, "name": row.name, "source": row.source_format}
    effective = None
    active = db.scalar(
        select(PromptPreset).where(
            PromptPreset.user_id == session.user_id,
            PromptPreset.is_active.is_(True),
        )
    )
    # ★ 这两条分支以前写重了（两个分支结果一模一样），这里合成一条。
    effective_row = None
    if bound is not None:
        effective = {**bound, "from": "session"}
        effective_row = db.get(PromptPreset, session.prompt_preset_id)
    elif active is not None:
        effective = {
            "id": active.id,
            "name": active.name,
            "source": active.source_format,
            "from": "global_default",
        }
        effective_row = active

    # ---------------- 预设自带的正则脚本：界面要不要给「看美化」入口 ----------------
    # ★ 为什么由**后端**算：判据是"这份预设里有没有显示层脚本"，
    #   而这个判断要解析 extensions（1 MB 级别），不能让前端自己猜。
    #   前端只读这个字段决定显不显示按钮，规则只有一份。
    regex_view = _regex_view_state(effective_row)

    # ---------------- 内置守卫规则（永远是"追加"，所以单独报一份）----------------
    # ★ 为什么不混进 effective_preset：
    #   它会**同时**和用户的预设生效，塞进"生效的预设"这一个字段里，
    #   界面就没法说清"你绑的是 A，另外还叠加了系统规则 B"。
    guard = db.scalar(
        select(PromptPreset).where(
            PromptPreset.user_id == session.user_id,
            PromptPreset.is_builtin.is_(True),
        )
    )
    if guard is not None:
        from app.narrative import presets as presets_mod

        builtin_guard = {
            "id": guard.id,
            "name": guard.name,
            "from": "builtin",
            "min_reply_chars": presets_mod.min_reply_chars_of(
                presets_mod.from_config(guard.config)
            ),
        }
    else:
        # 还没生成可编辑副本 → 用的就是代码里的出厂内容；
        # 被用户删掉（墓碑位）→ 真的不生效，如实报 null。
        from app.narrative import presets as presets_mod

        owner = db.get(User, session.user_id)
        dismissed = bool(getattr(owner, "builtin_preset_dismissed", False)) if owner else False
        builtin_guard = (
            None
            if dismissed
            else {
                "id": None,
                "name": "内置守卫规则（出厂内容）",
                "from": "builtin_factory",
                "min_reply_chars": presets_mod.DEFAULT_MIN_REPLY_CHARS,
            }
        )

    if pure_chat:
        # ★ 纯聊天不套任何预设/守卫（提示词走「通用助手」分支，见 build_prompt）。
        #   这里必须如实报 null：否则界面会显示"生效预设：XX"，
        #   而实际根本没用到 —— 属于"预览/界面骗人"，本项目零容忍。
        bound = effective = builtin_guard = None

    # ---------------- 世界线组（对话分支）----------------
    # ★ 延迟导入：branch 模块要调用本模块的 delete_session / 取会话，
    #   模块顶层互相 import 会成环。这里在函数内 import，两边都能用。
    from app.narrative import branch as branch_mod

    branch_info = branch_mod.serialize_group(db, session)
    # 会话详情只需一份全局统计，不再额外查询轮数、token 总和与完整的推理正文。
    from app.narrative.summary import count_rounds, SummaryRow

    summary_rows = messages
    if messages_truncated:
        summary_rows = [SummaryRow(*row) for row in db.execute(
            select(Message.id, Message.role, Message.token_count)
            .where(Message.session_id == session.id).order_by(Message.id)
        )]
    rounds = count_rounds(summary_rows)
    history_tokens = sum(m.token_count or 0 for m in summary_rows)
    return SessionDetail(
        id=session.id,
        title=session.title,
        status=session.status,
        pure_chat=pure_chat,
        # ★ 世界线切换器靠它渲染；没开启分支时 enabled=False，
        #   界面据此完全不显示任何分支相关入口（默认不影响现有用户）
        branch=branch_info,
        character_card=card_reference(db, session.character_card_id),
        provider=provider,
        prompt_preset=bound,
        effective_preset=effective,
        regex_view=regex_view,
        builtin_guard=builtin_guard,
        rolling_summary=session.rolling_summary,
        # ★ 覆盖区间（第 X~Y 轮）：界面据此说明"这份前情提要管到哪儿"
        summary_coverage=summary_coverage(session),
        # ★ 记忆总结的开关/提醒状态：会话页据此渲染「该总结了」横幅与记忆面板
        memory_summary=_memory_summary_state(session, summary_rows, rounds),
        state=state_mod.load_state(session) or None,
        # ★ 状态栏格式：界面按它渲染（字段、类型、图标都由卡/世界书决定）。
        #   空 schema 也照传（字段为空数组），界面据此显示"该卡未定义状态栏格式"。
        state_schema=state_mod.effective_schema(session),
        # ★ 卡自带状态（第二状态存储）：作者自己写的状态块，界面默认优先显示它。
        #   与本系统那份 `state` **互不覆盖**，两边的数据都在。
        card_state=card_state_panel(db, session),
        # ★ VN 舞台：卡没开就传 null（界面据此隐藏「舞台」开关）
        vn=vn_stage,
        # ★ 翻译面板：设置 + 可选项 + 已译条数 / 花掉的 token
        translate=translate_state(db, session, messages),
        message_count=session.message_count,
        # ★ 轮次（一问一答算一轮；口径与 summary.count_rounds 一致）。
        #   按**整条会话**算，不受 messages 被截断影响。
        round_count=rounds,
        history_tokens=history_tokens,
        reported_tokens=session.reported_tokens,
        # ★ 这一轮是不是**正在生成**（可能发生在后台：用户切走了，服务端继续写完）。
        #   界面据此显示"AI 正在写这条回复…"并轮询，而不是让用户看到
        #   "自己那句话孤零零摆在那里"（那是 2026-10-13 反馈的故障现象）。
        generating=streaming.is_generating(session.id),
        total_tokens=session.total_tokens,
        last_active_at=session.last_active_at,
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=[serialize_message(m) for m in messages],
        messages_total=messages_total,
        messages_truncated=messages_truncated,
        prompt=prompt,
        warnings=_session_warnings(session),
    )


# ==================================================================
#  新建
# ==================================================================
def resolve_character_card(db: Session, user_id: int, card_id: int) -> CharacterCard:
    """建会话时选卡：自己的卡或**别人公开的卡**都能用。

    能看不等于能改 —— 这个区别由 character_card_service 保证（这里只是复用）。
    """
    return character_card_service.get_readable_card(db, user_id, card_id)


def resolve_provider_id(
    db: Session, user_id: int, provider_id: int | None
) -> int | None:
    """确定会话用哪个模型配置。

    不传时回落到该用户的**默认模型**；一个配置都没有时返回 None
    （会话照样能建起来，用户配好模型再回来聊即可）。
    """
    if provider_id is not None:
        # 越权检查：别人的配置一律 404（与模型配置模块的规则一致）
        row = provider_service.get_owned_provider(db, user_id, provider_id)
        return row.id

    default_row = db.scalar(
        select(LLMProvider)
        .where(LLMProvider.user_id == user_id)
        .order_by(LLMProvider.is_default.desc(), LLMProvider.id)
        .limit(1)
    )
    return default_row.id if default_row is not None else None


def pick_greeting(card: CharacterCard, greeting_index: int | None) -> str:
    """选开场白：默认用 greeting，greeting_index 指定时用备选里的那一条。

    ★ 备选开场白（alternate_greetings）是角色卡 V2 规范里的字段，
      对应界面上的「换一个开头」。索引越界时报 400 而不是静默回落到默认 ——
      静默回落会让用户以为"备选开场白没生效"，白白排查半天。
    """
    if greeting_index is None:
        return (card.greeting or "").strip()

    alternates = [g for g in (card.alternate_greetings or []) if str(g).strip()]
    if greeting_index >= len(alternates):
        raise BadRequestError(
            f"备选开场白只有 {len(alternates)} 条，取不到第 {greeting_index + 1} 条",
            detail={"greeting_index": greeting_index, "available": len(alternates)},
        )
    return str(alternates[greeting_index]).strip()


def default_title(card: CharacterCard | None) -> str:
    """会话默认标题。

    ★ 没有角色卡时用「纯聊天 · 时间」：这类会话是本项目的一个刻意入口
      （不掺角色，用来快速验证 API 是否正常、或就是想直接聊天）。
    """
    if card is None:
        return f"纯聊天 · {now():%Y-%m-%d %H:%M}"
    return f"{card.name} · {now():%Y-%m-%d %H:%M}"


def create_session(db: Session, user_id: int, payload) -> NarrativeSession:
    """建一个会话，并把角色卡的开场白写成第一条 assistant 消息。

    ★ 为什么开场白要真的落库，而不是每次渲染时临时拼出来？
      因为它是**对话的一部分**：模型后续的回复是基于它生成的，
      上下文裁剪时也会把它当历史消息参与计算。临时拼装会导致
      "界面看到的"与"模型看到的"不一致，出问题时极难排查。

    ★ `character_card_id` 允许为空 —— 那就是**纯聊天会话**（无角色）：
      不写开场白、不装人设、不注入状态协议，提示词走"通用助手"那一条装配分支
      （见 app/narrative/prompt_builder.py）。它同时也是异构适配层的验收台：
      换任意 API / 协议 / 参数都能立刻看到真实效果。
    """
    if payload.character_card_id is None:
        if payload.greeting_index is not None:
            raise BadRequestError(
                "纯聊天会话没有开场白，不能指定 greeting_index"
                "（备选开场白是角色卡的字段）"
            )
        card = None
    else:
        card = resolve_character_card(db, user_id, payload.character_card_id)
    # ★ 世界书也要取出来：状态栏格式的**第二来源**就在它里面（约定式条目，
    #   见 state_schema.find_book_schema_entry），没有它这张卡的定义就解析不出来。
    book = (
        db.get(WorldBook, card.world_book_id) if card is not None and card.world_book_id else None
    )
    provider_id = resolve_provider_id(db, user_id, payload.llm_provider_id)
    # 必须在落库前核对归属，避免绑定失败却多出一个空会话。
    if payload.prompt_preset_id is not None:
        from app.services import prompt_preset_service

        prompt_preset_service.get_preset(db, user_id, payload.prompt_preset_id)

    session = NarrativeSession(
        prompt_preset_id=payload.prompt_preset_id,
        user_id=user_id,
        character_card_id=card.id if card is not None else None,
        llm_provider_id=provider_id,
        kind="story" if card is not None else "chat",
        title=(payload.title or "").strip() or default_title(card),
        status="active",
        message_count=0,
        total_tokens=0,
        # 创建也是一次活动。空时间会把新会话排在所有聊过的旧会话之后。
        last_active_at=now(),
    )
    db.add(session)
    # 先 flush 拿到自增主键，才能把开场白挂在它下面
    db.flush()

    if card is None:
        # 纯聊天：没有开场白、没有初始状态，直接落库收工
        db.commit()
        db.refresh(session)
        logger.info(
            "新建纯聊天会话 | user_id={} session_id={} provider_id={}",
            user_id,
            session.id,
            provider_id,
        )
        return session

    # ---------------- 状态栏格式：从卡 / 世界书解析一次并落库 ----------------
    # ★ 用户指出的设计错误：以前字段是**全套写死**的（hp/inventory/location/quests），
    #   于是没声明过 HP 的卡（魔法少女 / 魔女裁判）也显示 `HP 100/100`。
    #   现在字段由卡说话：卡 extensions.hne.state_schema > 世界书「[状态栏]」条目 >
    #   卡 initial_state 的顶层键 > 空（没定义就不注入协议、状态栏显示"未定义"）。
    # ★ 解析一次并落库（而不是每轮现算）：提示词与界面状态栏必须永远一致，
    #   否则用户改了卡之后，老会话的历史状态会与显示格式对不上。
    schema, schema_notes = state_schema_mod.resolve_schema(card, book)
    # ★ VN 模式：卡声明了"表情 → 立绘"就必须有对应的状态字段，否则立绘永远不会变。
    #   作者自己定义过就尊重他（见 vn.ensure_expression_field），没定义就补一个，
    #   并把可选表情写进字段描述 —— 模型于是知道该填哪些词，而不是瞎写。
    vn_config, vn_notes = vn_mod.normalize(vn_mod.extension_of(card))
    schema_notes = list(schema_notes) + vn_mod.ensure_expression_field(schema, vn_config)
    for note in vn_notes:
        logger.info("VN 配置提醒 | card_id={} note={}", card.id, note)
    state_mod.save_schema(session, schema)
    for note in schema_notes:
        logger.info("状态栏格式解析提醒 | session_id={} note={}", session.id, note)
    logger.info(
        "会话状态栏格式 | session_id={} source={} fields={}",
        session.id,
        schema.get("source") or "none",
        state_schema_mod.field_names(schema),
    )

    # ---------------- 初始状态：让状态栏从第一轮就亮起来 ----------------
    # ★ 用户验收时的原话："状态栏应该每一轮都输出，哪怕情况没有变化。"
    #   而"等模型第一轮吐状态块"是靠不住的：模型完全可能漏掉格式要求，
    #   于是用户从头到尾只看到空状态栏，还以为功能没做。
    #   所以卡片可以**自带**初始状态，两条路都支持：
    #     1. extensions.hne.initial_state —— 本项目的规范位置（推荐，界面里看不到原始 JSON）
    #     2. 开场白正文里自带 <state> 块 —— 老卡/别的工具导出的卡也常见，
    #        解析后**必须从正文里剥掉**，否则用户会看到一串 JSON
    # ★ 空 schema（这张卡没定义状态栏）时两条路都不走：不解析、不落库，
    #   但开场白里的 <state> 块仍然要剥掉（绝不能让用户看到原始 JSON）。
    extra = card.extra_data if isinstance(card.extra_data, dict) else {}
    hne_ext = (extra.get("extensions") or {}).get("hne") if isinstance(extra, dict) else None
    raw_initial = hne_ext.get("initial_state") if isinstance(hne_ext, dict) else None
    if isinstance(raw_initial, dict) and raw_initial:
        initial_state, _init_notes = state_mod.normalize(raw_initial, None, schema)
        if initial_state:
            state_mod.save_state(session, initial_state)

    greeting = pick_greeting(card, payload.greeting_index)
    if greeting:
        # token 数用估算值：开场白没有经过模型调用，拿不到真实用量。
        # 这与用户消息的处理方式一致（详见 engine.save_user_message）。
        from app.narrative.context_manager import estimate_tokens

        # 开场白里若自带状态块：剥掉（别让用户看到 JSON），并作为初始状态落库。
        # notify_missing=False：开场白没有状态块是常态，不该弹提醒。
        greeting_cards: list[dict[str, Any]] = []
        greeting, _greeting_notes = state_mod.apply_reply(
            session,
            greeting,
            schema=schema,
            notify_missing=False,
            card_sink=greeting_cards,
        )

        # 开场白里也可以掷骰（卡作者想给一个随机开局时）：与回复走同一套结算，
        # 标签绝不能让用户看到；没有启用骰子插件时只剥标签、不掷。
        dice_spec = plugin_runtime.dice_spec(plugin_service.load_enabled(db, session.user_id))
        greeting, greeting_rolls = dice_mod.resolve_model_rolls(greeting, dice_spec)

        message = Message(
            session_id=session.id,
            role="assistant",
            content=greeting,
            token_count=estimate_tokens(greeting),
            model_name=None,
            rolls_json=dice_mod.dumps(
                greeting_rolls,
                show_detail=bool(dice_spec.get("show_detail", True)) if dice_spec else True,
            ),
        )
        db.add(message)
        session.message_count = 1
        # ★ 开场白里带的**卡自带状态块**：与这条开场白在同一个事务里写进第二存储。
        #   以前它被剥掉就丢了 —— 而那正是卡作者在开场白里声明的初始状态。
        if greeting_cards:
            db.flush()
            previous = card_state_mod.latest(session.id, db=db)
            diff = card_state_mod.diff_fields((previous or {}).get("value"), greeting_cards[0].get("value"))
            card_state_mod.save(
                db,
                session,
                greeting_cards[0],
                message_id=message.id,
                drift=diff if any(diff.values()) else None,
            )

    db.commit()
    db.refresh(session)
    logger.info(
        "新建叙事会话 | user_id={} session_id={} card_id={} provider_id={}",
        user_id,
        session.id,
        card.id,
        provider_id,
    )
    return session


# ==================================================================
#  修改 / 删除
# ==================================================================
def update_session(db: Session, user_id: int, session_id: int, payload) -> NarrativeSession:
    """改会话（PATCH 语义）。

    ★ 用 model_fields_set 区分「没提交」与「提交了 null」：
      title 是必填字段，传 null 视为"不修改"（与角色卡/世界书的约定一致）。
    """
    session = get_owned_session(db, user_id, session_id)
    submitted = payload.model_fields_set

    if "title" in submitted and payload.title:
        session.title = payload.title.strip()

    if "status" in submitted and payload.status:
        session.status = payload.status
        # ★ 归档 / 恢复必须**整组一起**（用户 2026-10-13 的要求：主线与平行世界
        #   放在一起管理）。为什么不做就会出事：
        #   会话列表只显示组内序号最小的那条线（平行线从「世界线」切换器进入），
        #   若只归档主线而平行线仍是 active，平行线在"进行中"里被过滤掉、
        #   在"已归档"里又因为序号不为 0 被过滤掉 —— 于是它**两个标签页都找不到**，
        #   成了一个打不开的孤儿。
        for sibling in branch_mod.group_sessions(db, session):
            if sibling.id != session.id:
                sibling.status = payload.status

    if "character_card_id" in submitted and payload.character_card_id is not None:
        # 换卡只影响**之后**的提示词，已经落库的历史消息不动 ——
        # 否则用户换个角色，整段对话的语气就断成两截了
        card = resolve_character_card(db, user_id, payload.character_card_id)
        session.character_card_id = card.id

    if "llm_provider_id" in submitted and payload.llm_provider_id is not None:
        session.llm_provider_id = resolve_provider_id(
            db, user_id, payload.llm_provider_id
        )

    # 提示词预设：能显式清空（回到"用全局默认预设"），所以这里**不能用
    # "is not None" 判断** —— 传 null 的语义就是"解绑"。
    if "prompt_preset_id" in submitted:
        if payload.prompt_preset_id is None:
            session.prompt_preset_id = None
        else:
            from app.services import prompt_preset_service

            preset = prompt_preset_service.get_preset(
                db, user_id, payload.prompt_preset_id
            )
            session.prompt_preset_id = preset.id

    db.commit()
    db.refresh(session)
    logger.info("更新叙事会话 | user_id={} session_id={}", user_id, session_id)
    return session


def delete_session(db: Session, user_id: int, session_id: int) -> int:
    """删除会话（连同消息）。

    返回被一并删除的消息条数，供接口拼提示语。

    ★ 3.9 起还要清掉这个会话在向量库里的长期记忆。
      ChromaDB 不是事务性的：数据库删干净了、向量库里还留着，
      下次检索就会召回"幽灵记忆"（内容在，但对话记录里根本找不到）——
      这是本步骤最容易出事的地方，所以清理写在这里、并把失败情况记进日志。
    """
    session = get_owned_session(db, user_id, session_id)
    message_count = session.message_count or 0
    # ★ 记下它的世界线组，删完之后要重排剩下的线（见下面的说明）
    group_id = session.branch_group_id
    # ★ 生图文件不是数据库事务的一部分：先收引用，提交后 best-effort 删。
    #   不删的话，删会话只删了数据库里的 URL，磁盘上的图片会永远留下。
    stale_images = [
        imagegen_service.load_images(row)
        for row in db.scalars(
            select(Message).where(Message.session_id == session.id)
        ).all()
    ]
    # messages.session_id 的外键是 ON DELETE CASCADE + relationship 的
    # cascade="all, delete-orphan"，所以能自动删干净（这一点由测试真删一次验证）
    db.delete(session)
    db.commit()
    timeline.remove_unreferenced(db, stale_images)
    logger.info(
        "删除叙事会话 | user_id={} session_id={} messages={}",
        user_id,
        session_id,
        message_count,
    )
    # ★ 删掉一条世界线后，把同组剩下的线**重新编号**（一定让最低的那条变成 0）。
    #   为什么必须做：会话列表只显示序号为 0 的线，平行线靠切换器进入。
    #   如果删掉的是主线（序号 0），平行线（序号 1）会变成"列表里看不到、
    #   也没有任何入口"的孤儿 —— 用户以为整个故事都没了。
    #   重排之后幸存者变成 0，自动回到会话列表里。
    if group_id is not None:
        _reindex_branch_group(db, user_id, int(group_id), exclude_id=session_id)
    # 先落库成功、再清向量库；向量库失败不回滚（对话记录已经删了，不该因此报错）
    from app.narrative import memory as memory_mod

    memory_mod.forget_session(user_id, session_id)
    return message_count


def _reindex_branch_group(
    db: Session, user_id: int, group_id: int, *, exclude_id: int | None = None
) -> None:
    """把同一个世界线组里的线按 id 升序重排 `branch_index`（0,1,2…）。

    ★ 只动 `branch_index`，不碰任何消息与其它字段；`exclude_id` 用来跳过
      刚刚被删掉的那条（此时它已经不在库里了，留着参数是为了测试能单独验证）。
    """
    rows = list(
        db.scalars(
            select(NarrativeSession)
            .where(
                NarrativeSession.user_id == user_id,
                NarrativeSession.branch_group_id == group_id,
            )
            .order_by(NarrativeSession.id)
        ).all()
    )
    rows = [r for r in rows if exclude_id is None or r.id != exclude_id]
    # ★ 组里只剩一条线时，把组标记也清掉：它已经不再是"平行世界"了，
    #   留着 group_id 会让它继续走"只显示序号 0"这条特殊规则（虽然序号 0 也显示），
    #   但语义上更干净的是"这就是一条普通会话"。
    if len(rows) <= 1:
        for row in rows:
            row.branch_index = 0
            row.branch_group_id = None
            row.branch_label = None
            row.branch_from_message_id = None
        db.commit()
        return
    for i, row in enumerate(rows):
        row.branch_index = i
    db.commit()


# ==================================================================
#  单条消息的撤回 / 编辑 / 重新生成（支持界面上「后悔了」这类操作）
# ==================================================================
def get_owned_message(db: Session, session: NarrativeSession, message_id: int) -> Message:
    """取会话里的一条消息；不属于这个会话时 404。

    ★ 这里必须校验 session_id，不能只按主键取：
      消息 id 是全局自增的，只按 id 取就等于允许用户操作**别人会话里的消息**。
    """
    row = db.scalar(
        select(Message).where(
            Message.id == message_id, Message.session_id == session.id
        )
    )
    if row is None:
        raise NotFoundError(
            "消息不存在", detail={"message_id": message_id, "session_id": session.id}
        )
    return row


def depth_of_message(
    db: Session, session: NarrativeSession, message: Message
) -> int:
    """这条消息的"深度"：**它后面还有几条非 system 消息**（最后一条 = 0）。

    ★ 口径与酒馆一致（script.js:4504 `coreChat.length - index - 1`），
      也与 `tavern_regex.apply_to_plan` 里算 depth 的方式一致。
      两者必须一致，否则"装配时跑的正则"与"界面看到的美化"会按不同深度判断，
      出现"同一条消息在两个地方表现不同"的怪现象。

    ★ 为什么用 count 而不是把整个列表读出来：一条长会话可能有几千条，
      为了算一个下标去全量加载不值得。
    ★ 只数 **非 system** 消息：酒馆的深度是在 `coreChat`（已滤掉 system）上算的
      （script.js:4496 `chat.filter(x => !x.is_system)`）。
      把 system 也算进来的话，深度会整体偏大，`minDepth`/`maxDepth` 那几条
      正则就会在错误的层数上生效。
    """
    later = db.scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.session_id == session.id,
            Message.id > message.id,
            Message.role != "system",
        )
    ) or 0
    return int(later)


def delete_messages_from(
    db: Session, session: NarrativeSession, *, after_message_id: int | None, inclusive: bool = False
) -> int:
    """编辑和撤回按同一边界处理，消息和状态在同一事务中提交。"""
    history = list(db.scalars(select(Message).where(
        Message.session_id == session.id
    ).order_by(Message.id)))
    cut = next((i for i, m in enumerate(history) if m.id == after_message_id), None)
    if cut is None and after_message_id is not None:
        raise NotFoundError("找不到这条发言")
    index = 0 if cut is None else cut + int(not inclusive)
    prefix, targets = history[:index], history[index:]
    if not targets:
        session.total_tokens = sum(m.token_count or 0 for m in prefix)
        db.commit()
        return 0
    checkpoint = history[cut].checkpoint_json if cut is not None else None
    stale, removed = timeline.truncate(db, session, prefix, targets, checkpoint)
    db.commit()
    timeline.after_commit(db, session, stale, removed)
    return len(targets)


def find_last_user_message(db: Session, session_id: int) -> Message | None:
    """取这个会话里最后一条 user 消息（重新生成以它为锚点）。"""
    return db.scalar(
        select(Message)
        .where(Message.session_id == session_id, Message.role == "user")
        .order_by(Message.id.desc())
        .limit(1)
    )


def find_previous_user_message(
    db: Session, session_id: int, before_message_id: int
) -> Message | None:
    """取 `before_message_id` **之前**最近的一条 user 消息。

    ★ 用途：重新生成**某一条角色回复**时，用来提问的不是那条回复本身，
      而是它前面那条用户消息 —— 老代码混用了这两个 id，把已经删掉的
      assistant 回复当成"用户说的话"喂给模型，导致重新生成没有输出。
    """
    return db.scalar(
        select(Message)
        .where(
            Message.session_id == session_id,
            Message.role == "user",
            Message.id < int(before_message_id),
        )
        .order_by(Message.id.desc())
        .limit(1)
    )


def retract_from_message(db: Session, user_id: int, session_id: int, message_id: int) -> dict:
    """撤回：删掉指定的那条 user 消息**及其之后的全部消息**。

    ★ 允许撤回任意一条 user 消息，而不只是最后一条。
      理由：中间那句话写错了同样该能改（这是聊天软件的通用预期），
      而"删掉它之后的内容"是必须的 —— 那些回复都是基于原话生成的，
      留着就会出现"角色在回答一个不存在的问题"。
      代价是后面的剧情会丢，所以界面上必须**先确认、并说清删几条**。
    """
    session = get_owned_session(db, user_id, session_id)
    message = get_owned_message(db, session, message_id)
    if message.role != "user":
        raise BadRequestError(
            "只能撤回你自己说的话（角色的回复请用「重新生成」）",
            detail={"message_id": message_id, "role": message.role},
        )

    content = message.content
    deleted = delete_messages_from(
        db, session, after_message_id=message.id, inclusive=True
    )
    return {
        "deleted_messages": deleted,
        "retracted_content": content,
        "message_count": session.message_count,
        "total_tokens": session.total_tokens,
    }


def apply_message_edit(message: Message, text: str) -> None:
    """在调用者的事务中同步更新正文，清掉旧正文才有的附属信息。"""
    from app.narrative.context_manager import estimate_tokens

    message.content = text
    message.token_count = estimate_tokens(text)
    message.translation_json = None
    message.rolls_json = None
    message.request_key = None


def update_user_message(
    db: Session, user_id: int, session_id: int, message_id: int, content: str
) -> dict:
    """改写一条用户消息，并删掉它之后的全部消息（编辑后重发用）。

    ★ 只允许改 user 消息：assistant 回复是模型产物，
      改它等于伪造历史，而且改了之后模型会以为那是自己说过的话。
    """
    session = get_owned_session(db, user_id, session_id)
    message = get_owned_message(db, session, message_id)
    if message.role != "user":
        raise BadRequestError(
            "只能编辑你自己说的话（角色回复请用「重新生成」）",
            detail={"message_id": message_id, "role": message.role},
        )

    text = (content or "").strip()
    if not text:
        raise BadRequestError("消息内容不能只有空白字符")

    apply_message_edit(message, text)

    deleted = delete_messages_from(db, session, after_message_id=message.id)
    return {
        "message": serialize_message(message),
        "deleted_messages": deleted,
        "message_count": session.message_count,
        "total_tokens": session.total_tokens,
    }
