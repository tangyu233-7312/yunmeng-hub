"""叙事会话与对话接口。

==================== 接口一览 ====================
    POST   /narrative/sessions                     建会话（写入角色卡开场白）
    GET    /narrative/sessions                     会话列表（按最后活跃时间倒序）
    GET    /narrative/sessions/{id}                会话详情（含消息历史）
    PATCH  /narrative/sessions/{id}                重命名 / 归档 / 换卡换模型
    DELETE /narrative/sessions/{id}                删除（级联删消息）
    POST   /narrative/sessions/{id}/messages       发一条用户消息（非流式）
    POST   /narrative/sessions/{id}/stream         发一条用户消息（SSE 流式）★
    POST   /narrative/sessions/{id}/regenerate     重新生成最后一条回复（SSE 流式）
    PATCH  /narrative/sessions/{id}/messages/{mid} 编辑你说过的一句话（删掉其后内容）
    POST   /narrative/sessions/{id}/messages/{mid}/retract  撤回最后一轮
    GET    /narrative/sessions/{id}/memories        查看这个会话的长期记忆（3.9）
    POST   /narrative/sessions/{id}/memories        记住一条内容（3.9）
    DELETE /narrative/sessions/{id}/memories        清空这个会话的长期记忆（3.9）
    DELETE /narrative/memories                      清空我的全部长期记忆（3.9）

流式请求由浏览器通过 POST 发送正文，兼容 GET 仅供旧客户端使用。
发送前取得会话写入权。异步 SSE 生成器在线程池中推进同步模型调用。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy import case, delete, func, select
from fastapi.responses import StreamingResponse
from loguru import logger
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, DbSession
from app.core.context import get_request_id
from app.core.exceptions import (
    AppException,
    BadRequestError,
    ConflictError,
    MemoryStoreError,
    NotFoundError,
)
from app.db.models import LLMProvider, Message, NarrativeSession, StoryFact
from app.db.mysql import session_scope
from app.schemas.common import ApiResponse, Page
from app.schemas.narrative import (
    BranchForkRequest,
    BranchForkResult,
    BranchRename,
    BranchToggle,
    BranchToggleResult,
    MemoryFactCreate,
    MemoryHitOut,
    MemoryListOut,
    MessageCreate,
    MessageEditResult,
    MessageSearch,
    MessageUpdate,
    PromptInfo,
    RetractResult,
    SendResult,
    SessionBrief,
    SessionContextInfo,
    SessionCreate,
    SessionDetail,
    MemoryAnchorsUpdate,
    SessionStateUpdate,
    SummarySettingsUpdate,
    SessionUpdate,
    TranslateSettingsUpdate,
)
from app.narrative import display, engine, memory
from app.narrative.npc_profiles import Network
from app.narrative import anchors as anchors_mod
from app.narrative import branch as branch_mod
from app.narrative import state as state_mod
from app.narrative import summary as summary_mod
from app.narrative import translate as translate_mod
from app.narrative import sessions as session_service
from app.narrative import streaming, story_memory, npc
from app.narrative.game import core as game_core
from app.narrative.game import service as game_service
from app.narrative.game.rules import Rules as GameRules
from app.services import plugin_service

router = APIRouter()


def _reserve(session_id: int, db: DbSession, current_user: CurrentUser, request: Request):
    """先校验归属，再原子占位。请求依赖在流关闭、启动失败或取消时释放。"""
    session_service.get_owned_session(db, current_user.id, session_id)
    generating = request.url.path.endswith(("/stream", "/regenerate", "/messages", "/rewrite"))
    rs = streaming.register(session_id, "写入对话" if generating else "更新存档")
    try:
        yield rs
    finally:
        rs.finished.set()
        streaming.unregister(rs)


Reservation = Annotated[streaming.RunningGeneration, Depends(_reserve, scope="request")]
RequestKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=80)]


@router.get("/sessions/{session_id}/game", summary="读取本局玩法和进度")
def game_view(
    session_id: int, db: DbSession, current_user: CurrentUser, resources: bool = True,
) -> ApiResponse[dict]:
    row = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(game_service.view(row, resources=resources))


@router.get("/sessions/{session_id}/game/discoveries",summary="分页查找本局的世界档案")
def world_discoveries(
    session_id:int, db:DbSession,current_user:CurrentUser,
    q:str=Query("",max_length=100),kind:str=Query("",max_length=12),
    before:int|None=Query(None,ge=0,le=9223372036854775807),limit:int=Query(32,ge=1,le=64)
) -> ApiResponse[dict]:
    from app.narrative.game.archive import browse
    row=session_service.get_owned_session(db,current_user.id,session_id)
    return ApiResponse.ok(browse(db,row,q=q,kind=kind,before=before,limit=limit))


@router.post("/sessions/{session_id}/game", summary="执行游戏行动或存读档")
def game_command(session_id: int, payload: game_service.Command, db: DbSession,
                 current_user: CurrentUser, reservation: Reservation) -> ApiResponse[dict]:
    row = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(game_service.command(db, row, payload))


@router.get("/game/schema", summary="角色卡游戏规则 JSON Schema")
def game_schema(current_user: CurrentUser) -> ApiResponse[dict]:
    return ApiResponse.ok(GameRules.model_json_schema())


@router.post("/game/check", summary="检查草稿的开局和可执行操作，不创建会话")
def check_game(payload: game_service.Draft, current_user: CurrentUser) -> ApiResponse[dict]:
    return ApiResponse.ok(game_service.check_opening(payload))


# ==================================================================
#  SSE 事件拼装
# ==================================================================
def sse_event(event: str, data) -> str:
    """把一条事件编码成 SSE 报文。

    ★ 必须是「两个换行」结尾 —— SSE 规范里空行才代表一条事件结束。
      少一个换行会让浏览器把下面几条事件粘成一条，前端只能拿到残缺数据。
    """
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def error_event_payload(exc: BaseException) -> dict:
    """把异常转成 error 事件的负载。

    ★ 复用 AppException 自己的 code / message / status_code 与 detail，
      与全局异常处理器（app/core/exceptions.py）保持**同一套语义** ——
      否则同一个错误在非流式下是一个样子、流式下又是另一个样子，
      前端得写两套判断，用户看到的提示也会不一致。
    """
    if isinstance(exc, AppException):
        return {
            "code": exc.code,
            "message": exc.message,
            "status": exc.status_code,
            "detail": exc.detail,
            "request_id": get_request_id(),
        }
    logger.exception("流式对话出现未预期异常")
    return {
        "code": "INTERNAL_ERROR",
        "message": "服务器内部错误",
        "status": 500,
        "detail": None,
        "request_id": get_request_id(),
    }


# ==================================================================
#  会话 CRUD
# ==================================================================
@router.post(
    "/sessions",
    status_code=status.HTTP_201_CREATED,
    summary="新建叙事会话",
    response_model=ApiResponse[SessionDetail],
)
def create_session(
    payload: SessionCreate, db: DbSession, current_user: CurrentUser
) -> ApiResponse[SessionDetail]:
    """建会话：选一张角色卡（自己的或别人公开的）+ 一个模型配置。

    ★ 角色卡的开场白会被写成**第一条 assistant 消息**，
      这样用户一进来就看到角色先开口，而不是一片空白等自己先说话。

    不传 llm_provider_id 时自动用你的默认模型；一个模型配置都没有时
    会话照样会建起来（只是暂时没法对话），界面会给出提醒。
    """
    session = session_service.create_session(db, current_user.id, payload)
    messages, total, truncated = session_service.get_messages(db, session.id)
    detail = session_service.serialize_detail(
        db,
        session,
        messages=messages,
        messages_total=total,
        messages_truncated=truncated,
        prompt=_prompt_preview(db, session),
    )
    return ApiResponse.ok(detail, message="会话已创建")


@router.get(
    "/sessions",
    summary="列出叙事会话",
    response_model=ApiResponse[Page[SessionBrief]],
)
def list_sessions(
    db: DbSession,
    current_user: CurrentUser,
    status_filter: Annotated[
        str,
        Query(
            alias="status",
            pattern="^(active|archived|all)$",
            description="active 进行中 / archived 已归档 / all 全部",
        ),
    ] = "active",
    q: str | None = Query(default=None, max_length=100, description="按标题搜索"),
    limit: int = Query(default=session_service.DEFAULT_LIMIT, ge=1, le=session_service.MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
) -> ApiResponse[Page[SessionBrief]]:
    """分页列出会话（按最后活跃时间倒序）。

    ★ 列表是**精简结构**：不带消息正文，只带最后一条的预览。
      一个聊了几百轮的会话，正文可能有几 MB，全带上列表就废了。
    """
    items, total = session_service.list_sessions(
        db,
        current_user.id,
        status=None if status_filter == "all" else status_filter,
        q=q,
        limit=limit,
        offset=offset,
    )
    return ApiResponse.ok(
        Page.create(items, total=total, limit=limit, offset=offset),
        message=f"共 {total} 个会话",
    )


def _prompt_preview(db: Session, session) -> PromptInfo:
    """按当前设定构建一次提示词，但**不调用模型**。

    用途是界面上的「查看提示词」：用户能看到自己写的人设与设定
    到底以什么形式发给了模型，这是排查"为什么模型不按设定说话"的唯一办法。

    ★ 3.9 起必须走 **engine.build_session_prompt**，与真正发请求时用的是同一条路径：
      否则预览会显示"注入了全部世界书条目"，而实际只注入命中的那几条 ——
      用户会拿着这份不一致的预览去排查一个根本不存在的问题。
    """
    card, book = engine.load_card_and_book(db, session)
    history = engine.load_history(db, session.id)
    pov = npc.prepare(db, session, session, card, history, npc.settings(session))
    isolated=bool(pov and pov.isolate)
    if isolated:
        history=pov.history
    story = story_memory.recall(db, session, history, card=card,pov=pov)
    # ★ 被「剧情总结」覆盖的那一块**不会**逐条发给模型（它们由前情提要代表），
    #   所以预览也必须把它们去掉 —— 否则预览里能看到、真实请求里没有，
    #   又是一次"预览与实际不一致"。
    visible_ids = {m.id for m in history}
    if not isolated:
        history = summary_mod.filter_uncovered(session, history)
    # ★ 预设也要一起带上：不带的话预览会显示"内置装配"，
    #   而真正发请求时用的是预设 —— 又是一次"预览与实际不一致"。
    preset_row, preset_config = engine.resolve_preset(db, session)
    built = engine.build_session_prompt(
        isolated=isolated,
        visible_ids=visible_ids,
        user_id=session.user_id,
        session_id=session.id,
        card=card,
        book=book,
        history=history,
        preset=preset_row,
        preset_config=preset_config,
        user_name=engine.current_user_name(db, session.user_id),
        # ★ 状态也必须出现在预览里：否则"预览没有状态、实际发了状态"，
        #   又是一次预览与实际不一致（本项目对这条零容忍）。
        #   纯聊天没有状态协议；卡没定义状态栏时 render_for_prompt 返回空串
        #   （预览里也就不该出现一套它没用过的字段）。
        state_block=(
            ""
            if session_service.is_pure_chat(session)
            else (
                pov.projected_state(session)
                if isolated
                else state_mod.render_for_prompt(session)
            )
        ),
        state_schema=state_mod.effective_schema(session),
        # ★ 锚点也要出现在预览里，否则"预览没有锚点、实际发了锚点"又是一次不一致
        anchors_block=(
            ""
            if session_service.is_pure_chat(session)
            else ("" if isolated else anchors_mod.render_block(session))
            + (pov.prompt() if pov else "")
            + story.prompt
            + game_core.context(session)
        ),
        # ★ 翻译中间件的输出语言要求也要出现在预览里（否则"预览没有、实际发了"）
        translate_hint=translate_mod.prompt_hint(translate_mod.load_settings(session)),
        # ★ 插件同理：正则替换 / 提示词注入只作用于"发给模型的内容"，
        #   预览必须看到同样的结果，否则用户会以为插件没生效（或反过来）。
        plugins=plugin_service.load_enabled(
            db, session.user_id, kinds=plugin_service.PROMPT_KINDS
        ),
        pure_chat=session_service.is_pure_chat(session),
    )
    info = PromptInfo.model_validate(built.prompt.to_dict())
    # ★ 前情提要必须出现在预览里（它是真实请求的一部分，而且是最容易被忽略的一部分）
    coverage = session_service.summary_coverage(session)
    if coverage and (session.rolling_summary or "").strip():
        info.warnings.append(
            f"本轮已启用「前情提要」（覆盖第 {coverage['from_round']}~"
            f"{coverage['to_round']} 轮）：被覆盖的消息不会逐条发送，"
            "它们的全文在「设置」对话框里可以看到。"
        )
    return info


@router.get(
    "/sessions/{session_id}",
    summary="查看会话详情",
    response_model=ApiResponse[SessionDetail],
)
def get_session(
    session_id: int,
    db: DbSession,
    current_user: CurrentUser,
    message_limit: int = Query(
        default=session_service.DEFAULT_MESSAGE_LIMIT,
        ge=1,
        le=session_service.MAX_MESSAGE_LIMIT,
        description="返回最近多少条消息（长会话不必一次全取）",
    ),
    with_prompt: bool = Query(default=True, description="是否附带提示词预览"),
) -> ApiResponse[SessionDetail]:
    """查看会话详情（含消息历史，默认最近 200 条）。

    别人的会话一律 404（会话是纯私密内容，没有"公开"这一说）。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    messages, total, truncated = session_service.get_messages(
        db, session_id, limit=message_limit
    )
    detail = session_service.serialize_detail(
        db,
        session,
        messages=messages,
        messages_total=total,
        messages_truncated=truncated,
        prompt=_prompt_preview(db, session) if with_prompt else None,
    )
    return ApiResponse.ok(detail)


@router.get("/sessions/{session_id}/prompt", summary="按需查看当前提示词")
def preview_prompt(session_id: int, db: DbSession, current_user: CurrentUser) -> ApiResponse[PromptInfo]:
    session = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(_prompt_preview(db, session))


@router.post("/sessions/{session_id}/messages/search", summary="在当前会话内查找消息原文")
def search_messages(
    session_id: int, payload: MessageSearch, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """按消息从新到旧返回片段，不检索译文、思考过程、系统消息和附件。"""
    session_service.get_owned_session(db, current_user.id, session_id, display_only=True)
    # SQLite 和 MySQL 的 instr 都按字符返回 1 起算的位置，% 和 _ 没有特殊含义。
    position = func.instr(Message.content, payload.query)
    # 只传回命中位置附近的文字，额外保留右侧一个字符判定是否还有下文。
    start = case((position > 56, position - 56), else_=1)
    snippet = func.substr(Message.content, start, position - start + len(payload.query) + 73)
    stmt = select(Message.id, Message.role, snippet, position).where(
        Message.session_id == session_id,
        Message.role.in_(("user", "assistant")),
        position > 0,
    )
    if payload.before_id is not None:
        stmt = stmt.where(Message.id < payload.before_id)
    limit = 20
    rows = db.execute(stmt.order_by(Message.id.desc()).limit(limit + 1)).all()
    items = []
    for mid, role, content, found in rows[:limit]:
        offset = min(56, found - 1)
        end = offset + len(payload.query)
        items.append({
            "id": mid,
            "role": role,
            "left": ("…" if found > 57 else "") + content[:offset],
            "match": content[offset:end],
            "right": content[end:end + 72] + ("…" if len(content) > end + 72 else ""),
        })
    return ApiResponse.ok({"items": items, "has_more": len(rows) > limit})


@router.get("/sessions/{session_id}/messages/{message_id}/context", summary="查看命中消息及其前后文")
def message_context(
    session_id: int, message_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    session_service.get_owned_session(db, current_user.id, session_id, display_only=True)
    m = Message
    base = select(m.id, m.role, m.content).where(
        m.session_id == session_id, m.role.in_(("assistant", "user"))
    )
    # 两个有界索引扫描。已删除、系统消息和其它会话的编号均不返回相邻内容。
    before = db.execute(base.where(m.id <= message_id).order_by(m.id.desc()).limit(3)).all()
    if not before or before[0].id != message_id:
        raise NotFoundError("消息不存在或已变更，请重新查找。")
    after = db.execute(base.where(m.id > message_id).order_by(m.id).limit(2)).all()
    return ApiResponse.ok({"items": [dict(row._mapping) for row in [*reversed(before), *after]]})


@router.get("/sessions/{session_id}/messages", summary="从指定消息向前翻页")
def earlier_messages(
    session_id: int, db: DbSession, current_user: CurrentUser,
    before_id: int = Query(gt=0, le=2**63 - 1), limit: int = Query(default=40, ge=1, le=200),
) -> ApiResponse[dict]:
    session_service.get_owned_session(db, current_user.id, session_id, display_only=True)
    rows = list(db.scalars(
        session_service.reading_query(session_id).where(Message.id < before_id).limit(limit + 1)
    ))
    return ApiResponse.ok({
        "items": [session_service.serialize_message(m) for m in reversed(rows[:limit])],
        "has_more": len(rows) > limit,
    })


@router.patch(
    "/sessions/{session_id}",
    dependencies=[Depends(_reserve, scope="request")],
    summary="修改会话",
    response_model=ApiResponse[SessionDetail],
)
def update_session(
    session_id: int,
    payload: SessionUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[SessionDetail]:
    """重命名 / 归档 / 换角色卡 / 换模型配置（PATCH 语义）。

    ★ 换角色卡只影响**之后**的提示词，已经落库的历史消息不会变 ——
      否则用户换个角色，整段对话的语气会断成两截。
    """
    session = session_service.update_session(db, current_user.id, session_id, payload)
    messages, total, truncated = session_service.get_messages(db, session_id)
    detail = session_service.serialize_detail(
        db,
        session,
        messages=messages,
        messages_total=total,
        messages_truncated=truncated,
        prompt=_prompt_preview(db, session),
    )
    return ApiResponse.ok(detail, message="会话已更新")


@router.delete(
    "/sessions/{session_id}",
    dependencies=[Depends(_reserve, scope="request")],
    summary="删除会话",
    response_model=ApiResponse[dict],
)
def delete_session(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """删除会话，连同它的全部消息一起删（外键 CASCADE）。

    ★ 3.9 起还会一并清掉这个会话在向量库里的**长期记忆**，
      否则会留下检索得到、却在对话记录里找不到的"幽灵记忆"。
    """
    deleted_messages = session_service.delete_session(db, current_user.id, session_id)
    return ApiResponse.ok(
        {"session_id": session_id, "deleted_messages": deleted_messages},
        message=f"会话已删除（连同 {deleted_messages} 条消息及其长期记忆）",
    )


# ==================================================================
#  长期记忆（3.9）
# ==================================================================
def _recall_or_raise(result) -> None:
    """用户在记忆面板里的主动操作，失败必须报错（不能像对话那样悄悄降级）。"""
    if getattr(result, "error", None):
        raise MemoryStoreError(
            "长期记忆检索失败（向量库或嵌入后端不可用）",
            detail={"reason": result.error},
        )


@router.post("/npc/validate", summary="校验可移植的人物档案与关系，不修改会话")
def validate_network(payload: Network, current_user: CurrentUser) -> ApiResponse[dict]:
    return ApiResponse.ok(payload.model_dump(exclude_none=True))


@router.get("/npc/schema", summary="通用人物配置结构")
def npc_schema(current_user: CurrentUser) -> ApiResponse[dict]:
    return ApiResponse.ok(npc.Settings.model_json_schema())


@router.get("/sessions/{session_id}/npc/social", summary="按观察者查阅关系和个人经历")
def npc_social_panel(
    session_id: int,
    db: DbSession,
    current_user: CurrentUser,
    actor: str = Query("", max_length=48),
    before: int | None = Query(None, gt=0, le=9223372036854775807),
) -> ApiResponse[dict]:
    from app.narrative import npc_social

    room = session_service.get_owned_session(db, current_user.id, session_id)
    pov = npc.overview(db, room)
    return ApiResponse.ok(npc_social.inspect(db, room, pov, actor, before))


@router.get("/sessions/{session_id}/npc", summary="人物视角设置和世界动态")
def npc_panel(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(npc.panel(db, room))


@router.put("/sessions/{session_id}/npc", summary="设置人物视角和离场活动")
def npc_options(
    session_id: int,
    payload: npc.Settings,
    db: DbSession,
    current_user: CurrentUser,
    reservation: Reservation,
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    if session_service.is_pure_chat(room):
        raise BadRequestError("人物视角只适用于角色卡")
    room.npc_settings_json = payload.model_dump_json()
    db.commit()
    return ApiResponse.ok(npc.panel(db, room))


@router.get("/sessions/{session_id}/story-memory", summary="查阅剧情与人物记忆")
def list_story_memory(
    session_id: int,
    db: DbSession,
    current_user: CurrentUser,
    q: str = Query("", max_length=100),
    before: int | None = Query(None, gt=0, le=9223372036854775807),
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(story_memory.browse(db, room, q, before))


@router.put("/sessions/{session_id}/story-memory", summary="设置剧情记忆整理模式")
def set_story_memory(
    session_id: int,
    payload: story_memory.Setting,
    db: DbSession,
    current_user: CurrentUser,
    reservation: Reservation,
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    if session_service.is_pure_chat(room):
        raise BadRequestError("剧情记忆适用于角色卡会话")
    room.story_memory_mode = payload.mode
    db.commit()
    return ApiResponse.ok({"mode": payload.mode})


@router.post(
    "/sessions/{session_id}/story-memory/from-message/{message_id}",
    summary="只整理选中的一轮历史对话",
)
def extract_old_memory(
    session_id: int,
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
    reservation: Reservation,
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    if session_service.is_pure_chat(room):
        raise BadRequestError("剧情记忆适用于角色卡会话")
    reply = session_service.get_owned_message(db, room, message_id)
    player = session_service.find_previous_user_message(db, room.id, reply.id)
    if (
        not player
        or reply.role != "assistant"
        or not reply.content.strip()
        or reply.content.endswith("（回复中断）")
        or reply.content == engine._ONLY_THINKING_PLACEHOLDER
    ):
        raise BadRequestError("请选择完整的角色回复，开场白与中断片段无法补记")
    if story_memory.already_recorded(db, room, reply.id):
        return ApiResponse.ok({"saved": 0, "notes": ["这轮已有记录，未重复调用模型"]})
    # 主动补记只使用选中那一轮，不让旧叙事修改今天的任务和记忆。
    ctx = story_memory.Recall(mode="all", query=player.content[:2000])
    with engine.summary_adapter(db, room, {}) as model:
        result = story_memory.extract(model, ctx, reply.content)
    notes = []
    saved = story_memory.persist(db, room, player, reply, result, notes)
    db.commit()
    return ApiResponse.ok({"saved": saved, "notes": notes})


@router.delete(
    "/sessions/{session_id}/story-memory/{row_id}", summary="忘记一件事及历次修订"
)
def forget_story_memory(
    session_id: int,
    row_id: int,
    db: DbSession,
    current_user: CurrentUser,
    reservation: Reservation,
) -> ApiResponse[dict]:
    room = session_service.get_owned_session(db, current_user.id, session_id)
    story_memory.forget(db, room, row_id)
    return ApiResponse.ok({"deleted": True})


def _memory_list_out(session, result, query: str) -> MemoryListOut:
    hits = [
        MemoryHitOut(
            memory_id=hit.memory_id,
            text=hit.text,
            similarity=round(hit.similarity, 4),
            kind=(hit.metadata or {}).get("kind"),
        )
        for hit in result.hits
    ]
    return MemoryListOut(query=query, hits=hits, total=len(hits))


@router.get(
    "/sessions/{session_id}/memories",
    summary="查看这个会话的长期记忆",
    response_model=ApiResponse[MemoryListOut],
)
def list_memories(
    session_id: int,
    db: DbSession,
    current_user: CurrentUser,
    q: str = Query(default="", max_length=1000, description="检索词；留空则随便看看"),
    limit: int = Query(default=20, ge=1, le=50),
) -> ApiResponse[MemoryListOut]:
    """检索这个会话的长期记忆。

    ★ 不设相似度门槛：用户自己翻记忆时，宁可多看到几条，
      也不该出现"我明明记得聊过，却什么都搜不到"的困惑。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    result = memory.list_memories(
        user_id=current_user.id, session_id=session.id, query=q, top_k=limit
    )
    _recall_or_raise(result)
    return ApiResponse.ok(
        _memory_list_out(session, result, q),
        message=f"找到 {len(result.hits)} 条记忆",
    )


@router.post(
    "/sessions/{session_id}/memories",
    status_code=status.HTTP_201_CREATED,
    summary="记住一条内容",
    response_model=ApiResponse[MemoryListOut],
)
def add_memory(
    session_id: int,
    payload: MemoryFactCreate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[MemoryListOut]:
    """手动把一段内容存成长期记忆（`kind=fact`）。

    用途：剧情里定下来的事（"我们约定在旅店后门见面"）值得被长期记住，
    但对话本身可能很久以后才再被提到 —— 手动记一条，之后按语义就能召回。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    error = memory.remember_fact(current_user.id, session_id=session.id, text=payload.text)
    if error:
        raise MemoryStoreError("长期记忆写入失败（向量库或嵌入后端不可用）", detail={"reason": error})

    result = memory.list_memories(
        user_id=current_user.id, session_id=session.id, query=payload.text, top_k=20
    )
    _recall_or_raise(result)
    return ApiResponse.ok(
        _memory_list_out(session, result, payload.text), message="已记住这条内容"
    )


@router.delete(
    "/sessions/{session_id}/memories",
    summary="清空这个会话的长期记忆",
    response_model=ApiResponse[dict],
)
def clear_session_memories(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """只清掉**这个会话**的长期记忆，别的会话一条都不动。

    ★ 为什么要按会话清（用户真实反馈）：一个人会同时开好几张卡/好几条线，
      "清空全部"会把别的故事的回忆一起抹掉 —— 多开体验直接废掉。
      想一次清干净仍然可以用 `DELETE /memories`（界面上的"全部会话"入口）。
    ★ 和"清空全部"一样，它**不删任何对话记录**，只是让模型忘掉回忆。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    error = memory.forget_session(current_user.id, session.id)
    if error:
        raise MemoryStoreError(
            "清空本会话长期记忆失败（向量库不可用）", detail={"reason": error}
        )
    db.execute(delete(StoryFact).where(StoryFact.session_id == session.id))
    db.commit()
    logger.info(
        "清空本会话长期记忆 | user_id={} session_id={}", current_user.id, session.id
    )
    return ApiResponse.ok(
        {"session_id": session.id}, message="已清空本会话的长期记忆（对话记录不受影响）"
    )


@router.delete(
    "/memories",
    summary="清空我的全部长期记忆",
    response_model=ApiResponse[dict],
)
def clear_memories(
    db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """清空当前用户的**全部**长期记忆（所有会话一起清）。

    ★ 这是不可逆操作，前端必须二次确认；接口这里只做"确实要清"的语义校验。
      注意它**不会**删除任何对话记录 —— 只是让模型"忘掉"这些回忆。
    """
    error = memory.forget_all(current_user.id)
    if error:
        raise MemoryStoreError(
            "清空长期记忆失败（向量库不可用）", detail={"reason": error}
        )
    sessions = select(NarrativeSession.id).where(
        NarrativeSession.user_id == current_user.id
    )
    db.execute(delete(StoryFact).where(StoryFact.session_id.in_(sessions)))
    db.commit()
    logger.info("清空长期记忆 | user_id={}", current_user.id)
    return ApiResponse.ok(
        {"user_id": current_user.id}, message="已清空全部长期记忆（对话记录不受影响）"
    )


# ==================================================================
#  自动翻译中间件
# ==================================================================
def _translate_panel(db, session) -> dict:
    """「翻译」面板要的全部信息（设置 / 可选项 / 已译条数 / 花掉的 token）。"""
    state = session_service.translate_state(db, session, None)
    state["session_provider_id"] = session.llm_provider_id
    return state


# ==================================================================
#  记忆总结（「记忆管理面板」）
# ==================================================================
def _summary_panel(db, session, messages=None) -> dict:
    """与本轮总结共享历史，面板的模型选项只读取展示字段。"""
    if messages is None:
        messages = engine.load_history(db, session.id)
    state = summary_mod.snapshot(session, messages)
    p = LLMProvider
    choices = (
        select(p.id, p.name, p.model_name)
        .where(p.user_id == session.user_id, p.is_active.is_(True))
        .order_by(p.id)
    )
    state["providers"] = [dict(row) for row in db.execute(choices).mappings()]
    state["session_provider_id"] = session.llm_provider_id
    # ★ 记忆锚点（用户手写的硬设定）：面板上显示 0/5 条 · 0/2000 字
    state["anchors"] = anchors_mod.state(session)
    return state


@router.get(
    "/sessions/{session_id}/memory-summary",
    summary="记忆总结面板（设置 + 正文 + 提醒状态）",
    response_model=ApiResponse[dict],
)
def get_memory_summary(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """读「记忆管理面板」的全部状态（纯读，不触发任何模型调用）。"""
    session = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(_summary_panel(db, session))


@router.patch(
    "/sessions/{session_id}/memory-summary",
    dependencies=[Depends(_reserve, scope="request")],
    summary="保存记忆总结设置 / 编辑总结正文",
    response_model=ApiResponse[dict],
)
def update_memory_summary(
    session_id: int,
    payload: SummarySettingsUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """保存面板上的设置；`content` 非空时顺便把总结正文改成它。

    ★ 编辑走的是同一条路：正文会被重新盖上覆盖表头（用户不必自己写"（第 1~8 轮）"）。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    submitted = payload.model_fields_set
    notes: list[str] = []

    if "content" in submitted and payload.content is not None:
        ok, message = summary_mod.edit_summary(session, payload.content)
        if not ok:
            raise BadRequestError(message)
        notes.append(message)

    if submitted - {"content"}:
        settings = summary_mod.load_settings(session)
        patch = payload.model_dump(exclude_unset=True, exclude={"content"})
        settings.update({k: v for k, v in patch.items()})
        settings = summary_mod.save_settings(session, settings)
        notes.append(
            "设置已保存："
            + ("已开启" if settings["enabled"] else "已关闭")
            + f" / {'自动总结' if settings['auto'] else '仅提醒'}"
            + f" / 每 {settings['rounds']} 轮"
            + f" / {summary_mod.MODE_LABELS.get(settings['mode'], settings['mode'])}"
        )

    db.commit()
    db.refresh(session)
    logger.info(
        "记忆总结设置已更新 | user_id={} session_id={} fields={}",
        current_user.id,
        session.id,
        sorted(submitted),
    )
    return ApiResponse.ok(_summary_panel(db, session), message="；".join(notes) or "已保存")


@router.get(
    "/sessions/{session_id}/translate",
    summary="翻译中间件的设置与统计",
    response_model=ApiResponse[dict],
)
def get_translate(session_id: int, db: DbSession, current_user: CurrentUser) -> ApiResponse[dict]:
    """「翻译」面板要的状态（**不触发任何模型调用**）。

    ★ 把"这一轮大概要花多少 token"如实算出来给用户看：默认关闭，
      开 `middleware` 才会真的多一次调用（与记忆总结同一条规矩）。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(_translate_panel(db, session))


@router.patch(
    "/sessions/{session_id}/translate",
    summary="保存翻译中间件设置",
    response_model=ApiResponse[dict],
)
def update_translate(
    session_id: int,
    payload: TranslateSettingsUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """只提交要改的字段（PATCH 语义），与记忆面板一致。"""
    session = session_service.get_owned_session(db, current_user.id, session_id)
    submitted = payload.model_fields_set
    settings = translate_mod.load_settings(session)
    if submitted:
        patch = payload.model_dump(exclude_unset=True)
        settings.update({k: v for k, v in patch.items()})
        # ★ 合并之后再归一化一次：关掉总开关时模式要归零、非法值要退回默认，
        #   否则界面会显示"中间件翻译"却什么都没发生。
        settings = translate_mod.normalize_settings(settings)
        translate_mod.save_settings(session, settings)
    db.commit()
    db.refresh(session)
    logger.info(
        "翻译中间件设置已更新 | user_id={} session_id={} fields={}",
        current_user.id,
        session.id,
        sorted(submitted),
    )
    return ApiResponse.ok(
        _translate_panel(db, session),
        message="设置已保存：" + translate_mod.describe(settings),
    )


@router.post(
    "/sessions/{session_id}/messages/{message_id}/translate",
    summary="按需翻译单条消息（开场白也可以，不看总开关）",
    response_model=ApiResponse[dict],
)
def translate_message(
    session_id: int,
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """手动翻译**这一条**消息（含开场白与你自己说的话）。

    ★ 为什么需要一个"不看总开关"的入口：用户可能忘了开翻译中间件、
      或者只想看其中一条的译文 —— 让他为一条消息去改全局设置再关掉，太重了。
      点这一下 = 用户同意花这一次调用（与「立即总结」同一个哲学）。
    ★ 已有译文的消息不会重译（避免冲掉输入侧"原文=用户原话"的关系），
      跳过原因都会写在返回的 message 里，绝不静默无操作。
    """
    from app.narrative import engine as engine_mod
    from app.narrative import sessions as sessions_mod

    session = session_service.get_owned_session(db, current_user.id, session_id)
    message = sessions_mod.get_owned_message(db, session, message_id)
    _outcome, note = engine_mod.translate_one(db, session, message)
    return ApiResponse.ok(
        {"message": sessions_mod.serialize_message(message)},
        message=note,
    )


@router.get(
    "/sessions/{session_id}/regex-view",
    summary="按页美化会话，仅返回显示有变化的回复",
    response_model=ApiResponse[dict],
)
def regex_view_session(
    session_id: int,
    db: DbSession,
    current_user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = session_service.DEFAULT_MESSAGE_LIMIT,
    before_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
) -> ApiResponse[dict]:
    """默认取最近 200 条。传 before_id 时美化更早一页，深度仍按完整历史计算。"""
    session = session_service.get_owned_session(db, current_user.id, session_id, display_only=True)
    page = display.page(db, session, limit=limit, before_id=before_id)
    changed = page["changed"]
    failed = sum("没能执行" in item["note"] for item in page["items"])
    message = (
        f"已美化 {changed} 条消息（其余 {page['scanned'] - changed} 条没有可美化的内容，保持原样）"
        if changed else "这条会话暂时没有需要美化的消息"
    )
    if failed:
        message += f"；有 {failed} 条消息的部分正则没能执行"
    if page["truncated"]:
        which = "本页" if before_id is not None else "最近"
        message += f"；只处理了{which} {page['scanned']} / {page['total']} 条消息"
    return ApiResponse.ok(page, message=message)


@router.get(
    "/sessions/{session_id}/messages/{message_id}/regex-view",
    summary="按预设的显示层正则渲染这条消息（酒馆的「美化」，按需算）",
    response_model=ApiResponse[dict],
)
def regex_view_message(
    session_id: int,
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """单条渲染与批量共享预设选择和深度口径。界面在无脚本沙箱内显示结果。"""
    session = session_service.get_owned_session(db, current_user.id, session_id, display_only=True)
    message = session_service.get_owned_message(db, session, message_id)
    rules = display.DisplayRules(display.effective_preset(db, session))
    html, reasoning_html, note = rules.render(message, display.depth_after(db, session.id, message.id))
    return ApiResponse.ok(
        {
            "message_id": message_id,
            "html": html,
            "reasoning_html": reasoning_html,
            # ★ 如实给出原始正文：界面的"源码视图"与"渲染视图"切换要用它，
            #   也保证用户永远能拿回模型原话（正则改的是展示，不是数据）
            "raw": str(getattr(message, "content", "") or ""),
            "raw_reasoning": str(getattr(message, "reasoning", "") or ""),
        },
        message=note,
    )


@router.put(
    "/sessions/{session_id}/memory-summary/anchors",
    summary="保存记忆锚点（整份替换，最多 5 条 / 2000 字）",
    response_model=ApiResponse[dict],
)
def put_memory_anchors(
    session_id: int,
    payload: MemoryAnchorsUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """整份替换这条会话的锚点。

    ★ 为什么是"整份替换"而不是增删改三条接口：面板本身就是"最多 5 条的清单"，
      整份提交最不容易出现"前端以为删掉了、后端还留着"的不一致。
    ★ 超限**拒绝**而不是截断：用户写了 6 条就该看到"最多 5 条"，
      而不是存进去 5 条、下次打开发现少一条。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    ok, message = anchors_mod.save(session, payload.anchors)
    if not ok:
        raise BadRequestError(message)
    db.commit()
    db.refresh(session)
    return ApiResponse.ok(_summary_panel(db, session), message=message)


@router.post(
    "/sessions/{session_id}/memory-summary/run",
    dependencies=[Depends(_reserve, scope="request")],
    summary="立即总结（照抄模式本地执行，其余模式可能调用模型）",
    response_model=ApiResponse[dict],
)
def run_memory_summary(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """用户点了「立即总结」：有几轮就总结几轮（不要求攒够一整块）。

    ★ 这是**唯一**会花 token 的入口（自动总结除外），而且只由用户点击触发 ——
      用户明确要求"总结与否自己决定、不强制"。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    messages = engine.load_history(db, session.id)
    settings = summary_mod.load_settings(session)
    if not settings.get("enabled"):
        raise BadRequestError("记忆总结已关闭（先在面板里打开）")

    with engine.summary_adapter(db, session, settings) as adapter:
        outcome = summary_mod.merge_block(
            session=session,
            adapter=adapter,
            messages=messages,
            db=db,
            settings=settings,
            force=True,
        )

    if outcome.merged:
        db.commit()
        db.refresh(session)
    elif outcome.reason == summary_mod.BUSY_REASON:
        # ★ 409：同一会话的总结是**串行**的。用户连点几下时，第一次在跑、
        #   后面几次会走到这里 —— 必须明确告诉他"正在总结中"，
        #   而不是静默再跑一遍（那会白花好几份 token，真实发生过）。
        raise ConflictError(summary_mod.BUSY_REASON)
    panel = _summary_panel(db, session, messages)
    return ApiResponse.ok(
        panel,
        message=(
            f"已总结第 {outcome.from_round}~{outcome.to_round} 轮"
            + ("（照抄模式，未调用模型）" if not outcome.used_model and not outcome.warning else "")
            if outcome.merged
            else f"没有可总结的内容：{outcome.reason}"
        ),
    )


@router.post(
    "/sessions/{session_id}/memory-summary/restore",
    dependencies=[Depends(_reserve, scope="request")],
    summary="恢复上一次的总结",
    response_model=ApiResponse[dict],
)
def restore_memory_summary(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """把最近一个历史版本换回来（再把当前版本压回历史，所以可以来回切）。"""
    session = session_service.get_owned_session(db, current_user.id, session_id)
    ok, message = summary_mod.restore_previous(session, engine.load_history(db, session.id))
    if not ok:
        raise BadRequestError(message)
    db.commit()
    db.refresh(session)
    return ApiResponse.ok(_summary_panel(db, session), message=message)


# ==================================================================
#  结构化状态（HP / 背包 / 位置 / 任务）：手动纠正
# ==================================================================
@router.patch(
    "/sessions/{session_id}/state",
    dependencies=[Depends(_reserve, scope="request")],
    summary="手动纠正这个会话的状态",
    response_model=ApiResponse[dict],
)
def update_session_state(
    session_id: int,
    payload: SessionStateUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """用手写的状态覆盖当前状态（模型写错时的补救入口）。

    ★ 校验规则与模型自己输出时**同一套**（`state_mod.normalize`）：
      也就是说手动改也要受"HP 越界夹住 / 上限跳变拒绝 / 脏字段丢弃"的约束，
      不会因为"是人写的"就绕过校验 —— 否则前端一存脏数据，下一轮提示词就废了。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    previous = state_mod.load_state(session)
    schema = state_mod.effective_schema(session)
    # 手动纠正按"完整替换"处理，但缺字段仍然沿用上一轮（与模型输出同一套合并语义）
    # ★ schema 也要带上：字段清单由卡/世界书定义，手动改同样只能改这张卡声明过的字段。
    state, notes = state_mod.normalize(payload.state, previous, schema)
    state = state_mod.ensure_shape(state, schema)
    if session.game_rev:
        from app.narrative.game.turn import fields

        rules,progress = game_core.gameplay(session)
        if rules.dialogue_entry:

            locked = fields(rules, progress)
            if any(k in state and state[k] != v for k, v in locked.items()):
                notes.append("游戏管理的属性已按存档保留")
            state.update({k: v for k, v in locked.items() if k in state})
    state_mod.save_state(session, state)
    session.timeline_warning = None
    db.commit()
    logger.info(
        "手动纠正状态 | user_id={} session_id={} fields={}",
        current_user.id,
        session.id,
        sorted(payload.state.keys()),
    )
    return ApiResponse.ok(
        {"session_id": session.id, "state": state},
        message=("；".join(notes) if notes else "状态已更新"),
    )


# ==================================================================
#  发消息（非流式）
# ==================================================================
@router.post(
    "/sessions/{session_id}/messages",
    status_code=status.HTTP_201_CREATED,
    summary="发一条消息（非流式）",
    response_model=ApiResponse[SendResult],
)
def send_message(
    session_id: int,
    payload: MessageCreate,
    db: DbSession,
    current_user: CurrentUser,
    reservation: Reservation,
    request_key: RequestKey = None,
) -> ApiResponse[SendResult]:
    """发一条用户消息，等模型生成完整回复后一起返回。

    ★ 用户消息在**调模型之前**就已经落库了：模型调用失败（限流/超时/余额不足）
      时用户打的那段话不会跟着消失 —— 这与聊天软件的直觉一致。
      失败时会返回 4xx/502，但消息还在，刷新页面能看到。

    想要"边生成边显示"的打字机效果，请用 `POST …/stream`。
    """
    session = session_service.get_owned_session(db, current_user.id, session_id)
    user_message = engine.save_user_message(db, session, payload.content, request_key=request_key)
    assistant, result, turn = engine.reply(db, session, user_message)

    return ApiResponse.ok(
        SendResult(
            user_message=session_service.serialize_message(user_message),
            assistant_message=session_service.serialize_message(assistant),
            usage=result.usage.to_dict(),
            notes=list(result.notes),
            prompt=PromptInfo.model_validate(turn.prompt.to_dict()),
            context=SessionContextInfo.model_validate(turn.context.to_dict()),
            latency_ms=result.latency_ms,
        ),
        message="回复已生成",
    )


# ==================================================================
#  发消息（SSE 流式）★ 本模块唯一的 async def
# ==================================================================
#: 流式回复的两种模式：
#:   send        用户刚打了一句话（已在流开始前落库）→ 直接生成回复
#:   regenerate  重新生成或编辑重写 → 新回复成功后才替换原剧情
STREAM_SEND = "send"
STREAM_REGENERATE = "regenerate"


def _persist_interrupted_reply(
    *, user_id: int, session_id: int, text: str, reasoning_text: str = ""
) -> None:
    """把"已经推送给用户、但这一轮没写完"的那段字存下来（标注「回复中断」）。

    ★ 为什么不复用请求里那个 db / 生成器自己那个 session：
      真实断线复现里，那条路要跨"请求任务 / 线程池 / GC"碰同一个 Session，
      撞出 `ObjectDereferencedError: ... has been garbage collected`，
      结果用户已经看到的字照样丢。这里开**自己的**新 session，谁都不碰，没有竞态。

    ★ 失败只记日志、绝不往上抛：这是个旁路补救，出问题不该盖住"连接已断开"
      这个原始情况（那会让调用方看到一个莫名其妙的异常）。
    """
    try:
        with session_scope() as db:
            session = session_service.get_owned_session(db, user_id, session_id)
            engine.keep_interrupted_reply(
                db,
                session.id,
                text=text,
                reasoning_text=reasoning_text,
                model_name=_model_name_of(db, session),
            )
    except BaseException as exc:  # noqa: BLE001
        # ★ 用 error 而不是 warning：这是个**兜底**路径，它的异常不会冒到界面上，
        #   用户那边只会看到"回复没了、刷新也没用"。级别压低就等于让它永远查不出来
        #   （第一版就是 ImportError 被吞成 warning，害得这条路径每次都静默失败）。
        logger.error(
            "保存中断的部分回复失败（不影响连接收尾） | session_id={} | {}: {}",
            session_id,
            type(exc).__name__,
            exc,
        )


def _model_name_of(db: Session, session: NarrativeSession) -> str | None:
    """这条会话当前用的模型名（只用于给那条中断回复留个痕）。

    ★ 别在这里写局部 import：`_persist_interrupted_reply` 是个"兜底"路径，
      它的异常只记 warning、不会冒到界面上 —— 我第一版就是在这里
      `from app.db.models import LlmProvider`（真名是 **LLMProvider**，全大写），
      ImportError 被吞成一条 warning，于是**每次中断都落不了库**，
      用户看到的现象是"回复没了、连刷新都没用"。改成用模块顶部的导入。
    """
    if session.llm_provider_id is None:
        return None
    return db.scalar(select(LLMProvider.model_name).where(
        LLMProvider.user_id == session.user_id, LLMProvider.id == session.llm_provider_id
    ))


def _sse_stream_response(
    *,
    session_id: int,
    user_message_id: int,
    mode: str,
    request_label: str,
    user_id: int,
    rs: streaming.RunningGeneration,
    replacement: str | None = None,
) -> StreamingResponse:
    """普通发送和候选重写共用 SSE 封装，预先取得的占位由请求依赖释放。"""
    async def event_stream() -> AsyncIterator[str]:
        yield "retry: 3000\n\n"
        with session_scope() as stream_db:
            session = stream_db.get(NarrativeSession, session_id)
            if session is None or session.user_id != user_id:
                # 极端情况：用户在流开始前刚好把会话删了
                yield sse_event(
                    "error",
                    {
                        "code": "NOT_FOUND",
                        "message": "会话不存在",
                        "status": 404,
                        "detail": {"session_id": session_id},
                        "request_id": get_request_id(),
                    },
                )
                return

            user_message = stream_db.get(Message, user_message_id)
            if user_message is None or user_message.session_id != session_id or user_message.role != "user":
                yield sse_event(
                    "error",
                    {
                        "code": "INTERNAL_ERROR",
                        "message": "刚保存的用户消息找不到了",
                        "status": 500,
                        "detail": {"message_id": user_message_id},
                        "request_id": get_request_id(),
                    },
                )
                return

            generator = engine.stream_reply(
                stream_db, session, user_message, regenerate=mode == STREAM_REGENERATE,
                replacement=replacement,
            )
            # ★ 逐字记下"已经推送给用户"的正文：中途断开时，就靠它把用户
            #   已经看到的那段字存下来（见下面的异常分支）。
            #   只记正文 delta —— 思考过程（reason）不是他眼里的回复内容。
            # ★ 逐字记下"已经推送给用户"的正文与思考过程：中途断开时，就靠它们
            #   把用户已经看到的东西存下来（见下面的异常分支）。
            sent: list[str] = []
            thought: list[str] = []

            # ==================== ★ 断开 = 中止，但**一个字都不许丢** ====================
            # 这个 try 必须包住**整个循环**（包括那个 await），不能只包住 yield：
            #   用户切页面/切会话时，取消**多半落在 `await run_in_threadpool(...)`
            #   那一行**（模型正在思考、还没吐下一个字）。旧代码只在 yield 外面
            #   兜异常，于是这种取消根本没人管 —— 生成器不被关闭、已写出来的
            #   那段字既不落库也不标注，用户回来只看到"自己那句话孤零零摆着"。
            #   （用户 2026-10-13 反馈的故障，就是这么来的。）
            try:
                while True:
                    # ★ 同步生成器必须在**线程池**里推进：
                    #   直接 next() 会把"等模型吐字"的这段时间用在事件循环上，
                    #   整个服务在此期间无法处理任何其它请求。
                    step = await run_in_threadpool(_advance, rs, generator)
                    if step is None:
                        break
                    event, data = step
                    if event == "delta":
                        sent.append(str((data or {}).get("delta") or ""))
                    elif event == "reason":
                        # 思考过程也一起记：断开时它同样要落库（用户 2026-10-13 要求：
                        # "思考模式要不要一起像正文输出一样加一个回复中断呢？" —— 要）
                        thought.append(str((data or {}).get("delta") or ""))
                    yield sse_event(event, data)
                    if event == "error":
                        # 错误已经如实发出去了，这里结束流（生成器也已被关闭）
                        break
            except BaseException as exc:  # noqa: BLE001
                logger.info(
                    "SSE 连接中断：中止这一轮 | {} | session_id={} | {}",
                    request_label,
                    session_id,
                    exc,
                )
                # ① 先让上游停下来（没生成的部分不用付钱）。尽力而为即可：
                #    此刻线程池里可能还有一步 next() 在跑，close() 会抛
                #    "generator already executing" —— 那也只是晚一点释放连接，
                #    绝不能因此影响下面②的落库。
                streaming.close_generator(generator)
                # ② **自己**把已经推送给用户的那段字存下来。
                #    ★ 为什么不交给生成器的收尾（`_keep_partial`）：那条路要跨
                #      "请求任务 / 线程池 / GC" 碰同一个 Session，真实断线复现里
                #      撞出了 `ObjectDereferencedError`（对象被 GC 掉），
                #      用户已经看到的字照样丢。这里用**自己的新 session**，没有竞态。
                #    ★ 必须**同步**做：任务此刻正在被取消，任何 await 都会立刻抛
                #      CancelledError —— 那一等就又是"什么都没有"了。
                #      代价是短暂占用事件循环（一次 INSERT + UPDATE），可以接受。
                if mode == STREAM_REGENERATE:
                    raise
                _persist_interrupted_reply(
                    user_id=user_id,
                    session_id=session_id,
                    text="".join(sent),
                    reasoning_text="".join(thought),
                )
                raise

        logger.info("SSE 流结束 | {} | session_id={}", request_label, session_id)
        # 告诉浏览器/客户端这条流正常结束了（EventSource 会识别它）
        yield "event: end\ndata: {}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx 等反向代理默认会缓冲响应，这一行让它们把 SSE 放行
            "X-Accel-Buffering": "no",
        },
    )


def _start_stream(session_id, payload, db, current_user, reservation, request_key):
    session = session_service.get_owned_session(db, current_user.id, session_id)
    user_message = engine.save_user_message(db, session, payload.content, request_key=request_key)
    return _sse_stream_response(
        session_id=session_id, user_message_id=user_message.id, mode=STREAM_SEND,
        request_label="发送", user_id=current_user.id, rs=reservation,
    )


@router.post("/sessions/{session_id}/stream", summary="发送消息并接收 SSE", response_class=StreamingResponse)
def stream_message(
    session_id: int, payload: MessageCreate, db: DbSession, current_user: CurrentUser,
    reservation: Reservation, request_key: RequestKey = None,
) -> StreamingResponse:
    return _start_stream(session_id, payload, db, current_user, reservation, request_key)


@router.get("/sessions/{session_id}/stream", deprecated=True, response_class=StreamingResponse)
def legacy_stream_message(
    session_id: int, db: DbSession, current_user: CurrentUser, reservation: Reservation,
    content: str = Query(..., min_length=1, max_length=20000),
) -> StreamingResponse:
    if not content.strip():
        raise BadRequestError("消息内容不能为空")
    return _start_stream(session_id, MessageCreate(content=content), db, current_user, reservation, None)


@router.post("/sessions/{session_id}/messages/{message_id}/rewrite",
             summary="修改用户输入并在生成成功后替换这轮对话", response_class=StreamingResponse)
def rewrite_message(
    session_id: int, message_id: int, payload: MessageUpdate, db: DbSession,
    current_user: CurrentUser, reservation: Reservation,
) -> StreamingResponse:
    session = session_service.get_owned_session(db, current_user.id, session_id)
    anchor = session_service.get_owned_message(db, session, message_id)
    if anchor.role != "user":
        raise BadRequestError("只能编辑你自己说的话")
    return _sse_stream_response(
        session_id=session.id, user_message_id=anchor.id, mode=STREAM_REGENERATE,
        request_label="编辑并重写", user_id=current_user.id, rs=reservation,
        replacement=payload.content,
    )


@router.get("/sessions/{session_id}/regenerate", deprecated=True, response_class=StreamingResponse)
@router.post("/sessions/{session_id}/regenerate", summary="生成成功后替换原回复", response_class=StreamingResponse)
async def regenerate_message(
    session_id: int, db: DbSession, current_user: CurrentUser, reservation: Reservation,
    message_id: int | None = Query(default=None, description="要替换的角色回复，默认最后一轮"),
) -> StreamingResponse:
    """仅用目标回复之前的上下文生成候选，失败时保留原来的故事。"""
    def _prepare() -> int:
        session = session_service.get_owned_session(db, current_user.id, session_id)
        if message_id is not None:
            target = session_service.get_owned_message(db, session, message_id)
            if target.role != "assistant":
                raise BadRequestError(
                    "「重新生成」只能用在角色的回复上（你说的话请用「撤回」或「编辑」）",
                    detail={"message_id": message_id, "role": target.role},
                )
            # ★ 提问锚点必须是**这条回复之前**的用户消息，不能是这条回复自己
            anchor = session_service.find_previous_user_message(db, session.id, target.id)
            if anchor is None:
                raise BadRequestError(
                    "这条回复之前找不到你说过的话，无法据此重新生成",
                    detail={"message_id": message_id, "suggestion": "请用「撤回」重发这一轮"},
                )
            # 用户点的是这一条回复 → 它自己也要被替换掉（从它开始删）
            return anchor.id

        anchor = session_service.find_last_user_message(db, session.id)
        if anchor is None:
            raise BadRequestError(
                "这个会话里还没有你说过的话，没有可重新生成的内容",
                detail={"session_id": session_id, "suggestion": "先发一句话再试"},
            )
        # ★ 没指定时锚点是**用户消息**，删的是它之后的回复 —— 用户消息本身必须留着
        return anchor.id

    prompt_id = await run_in_threadpool(_prepare)

    return _sse_stream_response(
        session_id=session_id,
        user_message_id=prompt_id,
        mode=STREAM_REGENERATE,
        request_label="重新生成",
        user_id=current_user.id,
        rs=reservation,
    )


@router.post(
    "/sessions/{session_id}/branch",
    summary="开启 / 关闭对话分支（平行世界）",
    response_model=ApiResponse[BranchToggleResult],
)
def toggle_branch(
    session_id: int,
    payload: BranchToggle,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[BranchToggleResult]:
    """开关这条会话的「对话分支」模式。

    ★ 默认关闭 —— 关着的时候界面上不出现任何分叉入口，
      行为与加这个功能之前**完全一致**（老用户不会突然多出一堆概念）。

    ★ 关闭**不会删除**平行线：那是用户花 token 生成的真实内容，
      删掉是不可逆的损失。关闭只收起入口，两条线都还在会话列表里。
    """
    branch_mod.enable(db, current_user.id, session_id, bool(payload.enabled))
    session = session_service.get_owned_session(db, current_user.id, session_id)
    info = branch_mod.serialize_group(db, session)
    return ApiResponse.ok(
        BranchToggleResult(enabled=bool(payload.enabled), branch=info),
        message="已开启对话分支" if payload.enabled else "已关闭对话分支（平行线仍然保留）",
    )


@router.patch(
    "/sessions/{session_id}/branch/label",
    summary="给世界线改名",
    response_model=ApiResponse[dict],
)
def rename_branch_line(
    session_id: int,
    payload: BranchRename,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[dict]:
    """改这条世界线的显示名（空 = 恢复默认「主线」/「平行线」）。"""
    row = branch_mod.rename_line(db, current_user.id, session_id, payload.label)
    return ApiResponse.ok(
        {"id": row.id, "label": branch_mod.label_of(row)}, message="世界线已改名"
    )


@router.post(
    "/sessions/{session_id}/branch/fork",
    dependencies=[Depends(_reserve, scope="request")],
    status_code=status.HTTP_201_CREATED,
    summary="分叉出一条新的世界线（平行世界）",
    response_model=ApiResponse[BranchForkResult],
)
def fork_branch(
    session_id: int,
    payload: BranchForkRequest,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[BranchForkResult]:
    """从某条角色回复分叉出一条新世界线，并返回它。

    ★ 新线**不含**被分叉的那条回复（复制到它之前为止），末尾是你说的那句话 ——
      于是界面上紧接着调 `POST …/regenerate`（不传 message_id）就能让模型
      在同一个位置上另写一条走向。复用的是现成的重新生成通路，
      所以流式、状态校验、骰点、翻译、记忆写入全都自动生效。

    ★ 两条线从此**各走各的**：历史、记忆、状态、总结全部按会话隔离，
      在第二条线说话不会影响第一条线（这是本功能的核心保证）。
    """
    twin, note = branch_mod.fork(
        db,
        current_user.id,
        session_id,
        after_message_id=payload.after_message_id,
        label=payload.label,
    )
    messages, total, truncated = session_service.get_messages(db, twin.id)
    detail = session_service.serialize_detail(
        db,
        twin,
        messages=messages,
        messages_total=total,
        messages_truncated=truncated,
        prompt=_prompt_preview(db, twin),
    )
    return ApiResponse.ok(
        BranchForkResult(session=detail, source_session_id=session_id, note=note),
        message="已分叉出另一条世界线",
    )


@router.get(
    "/sessions/{session_id}/branch",
    summary="查看世界线组（切换器用）",
    response_model=ApiResponse[dict],
)
def get_branch(
    session_id: int, db: DbSession, current_user: CurrentUser
) -> ApiResponse[dict]:
    """看这条会话所属的世界线组（几条线、各自叫什么、消息数）。"""
    session = session_service.get_owned_session(db, current_user.id, session_id)
    return ApiResponse.ok(branch_mod.serialize_group(db, session), message="世界线组")


@router.post(
    "/sessions/{session_id}/messages/{message_id}/retract",
    dependencies=[Depends(_reserve, scope="request")],
    summary="撤回（删掉这条你说的话及之后的内容）",
    response_model=ApiResponse[RetractResult],
)
def retract_message(
    session_id: int,
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[RetractResult]:
    """撤回一条用户消息。

    ★ 会**连带删除**这条消息之后的全部消息（包括角色的回复）——
      那些回复是基于原来的问题生成的，留着会前后矛盾。
      返回体里的 `deleted_messages` 就是删了几条，界面必须先确认再执行。
    ★ 只能撤回 user 消息；assistant 是模型产物，请用「重新生成」。
    """
    result = session_service.retract_from_message(
        db, current_user.id, session_id, message_id
    )
    return ApiResponse.ok(
        RetractResult(**result),
        message=f"已撤回（连同 {result['deleted_messages']} 条消息）",
    )


@router.patch(
    "/sessions/{session_id}/messages/{message_id}",
    dependencies=[Depends(_reserve, scope="request")],
    summary="编辑你说过的一句话（会删掉它之后的内容）",
    response_model=ApiResponse[MessageEditResult],
)
def edit_message(
    session_id: int,
    message_id: int,
    payload: MessageUpdate,
    db: DbSession,
    current_user: CurrentUser,
) -> ApiResponse[MessageEditResult]:
    """改写一条用户消息。

    ★ 会**连带删除**这条消息之后的全部消息（包括角色回复）——
      因为那些回复是基于原来的问题生成的，留着会前后矛盾。
      返回体里的 `deleted_messages` 就是删了几条，界面必须显示出来。
    ★ 只能改 user 消息；assistant 是模型产物，请用「重新生成」。
    """
    result = session_service.update_user_message(
        db, current_user.id, session_id, message_id, payload.content
    )
    deleted = result["deleted_messages"]
    return ApiResponse.ok(
        MessageEditResult(**result),
        message=(
            f"已更新（并删除其后的 {deleted} 条消息）" if deleted else "已更新"
        ),
    )


#: 生成器推进的辅助函数放在模块级，方便 run_in_threadpool 直接引用
def _advance(rs, generator) -> tuple[str, object] | None:
    """推进一步同步生成器；StopIteration 时返回 None。

    ★ 不能直接在 run_in_threadpool 里传 `lambda: next(gen, None)`：
      StopIteration 是一个"控制流异常"，跨线程传递时容易被包装成
      难以理解的错误。用一个普通函数把它翻译成 None 最稳。

    ★ 适配层抛出的语义化异常（限流 / 鉴权失败 / 超时…）在这里被翻译成
      一条 error 事件，而不是让整个响应 500 —— 前端已经收到了 200 与若干片段，
      此时唯一正确的做法就是把错误**如实发下去**（红线：不许静默断开）。

    ★ 真正的 `next()` 在 `streaming.advance` 里、带一把锁：前端断开后后台收尾
      线程也会推进同一个生成器，两个线程同时碰它会抛 "generator already executing"。
    """
    try:
        return streaming.advance(rs, generator)
    except StopIteration:
        return None
    except BaseException as exc:  # noqa: BLE001
        payload = error_event_payload(exc)
        # 生成器已经因为异常退出了，这里顺手关掉它（触发 finally 里的 close()）
        streaming.close_generator(generator)
        return "error", payload
