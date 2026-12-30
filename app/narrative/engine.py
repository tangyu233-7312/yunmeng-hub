"""叙事对话的编排：拼提示词 → 调模型 → 落库。

==================== 一次对话发生了什么 ====================
    save_user_message      用户说的话先落库（哪怕模型调用失败，话也不能丢）
        ↓
    prepare_turn           角色卡 + 世界书 + 历史 → PromptPlan
        ↓                 再按 ContextBudget 裁剪 → ContextPlan（超预算就滚动摘要）
    stream_reply / reply   调用适配层（流式或非流式）
        ↓
    save_assistant_reply   助手回复落库 + 更新会话统计（message_count /
                           total_tokens / last_active_at）

★ 为什么用户消息要"先落库"？
  模型调用可能失败（限流、超时、余额不足）。如果等回复成功才一起写，
  用户辛苦打的一段话会跟着失败一起消失，只能重打一遍。
  这与聊天软件的直觉一致：我说出去的话就是发出去了。

★ 为什么统计里 role 为 user 的消息 token_count 是**估算值**？
  真实用量要等模型返回 usage 才知道（prompt_tokens 是**整段输入**的总和，
  无法拆到单条消息上）。所以：用户消息用估算，助手回复优先用模型返回的
  completion_tokens。界面上要标明这一点，不能假装都是精确值。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.core.exceptions import BadRequestError, ConflictError
from app.db.models import (
    CharacterCard,
    LLMProvider,
    Message,
    NarrativeSession,
    User,
    WorldBook,
)
from app.llm.base import BaseLLMProvider
from app.llm.failover import FailoverAdapter
from app.llm.whole_reply import WholeReplyAdapter
from app.llm.schema import ChatRequest, ChatResult, TokenUsage
from app.narrative.context_manager import (
    ContextPlan,
    estimate_tokens,
    prepare_context,
)
from app.narrative import sessions, timeline
from app.narrative import anchors as anchors_mod
from app.narrative import card_state as card_state_mod
from app.narrative import dice as dice_mod
from app.narrative import imagegen as imagegen_rules
from app.narrative import memory as memory_mod
from app.narrative import story_memory, npc, npc_life
from app.narrative import plugin_runtime
from app.narrative import presets
from app.narrative import retrieval as retrieval_mod
from app.narrative import state as state_mod
from app.narrative import summary as summary_mod
from app.narrative import tavern_regex
from app.narrative.game import core as game_core, turn as game_turn
from app.narrative import translate as translate_mod
from app.narrative import world_book_scanner
from app.narrative.prompt_builder import PromptPlan, build_prompt
from app.services import imagegen_service, plugin_service, provider_service

# ==================================================================
#  适配器
# ==================================================================
def build_adapter(row: LLMProvider) -> BaseLLMProvider:
    """由数据库行构造适配器。

    ★ 刻意做成"薄薄一层转发"，而不是直接调用 provider_service.build_adapter：
      叙事相关的测试要**替换掉网络层**（用 httpx.MockTransport 伪造服务端），
      只要 monkeypatch 本模块的 build_adapter 即可，
      不必真的配一个模型、也不必联网（红线：测试不许打真实 API）。
    """
    return provider_service.build_adapter(row)


def _load_fallback_row(db: Session, row: LLMProvider) -> LLMProvider | None:
    """取"备用模型"那一行；没配、被删、被停用、指向自己 → 一律当作没配。

    ★ 为什么不报错：备用模型是**兜底**，它的配置坏了不该影响正常对话；
      真正需要提醒的是"主模型挂了、备用也没有"，那时候的报错已经足够清楚。
    """
    fallback_id = getattr(row, "fallback_provider_id", None)
    if not fallback_id or fallback_id == row.id:
        return None
    fallback = provider_service.find_owned_provider(db, row.user_id, fallback_id)
    if fallback is None or not fallback.is_active:
        logger.warning(
            "备用模型不可用，已忽略 | provider_id={} fallback_id={}", row.id, fallback_id
        )
        return None
    return fallback


def _effective_model_name(turn: PreparedTurn) -> str:
    """消息上记哪个模型名：**实际**回答的那个，而不是配置里挂着的那个。

    ★ 自动切到备用模型之后，如果还记主模型的名字，用户会以为"主模型答得很好" ——
      而真相是它挂了。宁可如实写。
    """
    adapter = getattr(turn, "adapter", None)
    name = getattr(adapter, "effective_model_name", None)
    return str(name or turn.provider_row.model_name)


def require_provider(db: Session, session: NarrativeSession) -> LLMProvider:
    """取会话使用的模型配置，没配好就明确报错。"""
    if not session.llm_provider_id:
        raise BadRequestError(
            "这个会话还没有可用的模型配置",
            detail={
                "session_id": session.id,
                "suggestion": "请先到「模型配置」里添加一个模型，然后在会话设置里选中它",
            },
        )

    row = provider_service.find_owned_provider(db, session.user_id, session.llm_provider_id)
    if row is None:
        # 外键是 ON DELETE SET NULL，理论上不会走到这里；
        # 但真出现了（比如手工改库）也要给一句人话，而不是 500
        raise BadRequestError(
            "这个会话使用的模型配置已被删除",
            detail={"session_id": session.id, "provider_id": session.llm_provider_id},
        )

    if not row.is_active:
        raise BadRequestError(
            f"模型配置「{row.name}」已被停用", detail={"provider_id": row.id}
        )
    return row


def load_card_and_book(
    db: Session, session: NarrativeSession
) -> tuple[CharacterCard | None, WorldBook | None]:
    """取出会话关联的角色卡与世界书。

    ★ 两者都**允许为 None**：
      角色卡被删除时会话仍然保留（外键 SET NULL，这是刻意的设计），
      此时对话不该直接报错，而是给出"没有注入人设"的提醒继续可用。
    """
    card = db.get(CharacterCard, session.character_card_id) if session.character_card_id else None
    book = None
    if card is not None and card.world_book_id:
        book = db.get(WorldBook, card.world_book_id)
    return card, game_core.book_for_session(session, book)


def build_request(
    *,
    adapter: BaseLLMProvider,
    plan: ContextPlan,
) -> ChatRequest:
    """把裁剪好的上下文包装成统一请求。

    生成参数**不在这里设置**：温度 / 最大输出 / 思考强度都来自模型配置本身
    （适配器构造时已经带上 default_params），这样同一段剧情换模型时
    不用改业务代码，也不会把 A 模型的偏好参数带进 B 模型。
    """
    return ChatRequest(messages=plan.messages)


# ==================================================================
#  上下文准备
# ==================================================================
@dataclass
class PreparedTurn:
    """一次对话「准备阶段」的全部产物。"""

    prompt: PromptPlan
    context: ContextPlan
    adapter: BaseLLMProvider
    provider_row: LLMProvider
    game: game_turn.Turn | None = None
    story: story_memory.Recall | None = None
    pov: npc.Perspective | None = None
    card: CharacterCard | None = None
    book: WorldBook | None = None
    summary_updated: bool = False
    summary: Any = None
    """★ 本轮的剧情总结结果（`app.narrative.summary.MergeOutcome`；没合并就是 None）。

    带上它是为了让**降级可见**：总结调用模型失败时会退回本地压缩，
    这种时候必须能在界面/日志里说清楚"这份前情提要是本地压的，不是模型写的"。
    """
    rollback_reason: str = ""
    """数据一致性提示：摘要写进去了但消息没落库时必须回滚，见 persist_summary。"""

    notes: list[str] = field(default_factory=list)

    def to_meta(self) -> dict[str, Any]:
        """给前端的构建说明（提示词来源 + 裁剪情况）。"""
        return {**self.prompt.to_dict(), **self.context.to_dict()}


@dataclass
class SessionPrompt:
    """一次提示词构建的完整产物（含世界书命中与记忆召回的统计）。"""

    prompt: PromptPlan
    scan: world_book_scanner.ScanResult
    recall: Any = None
    memory_block: str = ""


def build_session_prompt(
    *,
    user_id: int,
    session_id: int,
    card: Any,
    book: Any,
    history: list[Message],
    prefer_request: bool = True,
    preset: Any = None,
    preset_config: Any = None,
    user_name: str = "",
    state_block: str = "",
    state_schema: Any = None,
    anchors_block: str = "",
    translate_hint: str = "",
    plugins: list[Any] | None = None,
    pure_chat: bool = False,
    visible_ids: set[int] | None = None,
    isolated: bool = False,
) -> SessionPrompt:
    """把「世界书关键词触发 + 长期记忆召回 + 提示词拼装」串成一步。

    ★ 为什么单独抽出来？
      对话时要走这套逻辑，界面上的「查看提示词」预览也要走同一套 ——
      否则**预览和真正发出去的东西会不一致**：预览显示"注入了 2 条设定"，
      实际只注入了命中的 1 条。用户会拿着这份预览去排查一个不存在的问题。
      （这个不一致真实出现过一次，是这个函数存在的直接原因。）

    ★ prefer_request=True 时，检索词优先用**最后一条用户消息**。
      但发消息的流程里，用户消息已经落库了，所以历史最后一条就是它；
      而"查看提示词"时也应当以"用户就要说的这句话"为准。
    """
    scan_depth, token_budget = world_book_scanner.resolve_settings(book)

    # ★ 骰子插件的两份贡献之一：**本轮点数**（数据）。
    #   点数在 `save_user_message` 落库那一刻就掷定了（写进 messages.rolls_json），
    #   这里只是把它读出来渲染 —— 绝不在这里现掷：否则点一次「查看提示词」
    #   就会掷出另一组数字，预览与实际请求立刻不一致。
    dice_spec = plugin_runtime.dice_spec(plugins)
    show_detail = bool(dice_spec.get("show_detail", True)) if dice_spec else True
    dice_block = (
        dice_mod.render_turn_block(dice_mod.turn_rolls(history), show_detail=show_detail)
        if dice_spec
        else ""
    )

    # ★ 纯聊天：不召回长期记忆（跨会话语义召回会把别的故事的细节串进来）、
    #   不扫世界书、不注入状态协议。它就该是一条干净的通道。
    if pure_chat:
        return SessionPrompt(
            prompt=build_prompt(
                card=None,
                history=history,
                world_book=None,
                world_book_entries=[],
                recalled_memories=None,
                state_block=None,
                dice_block=dice_block,
                translate_hint=translate_hint,
                preset=None,
                preset_config=None,
                user_name=user_name,
                pure_chat=True,
            ),
            scan=world_book_scanner.scan(None, []),
            recall=None,
            memory_block="",
        )

    query = _latest_user_text(history) if prefer_request else ""

    # ---------------- 混合检索：关键词 + 语义 → 融合 → 去重 → 重排 → 共享预算 ----------------
    # ★ 为什么合并成一次调用（而不是像以前那样各查各的）：
    #   以前两路互不知道对方存在，于是同一条设定可能进提示词两遍、
    #   短而精准的设定会被长而含糊的回忆挤掉预算，而且**没有任何相关性排序**。
    #   现在由 retrieval.py 统一打分/去重/排序，并共享一个 token 预算；
    #   「查看提示词」预览走的也是这一条路，所以预览与真实请求一致。
    result = retrieval_mod.retrieve(
        book=book,
        semantic_provider=(lambda: ([], [])) if isolated else None,
        history=history,
        query=query,
        visible_ids=visible_ids,
        user_id=user_id,
        session_id=session_id,
        scan_depth=scan_depth,
        # ★ token_budget 的语义变了：以前是"关键词通道自己的额度"，
        #   现在是**两路共享的总预算**（用户拍板）。世界书没配就用默认值。
        budget=token_budget if token_budget > 0 else retrieval_mod.DEFAULT_BUDGET,
    )
    memory_block = memory_mod.build_recall_block(result.memory_hits)
    # 保持 SessionPrompt.recall 的形状（引擎统计要用 recall.error 报"记忆检索失败"）
    recall = memory_mod.RecallResult(
        hits=result.memory_hits, error=(result.errors[0] if result.errors else None)
    )

    prompt = build_prompt(
        card=card,
        history=history,
        world_book=book,
        # ★ matched 为 0 时显式传空列表：不能让 prompt_builder 回落到
        #   "注入全部条目"（那就等于关键词触发白做了）
        world_book_entries=result.world_entries,
        recalled_memories=memory_block,
        state_block=state_block,
        state_schema=state_schema,
        dice_block=dice_block,
        anchors_block=anchors_block,
        translate_hint=translate_hint,
        preset=preset,
        preset_config=preset_config,
        user_name=user_name,
        pure_chat=pure_chat,
    )

    # 混合检索的计数与逐条明细：进「查看提示词」预览（排序逻辑复杂了就必须能解释）
    prompt.retrieval = result.to_dict()
    prompt.retrieval_summary = retrieval_mod.describe(result)
    prompt.retrieval_items = retrieval_mod.debug_lines(result)

    # ★ 用**直接计数**（book_dropped）而不是"命中 − 注入 − 去重"的减法：
    #   跨通道去重会把两路候选合到一起计数，减法在"记忆内部互相去重"时会算歪
    #   （真实踩过：1 条条目被挤出，却算出 1−0−2=−1，于是警告不出现）。
    dropped_book = result.book_dropped
    if dropped_book > 0:
        prompt.warnings.append(
            f"世界书命中 {result.book_matched} 条设定，其中 {dropped_book} 条没有注入："
            f"世界书共享预算已用满（{result.budget} token）。"
            "**回忆不会挤掉设定**（世界书优先装填），所以这里只能调大世界书的 "
            "token_budget，或精简这几条设定本身。"
        )
    for error in result.errors:
        prompt.warnings.append(error)

    # ★ 插件（正则替换 / 提示词注入）在**提示词装配完成之后、发出去之前**生效：
    #   只改这一份"发给模型的内容"，不动数据库、不动界面显示。
    #   放在这里而不是各条路径里 —— 对话与「查看提示词」预览自动保持一致。
    plugin_runtime.apply_to_plan(prompt, plugins)

    # ★ 酒馆预设自带的正则脚本（extensions.regex_scripts），同一个位置、同一个理由。
    #   它做的主要事情是"把模型输出里的协议标签从历史中剥掉"，
    #   不剥的话历史里堆满 <dream_body> 这类标签，模型会越来越倾向模仿标签格式。
    #   ★ 顺序放在插件**之后**：插件是用户在本系统里自己装的、语义是"我的规则优先"；
    #     预设自带的是外部素材，让它后跑（若反过来，插件的结果会被预设的清洗再改一遍）。
    if preset is not None or preset_config is not None:
        cfg = preset_config
        if cfg is None and preset is not None:
            cfg = presets.from_config(getattr(preset, "config", None) or {})
        raw_ext = getattr(cfg, "raw_extensions", None) if cfg is not None else None
        if raw_ext:
            tavern_regex.apply_to_plan(
                prompt,
                raw_ext,
                on_error=prompt.warnings.append,
            )

    # 旧结构继续给出（stats 与界面读的是它），但数值来自融合后的结果：
    #   entries = 真正入选的世界书条目；matched = 关键词通道的候选总数。
    scan = world_book_scanner.ScanResult(
        entries=result.world_entries,
        dropped=max(result.book_dropped, 0),
        scanned_messages=len(history if scan_depth <= 0 else history[-scan_depth:]),
        matched=result.book_matched,
    )
    return SessionPrompt(prompt=prompt, scan=scan, recall=recall, memory_block=memory_block)


def prepare_turn(
    db: Session, session: NarrativeSession, history: list[Message], *, staging: bool = False
) -> PreparedTurn:
    """构建提示词、按预算裁剪上下文、构造适配器。

    这里会**顺带**把裁剪掉的旧对话压成滚动摘要写回数据库 ——
    因为一旦本轮发送成功，那些旧消息就再也不会进上下文了，
    不记下来的话模型会彻底"失忆"。

    3.9 起提示词的构建多了两步（世界书关键词触发、长期记忆召回），
    两者都在 build_session_prompt 里，且都**不会**让对话本身失败。

    ★ 预设（prompt preset）在此处生效：会话绑定的预设 > 用户全局默认预设。
      两者都没有时 preset=None，走内置装配 —— 与加这个功能之前完全一致。
    """
    provider_row = require_provider(db, session)
    # 组装成功后由回复路径接管。中途出错（含备用模型构造失败）由此处逆序释放。
    with ExitStack() as cleanup:
        adapter = build_adapter(provider_row)
        cleanup.callback(_release_client, adapter)
        fallback_row = _load_fallback_row(db, provider_row)
        if fallback_row is not None:
            fallback = build_adapter(fallback_row)
            cleanup.callback(_release_client, fallback)
            adapter = FailoverAdapter(
                primary=adapter, fallback=fallback,
                primary_model=provider_row.model_name, fallback_model=fallback_row.model_name,
                primary_name=provider_row.name, fallback_name=fallback_row.name,
            )
        if not provider_row.stream_enabled:
            adapter = WholeReplyAdapter(adapter)
        turn = _assemble_turn(db, session, history, staging, provider_row, adapter)
        cleanup.pop_all()
        return turn


def _assemble_turn(
    db: Session,
    session: NarrativeSession,
    history: list[Message],
    staging: bool,
    provider_row: LLMProvider,
    adapter: Any,
) -> PreparedTurn:
    config = npc.settings(session)
    action = (
        game_turn.prepare(
            session,
            history[-1],
            adapter,
            () if config.isolate else history[:-1],
            db=db,
            private=config.isolate and npc.is_private(history[-1].content),
            clock=config.clock,
        )
        if history and history[-1].role == "user"
        else None
    )
    scene = action.scene if action else session
    card, book = load_card_and_book(db, scene)
    pov = npc.prepare(db, session, scene, card, history, config)
    isolated = bool(pov and pov.isolate)
    if pov:
        if history:
            npc_life.advance(pov, action, history[-1], adapter, db=db, room=session)
        history = pov.history
    shared_note = pov.shared_note if pov else ""
    story = story_memory.recall(
        db,
        session,
        history,
        scene=scene,
        card=card,
        budget=max(
            80,
            min(550, max(150, adapter.budget.input_budget // 20))
            - estimate_tokens(shared_note),
        ),
        pov=pov,
    )
    if shared_note:
        story.prompt += "\n" + shared_note + "\n"

    # ---------------- 记忆总结：由**会话设置**决定做不做（用户要求"不强制"）----------------
    # ★ 规则（见 app/narrative/summary.py 与「记忆管理面板」）：
    #   enabled=false       → 完全不总结、也不提醒
    #   到点 && auto=true   → 自动合并一次（花一次模型调用；这是用户自己在面板里开的）
    #   到点 && auto=false  → **只算出一个"该总结了"的状态**，界面弹横幅等他点按钮
    # ★ 无论哪条路，被覆盖的那一块都不再进提示词（否则总结与原文同时占 token）。
    original_history = history
    visible_ids = {m.id for m in history}
    summary_outcome = None
    summary_state: dict[str, Any] = {}
    if not isolated and not sessions.is_pure_chat(session):
        summary_settings = summary_mod.load_settings(session)
        if summary_settings.get("enabled") and summary_settings.get("auto"):
            with summary_adapter(db, session, summary_settings, provider_row, borrowed=adapter) as model:
                summary_outcome = summary_mod.merge_block(
                    session=session, adapter=model, messages=history, db=db, settings=summary_settings,
                )
            logger.debug(
                "记忆总结（自动） | session_id={} merged={} 覆盖={}~{} 原因={}",
                session.id,
                summary_outcome.merged,
                summary_outcome.from_round,
                summary_outcome.to_round,
                summary_outcome.reason or "ok",
            )
            if summary_outcome.merged and not staging:
                db.commit()
                db.refresh(session)
        # 提醒状态：界面据此弹横幅（auto 开着就不必提醒了，免得打扰）
        summary_state = summary_mod.reminder_state(session, history, summary_settings)
        summary_state["content"] = str(session.rolling_summary or "")
        summary_state["enabled"] = bool(summary_settings.get("enabled"))
        if summary_settings.get("auto"):
            summary_state["due"] = False
        # 被总结覆盖的那一块不再进提示词（它们已经由这份总结代表）
        history = summary_mod.filter_uncovered(session, history)

    preset_row, preset_config = resolve_preset(db, session)
    # 长历史中将检索到的少量事实放在本次发言之前，减少小模型遗漏。仅注入一次。
    recent_story = bool(
        story.prompt
        and (len(history) > 20 or isolated)
        and getattr(adapter, "supports_mid_conversation_system", True)
    )
    built = build_session_prompt(
        isolated=isolated,
        visible_ids=visible_ids,
        user_id=session.user_id,
        session_id=session.id,
        card=card,
        book=book,
        history=history,
        preset=preset_row,
        preset_config=preset_config,
        user_name=current_user_name(db, session.user_id),
        # ★ 状态每轮都要回注：模型不知道 HP/背包/位置时，下一轮必然写飘。
        #   纯聊天没有状态协议；卡没定义状态栏（空 schema）时 render_for_prompt
        #   返回空串，prompt_builder 也就不会追加输出契约 —— 不硬塞一套它没用过的字段。
        state_block=(
            ""
            if sessions.is_pure_chat(session)
            else (
                pov.projected_state(scene)
                if isolated
                else state_mod.render_for_prompt(scene)
            )
        ),
        # ★ schema 也要一起传：输出契约（追加在提示词最末）里的字段清单必须与
        #   "当前状态"那一节的字段一致，否则同一份提示词里前后自相矛盾。
        state_schema=state_mod.effective_schema(session),
        # ★ 记忆锚点：用户手写的硬设定，固定注入（排在 世界设定 → 锚点 → 回忆 之间）。
        #   纯聊天不注入（它刻意是一条干净通道）。
        anchors_block=(
            ""
            if sessions.is_pure_chat(session)
            else ("" if isolated else anchors_mod.render_block(session))
            + (pov.prompt() if pov else "")
            + ("" if recent_story else story.prompt)
            + game_core.context(scene)
            + (action.prompt() if action else "")
        ),
        # ★ 翻译中间件（prompt 模式）的"输出语言"要求：纯聊天也要（它就是给通用助手的）
        translate_hint=translate_mod.prompt_hint(translate_mod.load_settings(session)),
        # ★ 插件也要在这里带上：不带的话「查看提示词」看不到正则/注入的效果，
        #   而实际请求里却有 —— 又是一次"预览与实际不一致"。
        plugins=plugin_service.load_enabled(
            db, session.user_id, kinds=plugin_service.PROMPT_KINDS
        ),
        # ★ 纯聊天走通用助手装配（判据来自 kind 列，见 sessions.is_pure_chat）
        pure_chat=sessions.is_pure_chat(session),
    )
    prompt = built.prompt
    reserve = estimate_tokens(built.memory_block) if built.memory_block else 0
    if recent_story:
        from app.llm.schema import ChatMessage
        from .context_manager import estimate_message_tokens

        note = ChatMessage.system(story.prompt)
        tail = bool(
            prompt.messages and prompt.messages[-1].content.startswith("[系统指令")
        )
        prompt.depth_messages.append((2 if tail else 1, note))
        reserve += estimate_message_tokens(note)

    context = prepare_context(
        prompt.messages,
        budget=adapter.budget,
        summary=None if isolated else session.rolling_summary,
        # ★ 给召回内容预留位置：不预留的话，回忆会把最近的对话挤出预算，
        #   出现"模型记得很久以前的事，却不记得刚刚说了什么"的荒谬结果
        reserve_tokens=reserve,
        # ★ 深度注入的块在这里插回（在裁剪**之后**，见 context_manager 的说明）
        depth_messages=prompt.depth_messages,
        # Anthropic 不接受对话中间的 system 消息 → 让裁剪层做降级并回报
        mid_system_supported=getattr(adapter, "supports_mid_conversation_system", True),
        stats={
            "world_book_entries": prompt.world_book_entries,
            "world_book_matched": built.scan.matched,
            "recalled_memories": prompt.recalled_memories,
            "memory_error": getattr(built.recall, "error", None),
        },
    )

    if context.dropped_messages and not isolated:
        if staging:
            summary_mod.append_dropped(session, context.dropped_messages, original_history)
        else:
            _persist_summary(db, session, context)

    # 本轮的总结结果写进提示词元信息：界面要能说清"这份前情提要是模型写的还是本地压的"
    if summary_outcome is not None and summary_outcome.merged:
        prompt.summary = summary_outcome.to_dict()
        if summary_outcome.warning:
            prompt.warnings.append(summary_outcome.warning)
    # 提醒状态也带上：前端据此弹"该总结了"横幅（不花钱，只是提醒）
    if summary_state:
        prompt.summary_state = summary_state

    return PreparedTurn(
        prompt=prompt,
        context=context,
        adapter=adapter,
        provider_row=provider_row,
        game=action,
        story=story,
        pov=pov,
        card=card,
        book=book,
        # 两条"摘要被动过"的路径：① 分层合并（攒够一块就重写一份）
        #                            ② 超预算时的本地压缩（老路径，仍然保留为兜底）
        summary_updated=bool(context.dropped_messages)
        or bool(summary_outcome and summary_outcome.merged),
        summary=summary_outcome,
        # 适配层"改过参数"的回报在流式/非流式的第一个片段里（notes）
    )


def resolve_preset(db: Session, session: NarrativeSession) -> tuple[Any, Any]:
    """决定这条会话用哪套提示词预设，并把它解析成配置。

    返回 (预设 ORM 行 | None, 解析后的配置 | None)。

    ★ 第二个返回值是**用户预设 + 内置守卫预设合并后**的结果：
      守卫块永远接在最后。所以"rows 为 None"并不代表"config 为 None"
      —— 一个没绑任何预设的用户，config 里仍然有内置守卫规则。
      调用方不要用 row 是否为空去推断 config 是否为空（踩过一次）。

    ★ 为什么在这里解析而不是在 prompt_builder 里？
      因为 `prompt_builder` 刻意保持"纯函数"（不碰数据库），
      而预设的解析结果要在**装配、预览、界面提示**三处复用同一份，
      在这里解析一次最省事，也保证三处口径一致。
    """
    # 延迟导入：engine 是热点模块，preset 服务只在真正用到时才加载
    from app.narrative import presets as presets_mod
    from app.services import prompt_preset_service

    if sessions.is_pure_chat(session):
        return None, None
    row = prompt_preset_service.resolve_for_session(db, session)
    base = presets_mod.from_config(row.config) if row is not None else None

    # ★ 内置守卫规则（身份认知 / 不跑偏 / 输出长度）**永远追加在用户预设之后**。
    #   用户明确要求这条规则在所有角色卡对话里都生效，所以它不是"备选项"。
    #
    #   两种情况：
    #     · 用户已经有一份内置预设（打开过预设页就会自动生成）→ 用他改过的那份；
    #     · 还没有 → 直接用代码里的出厂内容（**不在这里建库**：
    #       这里可能是流式生成的线程池里，中途 commit 会牵扯生成事务）。
    #   用户把内置预设删掉后就真的不生效了（删除是删，不是暂时隐藏）。
    guard_row = prompt_preset_service.get_builtin(db, session.user_id)
    if guard_row is not None:
        guard = presets_mod.from_config(guard_row.config)
    else:
        owner = db.get(User, session.user_id)
        dismissed = bool(getattr(owner, "builtin_preset_dismissed", False)) if owner else False
        guard = None if dismissed else presets_mod.build_guard_config()

    return row, presets_mod.merge_configs(base, guard)


def current_user_name(db: Session, user_id: int) -> str:
    """取用户名，供预设里的 `{{user}}` 宏使用。取不到就返回空串（宏替换成空）。

    ★ 做成公开函数是因为**有三处要用同一个口径**：
      真正发请求、`/sessions/{id}` 的提示词预览、预设装配预览。
      任何一处口径不同，就会出现"预览显示 A、实际发的是 B"。
    """
    row = db.get(User, user_id)
    return str(getattr(row, "username", "") or "") if row is not None else ""


def _latest_user_text(history: list[Message]) -> str:
    """取最后一条用户消息作为检索 query。

    ★ 为什么用用户新说的这句，而不是整个上下文？
      检索的语义单位是"用户现在想聊什么"。把角色的回复也拼进去，
      会让 query 被风格化的叙事文本带偏，召回质量反而下降。
    """
    for item in reversed(history):
        if getattr(item, "role", "") == "user":
            return str(getattr(item, "content", "") or "").strip()
    return ""


def remember_turn(
    *,
    user_id: int,
    session_id: int,
    user_message: Message,
    assistant_message: Message,
    char_name: str | None = None,
) -> str | None:
    """把这一轮对话写进长期记忆（失败只记日志，不影响对话）。"""
    return memory_mod.remember_turn(
        user_id=user_id,
        session_id=session_id,
        user_message=user_message,
        assistant_message=assistant_message,
        char_name=char_name,
    )


def _release_client(adapter: Any) -> None:
    """辅助请求和失败清理的关闭异常保留诊断，不覆盖原始异常。"""
    if adapter is not None:
        try:
            adapter.close()
        except Exception as exc:
            logger.warning("模型连接关闭失败 | type={}", type(exc).__name__)


@contextmanager
def summary_adapter(
    db: Session, session: NarrativeSession, settings: dict, primary: LLMProvider | None = None,
    *, borrowed: Any = None,
) -> Iterator[Any]:
    """自动总结可借用对话连接。手动总结只创建实际选用的客户端。"""
    if settings.get("mode") == summary_mod.MODE_COPY:
        yield None
        return
    if primary is None:
        primary = require_provider(db, session)
    selected = settings.get("provider_id")
    own = None
    if selected and int(selected) != primary.id:
        try:
            row = provider_service.find_owned_provider(db, session.user_id, int(selected))
            if row is None or not row.is_active:
                raise ValueError("配置不存在或已停用")
            own = build_adapter(row)
        except Exception as exc:
            logger.warning("总结配置不可用，退回会话模型 | session_id={} type={}", session.id, type(exc).__name__)
    if own is None and borrowed is None:
        own = build_adapter(primary)
    try:
        yield own if own is not None else borrowed
    finally:
        _release_client(own)


def _persist_summary(db: Session, session: NarrativeSession, context: ContextPlan) -> None:
    """把被裁掉的消息并进滚动总结，并记录覆盖到哪一条。

    ★ 为什么要记 summarized_until_message_id？
      否则下一轮又会把"最早的若干条"重新压一遍，摘要里全是重复内容。
      它同时是"下次从哪开始裁剪"的依据（字段早就为这个设计预留了）。
    ★ 第八轮起走 `summary.append_dropped`：**并进同一份正文**（替换而不是叠加），
      覆盖区间也一起推进 —— 与"每 N 轮分层合并"共用一份总结，不会出现两份前情提要。
    """
    last_dropped = context.dropped_messages[-1] if context.dropped_messages else None
    if last_dropped is None:
        return

    changed = summary_mod.append_dropped(
        session, context.dropped_messages, load_history(db, session.id)
    )
    if not changed:
        return
    db.commit()
    db.refresh(session)
    logger.info(
        "上下文超预算，已并进滚动总结 | session_id={} 丢弃 {} 条 覆盖至第 {} 轮",
        session.id,
        len(context.dropped_messages),
        session.summary_to_round,
    )


# ==================================================================
#  落库
# ==================================================================
def load_history(db: Session, session_id: int) -> list[Message]:
    """取全部消息历史（升序）。

    ★ 这里取**全部**而不是只取最近 N 条，因为裁剪需要知道被丢掉了什么
      （要生成摘要）。真正怕的是"把整个库读进内存"，
      而单条会话的消息量级（几千条、几 MB）远达不到那个程度。
    """
    from sqlalchemy import select

    rows = list(
        db.scalars(
            select(Message).options(
                defer(Message.reasoning), defer(Message.images_json),
                defer(Message.state_meta_json), defer(Message.state_raw_json),
                defer(Message.usage_json),
            ).where(
                Message.session_id == session_id
            ).order_by(Message.id)
        ).all()
    )
    return rows


def _translate_adapter(db: Session, session: NarrativeSession, provider_id: int | None) -> Any | None:
    """翻译中间件用哪个模型：用户单独指了一个就用它，否则跟随**会话模型**。

    ★ 与"总结用单独模型"同一套容错：配置被删/停用时退回会话模型；
      会话模型都建不出来（没配 key 之类）就返回 None —— 翻译直接跳过，
      绝不让"翻译"这件事把对话弄失败。
    """
    row = None
    if provider_id:
        try:
            candidate = provider_service.find_owned_provider(db, session.user_id, provider_id)
            if candidate is not None and candidate.is_active:
                row = candidate
            else:
                logger.warning(
                    "翻译模型配置不可用，已退回会话模型 | session_id={} provider_id={}",
                    getattr(session, "id", None),
                    provider_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("翻译模型配置读取失败 | provider_id={} err={}", provider_id, exc)
    try:
        source = row or require_provider(db, session)
        return build_adapter(source)
    except Exception as exc:  # noqa: BLE001
        logger.warning("翻译中间件拿不到可用模型，本次跳过 | session_id={} err={}", getattr(session, "id", None), exc)
        return None


def _run_translation(adapter, text, settings, direction):
    """输入、输出和手动翻译共用的调用边界，失败时也归还连接。"""
    try:
        return translate_mod.run(
            text, settings, direction=direction, adapter=adapter, provider_id=settings.get("provider_id"),
        )
    finally:
        _release_client(adapter)


def _translate_input(
    db: Session, session: NarrativeSession, text: str, notes: list[str] | None
) -> tuple[str, translate_mod.TranslationOutcome | None]:
    """输入侧翻译：把用户的话译成"卡的语言"再发给模型。

    返回 `(模型要看到的文本, 结果或 None)`。结果的 `text` 已被换成**用户原话**
    （输入侧的"另一份文本"是原文，不是译文 —— 界面默认显示原文）。
    ★ 只有**启用且模式是 middleware** 时才真的调用模型；`prompt` 模式返回原样。
    """
    settings = translate_mod.load_settings(session)
    if not translate_mod.uses_model(settings, translate_mod.DIRECTION_INPUT):
        return text, None
    adapter = _translate_adapter(db, session, settings.get("provider_id"))
    outcome = _run_translation(adapter, text, settings, translate_mod.DIRECTION_INPUT)
    if not outcome.ok:
        # 跳过（已经是目标语言 / 太长）不打扰用户；真失败才说一句
        if outcome.error and notes is not None:
            notes.append(
                f"翻译中间件没能把你的输入译成{outcome.lang}（{outcome.error}），"
                "这一轮按原文发出。"
            )
        return text, None
    translated = outcome.text
    # 另一份 = 用户原文（不变量：`translation.text` 永远是"给人看的那一份"）
    outcome.text = text
    if notes is not None:
        notes.append(f"你的输入已译成{outcome.lang}再发给模型（{outcome.tokens} token）。")
    return translated, outcome


def save_user_message(db: Session, session: NarrativeSession, content: str, *, request_key: str | None = None) -> Message:
    """先落库用户消息（见模块文档的说明）。

    ★ 骰子指令在这里**掷定**（`/r 3d6`、`掷骰 1d20+5`）：这是用户消息唯一的落库点，
      骰点写进 `messages.rolls_json` 之后就不会再变 —— 刷新界面、重新生成、
      「查看提示词」预览读到的都是同一组数字（骰点不能重掷，重掷等于抽卡）。
      没有启用骰子插件时这里什么都不做（连扫描都跳过）。

    ★ 翻译中间件（输入侧）也在这里生效：`content` 存的是**模型看到的文本**（译文），
      用户原话存进 `translation_json.text`（界面默认显示原文，可切换）。
      于是提示词装配不需要任何"替换历史"的机制 —— 少一处改动就少一处不一致。
    """
    if request_key:
        existing = db.scalar(select(Message.id).where(
            Message.session_id == session.id, Message.request_key == request_key
        ))
        if existing is not None:
            raise ConflictError("这条消息已接收，请刷新查看原回复", detail={"message_id": existing})
    text = content.strip()
    if not text:
        raise BadRequestError("消息内容不能为空")

    rolls: list = []
    rolls_json: str | None = None
    spec = plugin_runtime.dice_spec(plugin_service.load_enabled(db, session.user_id, kinds=("dice",)))
    if spec is not None:
        rolls = dice_mod.scan_commands(text, spec)
        rolls_json = dice_mod.dumps(
            rolls, show_detail=bool(spec.get("show_detail", True))
        )

    translate_notes: list[str] = []
    model_text, input_outcome = _translate_input(db, session, text, translate_notes)
    if input_outcome is not None and input_outcome.used_model:
        # 翻译消耗计进会话累计（"累计 token"必须如实反映真实花费）
        session.total_tokens = (session.total_tokens or 0) + int(input_outcome.tokens or 0)
    for note in translate_notes:
        logger.info("翻译中间件（输入侧） | session_id={} note={}", session.id, note)

    message = Message(
        session_id=session.id,
        role="user",
        request_key=request_key,
        checkpoint_json=timeline.capture(db, session),
        content=model_text,
        token_count=estimate_tokens(model_text),
        model_name=None,
        rolls_json=rolls_json,
        translation_json=translate_mod.dumps(input_outcome),
    )
    db.add(message)
    session.message_count = (session.message_count or 0) + 1
    session.last_active_at = sessions.now()
    db.commit()
    db.refresh(message)
    db.refresh(session)
    return message


@dataclass
class _DisplayText:
    """只为"写长期记忆"准备的一份文本替身（`remember_turn` 只读 content/id）。"""

    content: str
    id: int | None = None


def _display_message(message: Message) -> Any:
    """写记忆时用**给人看的那一份**文本。

    ★ 为什么不是 `content`：跨语言会话里，用户用中文提问、检索也是中文，
      而 `content` 在输入侧是译文、在输出侧是模型原文。把外语原文写进记忆库，
      下一轮用中文提问就召回不到 —— 记忆要按"用户读到的语言"存才有用。
    """
    data = translate_mod.loads(getattr(message, "translation_json", None))
    if data and data.get("text"):
        return _DisplayText(content=str(data["text"]), id=getattr(message, "id", None))
    return message


def translate_one(
    db: Session, session: NarrativeSession, message: Message
) -> tuple[translate_mod.TranslationOutcome | None, str]:
    """按需翻译**单独一条**消息（用户在消息上点「🌐 翻译」）。

    ★ 与自动翻译（`translate_reply` / `_translate_input`）的**唯一区别**：
      **不看总开关与模式** —— 点这一下就是用户的同意（与"立即总结"同一个哲学：
      需要用户花钱的选择权交给他）。其余全部复用：同一份设置（目标语言 / 指定模型）、
      同一套跳过判据、同一条降思考闸门、同一个 `translation_json` 形状
      （`content` 仍是模型看到的那份，`translation.text` 仍是给人看的那份）。
    ★ 已有译文的消息**不重译**：否则会把"原文/译文"的关系冲掉
      （输入侧消息的 `translation.text` 是用户原话，重译会让它变成译文 —— 那是数据损失）。
    ★ 返回 `(结果或 None, 给用户的一句话)`：跳过/失败都要如实说，不许静默什么都不做。
    """
    existing = translate_mod.loads(getattr(message, "translation_json", None))
    if existing and existing.get("text"):
        return None, "这条已经有译文了，没有重复调用模型。"

    settings = translate_mod.load_settings(session)
    # ★ 点这一下就是同意：**绕过总开关与模式**（`run()` 会检查它们）。
    #   其余判据（已经是目标语言 / 太长 / 没有模型配置）一律照旧，跳过原因如实回报。
    run_settings = dict(settings)
    run_settings["enabled"] = True
    run_settings["mode"] = translate_mod.MODE_MIDDLEWARE
    body = str(message.content or "")
    if not body.strip():
        return None, "这条消息是空的，没什么可译。"
    if len(body) > translate_mod.MAX_CHARS:
        return None, f"这条太长（{len(body)} 字 > {translate_mod.MAX_CHARS}），没有翻译。"
    lang = str(settings.get("target_lang") or translate_mod.DEFAULT_TARGET_LANG)
    if translate_mod.looks_like(body, lang):
        return None, f"这条看起来已经是{lang}，不需要翻译。"

    provider_id = settings.get("provider_id")
    adapter = _translate_adapter(db, session, provider_id)
    if adapter is None:
        return None, "没有可用的模型配置，这次没有翻译。"
    outcome = _run_translation(adapter, body, run_settings, translate_mod.DIRECTION_REPLY)

    if not outcome.ok:
        reason = outcome.error or outcome.skipped or "未知原因"
        return None, f"翻译没成功（{reason}），已保留原文。"

    message.translation_json = translate_mod.dumps(outcome)
    if outcome.used_model and outcome.tokens:
        # 与自动翻译同一条口径：花在翻译上的钱必须计进会话累计
        session.total_tokens = (session.total_tokens or 0) + int(outcome.tokens)
    db.commit()
    db.refresh(message)
    db.refresh(session)
    logger.info(
        "按需翻译单条消息 | session_id={} message_id={} lang={} tokens={}",
        session.id,
        message.id,
        outcome.lang,
        outcome.tokens,
    )
    return outcome, f"已译成{outcome.lang}（{outcome.tokens} token）"


def translate_reply(
    db: Session,
    session: NarrativeSession,
    message: Message,
    notes: list[str] | None = None,
) -> str | None:
    """输出侧翻译：回复落库之后，把模型原文译成目标语言并存进消息上。

    返回译文（没译就 None）。**任何失败都只记 notes / 日志，绝不影响这一轮回复**。
    ★ 为什么在落库之后做：回复是流式逐字显示给用户的（那时还没有完整文本），
      翻译必须有完整回复才能做。所以用户会先看到原文，随后界面刷新成译文。
    """
    settings = translate_mod.load_settings(session)
    if not translate_mod.uses_model(settings, translate_mod.DIRECTION_REPLY):
        return None
    adapter = _translate_adapter(db, session, settings.get("provider_id"))
    outcome = _run_translation(adapter, message.content, settings, translate_mod.DIRECTION_REPLY)
    if not outcome.ok:
        if outcome.error and notes is not None:
            notes.append(
                f"翻译中间件没能把回复译成{outcome.lang}（{outcome.error}），已保留原文。"
            )
        return None

    message.translation_json = translate_mod.dumps(outcome)
    if outcome.used_model and outcome.tokens:
        session.total_tokens = (session.total_tokens or 0) + int(outcome.tokens)
    db.commit()
    db.refresh(message)
    db.refresh(session)
    logger.info(
        "回复已翻译 | session_id={} lang={} 用模型={} tokens={}",
        session.id,
        outcome.lang,
        outcome.used_model,
        outcome.tokens,
    )
    if notes is not None:
        notes.append(
            f"本轮回复已由翻译中间件译成{outcome.lang}（{outcome.tokens} token），"
            "消息下方可切换原文 / 译文。"
        )
    return outcome.text


def _dice_notes(rolls: list[Any]) -> list[str]:
    """把骰点里**需要特意告诉用户**的事变成提醒。

    ★ 正常的点数不提醒：它已经替换进正文、界面上还有一颗骰子气泡
      （每轮都弹一次"掷了 1d20 = 13"是噪音）。
      只有"模型写了坏表达式"这种事必须说 —— 否则用户只会看到一句
      "（掷骰失败：……）"埋在正文里，不知道是模型的问题还是插件的问题。
    """
    errors = [item for item in rolls if str(getattr(item, "error", ""))]
    if not errors:
        return []
    detail = "；".join(str(item.error) for item in errors)
    return [
        f"模型这一轮请求掷骰，但有 {len(errors)} 次没有掷成：{detail}。"
        "点数没有被编造，请让它按正确写法重试（例：`<roll>1d20+5</roll>`）。"
    ]


def _usage_json(usage: TokenUsage | None, estimated_input_tokens: int | None) -> str | None:
    """把这一轮的真实用量打包成落库 JSON（含**我们发出去前对输入的估算**）。

    ★ 为什么要带上估算：`messages.token_count` 只存 completion 那一半、
      `sessions.total_tokens` 只存累计总和 ⇒ 事后回答不了"启发式估算 vs 厂商
      `prompt_tokens` 差多少"（论文里一直只能写"未做过对照实测"）。
      两份数字放在同一行，`scripts/token_accuracy.py` 只读回放即可出对照表（不花钱）。
    ★ 厂商没给 usage（中断 / 网关不返回）时返回 None，脚本会如实标注样本数。
    """
    if usage is None or usage.is_empty:
        return None
    payload = dict(usage.to_dict())
    payload["estimated_input_tokens"] = int(estimated_input_tokens or 0)
    return json.dumps(payload, ensure_ascii=False)


def save_assistant_reply(
    db: Session,
    session: NarrativeSession,
    *,
    content: str,
    model_name: str | None,
    token_count: int,
    latency_ms: int | None,
    usage: TokenUsage | None = None,
    estimated_input_tokens: int | None = None,
    notes: list[str] | None = None,
    reasoning: str | None = None,
    action: game_turn.Turn | None = None,
    player: Message | None = None,
    memories: story_memory.Extraction | None = None,
    pov: npc.Perspective | None = None,
) -> Message:
    """助手回复落库，并更新会话统计。

    ★ 这里是**所有路径唯一的落库点**（流式 / 非流式 / 中断保留），
      所以"收状态块"也放在这里：剥掉 `<state>` 块 → 校验 → 写回会话，
      并把校验提醒追加进调用方的 `notes`（前端能看到"HP 越界已夹住"这类说明）。

    ★ 纯聊天会话例外：它压根没被要求输出状态块，所以
      ① 仍然把可能出现的 `<state>` 剥掉（绝不能让用户看到原始 JSON），
      ② 但**不落库、也不提醒** —— 我们没要求它，就不能反过来怪它。
    ★ 卡没有定义状态栏（空 schema）时同理：apply_reply 只剥块、不落库、不提醒。

    ★ 骰子（`<roll>` 标签）也在这里结算，理由与状态块完全相同：
      这是唯一的落库点，而"这一轮到底掷出了几点"事后无法从正文反推
      （标签已被替换成明文）。标签**无论插件是否启用都会被剥掉** ——
      绝不能让用户看到 `<roll>1d20</roll>` 这种原始协议文本。
    ★ 卡自带的状态块（2026-10-20，第二状态存储）：由 `state.apply_reply_with_meta`
      内部先认出来、剥掉、落进 `card_states`（卡没声明 schema 时 `<state>` 归作者，
      声明了则归系统），再照常处理本系统的 `<state>`。卡状态**不注入提示词**。
      所以这里并不需要额外的分支 —— 那正是"只在唯一落库点做"的好处。
    """
    card_hit: dict[str, Any] | None = None
    if action is not None:
        if not state_mod.extract_state_block(content)[0].strip():
            raise BadRequestError("模型没有返回剧情正文，本次行动未结算。请重试。")
    if sessions.is_pure_chat(session):
        content, _ = state_mod.extract_state_block(content)
        state_meta = {"required": False}
        raw_state = None
    else:
        discoveries = [] if action and action.dynamic else None
        content, state_notes, state_meta = state_mod.apply_reply_with_meta(
            session, content, expire_suggestions=True, world_sink=discoveries
        )
        if action is not None:
            if not content.strip():
                raise BadRequestError("模型缺少剧情正文，本次行动未执行。")
            allow_discoveries = not action.quiet_wait and not (
                pov and pov.isolate and (pov.private or pov.sealed_context)
            )
            action.apply(
                session,
                player,
                discoveries[0] if discoveries and allow_discoveries else None,
            )
        # ★ 原始 <state> 块单独落一列（界面「看作者原格式」用）：卡作者写的复杂排版
        #   被解析成结构化字段后就没了，留一份原文；遥测里不带它（漂移统计只认 counts）。
        raw_state = state_meta.pop("raw", None)
        # ★ 卡自带的状态块（第二状态存储）：在这里 pop 出来，下面**同一事务**里写库。
        #   为什么不在 state.py 里写：那时候回复还没落库，另开连接会
        #   ① SQLite 上两把写锁互等（database is locked）；
        #   ② 卡状态可能先于回复可见，指向一条还不存在的消息。
        card_hit = state_meta.pop("card_state", None)
        if action is not None and action.report:
            state_meta["game"] = action.report
        if getattr(session, "game_rev", None):
            rules,settled = game_core.gameplay(session)
            if rules.dialogue_entry:
                game_turn.sync(session, rules, settled)
        if notes is not None:
            notes.extend(state_notes)

    dice_spec = plugin_runtime.dice_spec(plugin_service.load_enabled(db, session.user_id, kinds=("dice",)))
    # 游戏检定已经完成，模型重复写出的掷骰标记不应再产生一颗骰子。
    checked = action and action.report and action.report.get("roll")
    content, dice_rolls = dice_mod.resolve_model_rolls(content, None if checked else dice_spec)
    # ★ 生图标签无论插件是否启用都要剥掉（与 <roll> 同一条纪律）：
    #   绝不能让用户看到 <hne-image>…</hne-image> 这种原始协议文本。
    #   真正生成图片在回复落库之后（见 reply / stream_reply），
    #   这里只是最后一道兜底。
    content, _image_requests = imagegen_rules.split_requests(content)
    if notes is not None and dice_spec is not None:
        notes.extend(_dice_notes(dice_rolls))

    message = Message(
        session_id=session.id,
        role="assistant",
        content=content,
        token_count=int(token_count or 0),
        model_name=model_name,
        latency_ms=latency_ms,
        # ★ 思考过程（2026-10-13）：推理模型的 reasoning_content 落库，
        #   这样"换个预设后模型的思考变了没有"可以回看、可以对比（见模型的列注释）。
        #   普通模型没有思考 ⇒ 存 NULL（而不是空字符串）。
        #   ★ 是否落库由**模型配置里的开关**决定（默认开，见 should_store_reasoning）：
        #     关掉就回到以前的样子 —— 思考只在流式时显示一眼、不落库。
        reasoning=(reasoning or None) if should_store_reasoning(db, session) else None,
        # ★ 状态遥测：这一轮模型自称的状态与校验后落库的状态差在哪。
        #   必须在这里写（落库的唯一入口），事后无法从正文反推 —— `<state>` 已被剥掉。
        #   `required=False` 表示这一轮压根没要求输出状态块（纯聊天 / 卡没声明状态栏），
        #   统计漂移时**不该**把它算成"漏输出"。
        state_meta_json=json.dumps(state_meta, ensure_ascii=False)
        if state_meta
        else None,
        # ★ 原始 <state> 文本：留给界面「看作者原格式」（解析成字段后原排版就没了）
        state_raw_json=raw_state,
        # ★ 骰点：模型请求的点数（或"它写了个坏表达式"这件事）也在这里落库
        rolls_json=dice_mod.dumps(
            dice_rolls,
            show_detail=bool(dice_spec.get("show_detail", True)) if dice_spec else True,
        ),
        # ★ 逐轮真实用量（第十六轮）：厂商的 prompt/completion/reasoning 分项 +
        #   **我们发出去前对输入的估算** —— 有了它才能回答"启发式估算 vs 厂商 prompt_tokens
        #   差多少"（`scripts/token_accuracy.py` 只读回放，不额外花钱）。
        #   厂商没给 usage（中断 / 某些网关）时留 NULL，脚本会如实标注样本数。
        usage_json=_usage_json(usage, estimated_input_tokens),
    )
    db.add(message)
    session.message_count = (session.message_count or 0) + 1
    if pov and pov.shared_frames:
        from . import npc_shared

        npc_shared.remember_reply(db, session, pov, content)
    if pov and pov.world_history:
        if not pov.private and not pov.sealed_context and not (action and action.quiet_wait):
            pov.world_history.observe(content)
        if notes is not None:
            notes.extend(dict.fromkeys(pov.world_history.warnings[:2]))
    if (
        pov
        and player
        and player.checkpoint_json
        and (action is None or pov.decision or pov.reviews or pov.shared)
    ):
        checkpoint = json.loads(player.checkpoint_json)
        if action is None:
            checkpoint["action"] = {
                "activity": {"batch": pov.batch}
                if pov.batch is not None
                else next((e for e in pov.events if e["kind"] != "传话"), None)
            }
        if pov.shared:
            checkpoint["action"]["shared"] = pov.shared
        if pov.reviews:
            checkpoint["action"]["reviews"] = pov.reviews
        if pov.decision:
            checkpoint["action"]["social"] = pov.decision
        player.checkpoint_json = game_core.dump(checkpoint)
    if pov and pov.blocked and notes is not None:
        notes.append(pov.blocked)
    story_memory.persist(db, session, player, message, memories, notes, pov=pov)
    if card_hit is not None:
        # ★ 先把消息 flush 出去拿到 id（卡状态要记"来自哪条消息"），
        #   再写卡状态 —— 两步都在下面同一次 commit 里。
        db.flush()
        previous = card_state_mod.latest(int(session.id), db=db)
        diff = card_state_mod.diff_fields((previous or {}).get("value"), card_hit.get("value"))
        saved = card_state_mod.save(
            db,
            session,
            card_hit,
            message_id=message.id,
            drift=diff if any(diff.values()) else None,
        )
        if saved is not None and any(diff.values()) and notes is not None:
            notes.extend(card_state_mod.drift_notes(diff))
    # ★ total_tokens 统计的是"累计消耗"，所以把输入与输出都算进去；
    #   只算输出会让用户严重低估成本（长会话里输入往往远大于输出）
    if usage is not None and usage.total_tokens:
        session.reported_tokens = (session.reported_tokens or 0) + int(usage.total_tokens)
    spent = usage.total_tokens if usage is not None and usage.total_tokens else token_count
    session.total_tokens = (session.total_tokens or 0) + int(spent or 0)
    session.last_active_at = sessions.now()
    db.commit()
    db.refresh(message)
    db.refresh(session)
    return message


def touch_session(db: Session, session: NarrativeSession) -> None:
    """只更新活跃时间（用于"回复失败但用户确实说过话"的场景）。"""
    session.last_active_at = sessions.now()
    db.commit()


# ==================================================================
#  非流式
# ==================================================================
def reply(db: Session, session: NarrativeSession, user_message: Message) -> tuple[Message, ChatResult, PreparedTurn]:
    """非流式：一次性拿到完整回复。"""
    history = load_history(db, session.id)
    turn = prepare_turn(db, session, history)

    started = time.perf_counter()
    try:
        result = turn.adapter.chat(build_request(adapter=turn.adapter, plan=turn.context))
        memories = None
        if story_memory.needed(turn.story, result.content, result.finish_reason):
            memories = story_memory.extract(turn.adapter, turn.story, result.content)
    except BaseException:
        # 调用失败也要更新活跃时间：用户确实说过话，列表排序应当把它顶上来
        touch_session(db, session)
        raise
    finally:
        turn.adapter.close()

    latency_ms = result.latency_ms or int((time.perf_counter() - started) * 1000)
    # ★ 先取出模型请求的配图描述，再把标签从正文里剥掉；
    #   图片在回复落库之后才生成（失败也不能影响这条回复）。
    content, image_requests = imagegen_rules.split_requests(result.content)
    if (
        turn.pov or (turn.game and (turn.game.changes_game or turn.game.dynamic))
    ) and result.finish_reason in ("length", "content_filter"):
        raise BadRequestError("模型回复不完整，行动未执行，请重试")
    message = save_assistant_reply(
        db,
        session,
        content=content,
        model_name=result.model or turn.provider_row.model_name,
        action=turn.game,
        player=user_message,
        memories=memories,
        pov=turn.pov
        if result.finish_reason not in ("length", "content_filter")
        else None,
        token_count=result.usage.completion_tokens or estimate_tokens(result.content),
        latency_ms=latency_ms,
        usage=result.usage,
        estimated_input_tokens=turn.context.estimated_tokens,
        # 状态校验的提醒挂到 ChatResult.notes 上，一路带到界面
        notes=result.notes,
        # ★ 顺手修掉项目自己记下的"两边能力不对称"：非流式接口本来也拿得到
        #   `ChatResult.reasoning`（app/llm/schema.py 里写着"对推理模型来说，
        #   思考过程有时比正文更有价值"），却一直被丢掉、既没返回也没落库。
        reasoning=result.reasoning,
    )
    # ★ 落库成功之后才写长期记忆：顺序反了会出现"记忆里有、对话记录里没有"的幽灵内容
    #   ★ 翻译中间件：先把回复译好（如果开了），再写记忆 ——
    #     写进记忆的是**给人看的那一份**（见 _display_message）。
    translate_reply(db, session, message, result.notes)
    if not (turn.pov and turn.pov.isolate):
        remember_turn(
            user_id=session.user_id,
            session_id=session.id,
            user_message=_display_message(user_message),
            assistant_message=_display_message(message),
            char_name=getattr(turn.card, "name", None),
        )
    # ★ 生图放在"落库 + 翻译 + 记忆"之后：
    #   前面三步任何一步失败都不该让用户连配图都看不到；反过来，配图失败也不该
    #   影响已经保存/已经译好的正文。
    image_outcome = imagegen_service.maybe_generate(
        db,
        session,
        message,
        card_name=str(getattr(turn.card, "name", "") or ""),
        user_name=current_user_name(db, session.user_id),
        requests=image_requests,
    )
    if image_outcome is not None and image_outcome.error:
        result.notes.append(image_outcome.error)
    return message, result, turn


# ==================================================================
#  流式
# ==================================================================
def stream_reply(
    db: Session, session: NarrativeSession, user_message: Message, *,
    regenerate: bool = False, replacement: str | None = None
) -> Iterator[tuple[str, Any]]:
    """流式：逐段产出 (事件类型, 数据)。

    ★ 事件类型与前端约定（也是 SSE 的 event 名）：
        meta        元信息（模型名、提示词来源、上下文裁剪情况）
        notes       适配层为满足协议所做的调整（可能没有）
        reason      推理模型的思考过程增量
        delta       正文增量
        translating ★ 翻译中间件开始工作（**只在确实要调模型时**发；正文此刻已经流完了）
        done        收尾（用量、消息 id、耗时、译文）
        error       出错（★ 必须发出去，不能让前端看到"连接莫名断了"）

    ★ 关于数据库会话：
      这个函数是**同步生成器**，由接口层的 async 生成器用
      run_in_threadpool 逐步驱动。所以这里的 db 操作都在线程池里执行，
      不会阻塞事件循环 —— 这是本项目「同步 ORM + 异步流式」的落点。
    """
    history = load_history(db, session.id)
    targets = [m for m in history if m.id > user_message.id] if regenerate else []
    draft = None
    if targets or replacement is not None:
        history = [m for m in history if m.id <= user_message.id]
        draft = timeline.candidate(session, history)
        if replacement is not None:
            # 临时消息不加入 ORM。上游失败或用户停止时，连原来的提问也保持原样。
            history[-1] = Message(
                id=user_message.id, session_id=session.id, role="user",
                content=replacement, token_count=estimate_tokens(replacement),
                created_at=user_message.created_at,
            )
    try:
        turn = prepare_turn(db, draft or session, history, staging=draft is not None)
    except BaseException:
        if draft is None:
            touch_session(db, session)
        raise

    adapter = turn.adapter
    started = time.perf_counter()

    buffer: list[str] = []
    reasoning: list[str] = []
    usage: TokenUsage | None = None
    finish_reason: str | None = None
    notes: list[str] = []

    try:
        yield "meta", {
            **turn.to_meta(),
            "model_name": turn.provider_row.model_name,
            "provider_name": turn.provider_row.name,
        }
        for chunk in adapter.stream_chat(build_request(adapter=adapter, plan=turn.context)):
            if chunk.notes:
                # 适配层改动过用户参数时必须回报（红线：拒绝静默降级）
                notes.extend(chunk.notes)
                yield "notes", {"notes": list(chunk.notes)}
            if chunk.reasoning_delta:
                reasoning.append(chunk.reasoning_delta)
                yield "reason", {"delta": chunk.reasoning_delta}
            if chunk.delta:
                buffer.append(chunk.delta)
                yield "delta", {"delta": chunk.delta}
            if chunk.usage is not None:
                usage = chunk.usage
            if chunk.finish_reason:
                finish_reason = chunk.finish_reason
        memories = None
        if turn.story and turn.story.mode != "off":
            rendered = "".join(buffer)
            if story_memory.needed(turn.story, rendered, finish_reason):
                yield "notes", {"notes": ["正在整理本轮剧情记忆…"]}
                memories=story_memory.extract(adapter,turn.story,rendered)
    except BaseException:
        # 调用中途失败：把已经生成的部分**保留下来**（用户至少看到了那些字），
        # 然后让异常继续往上抛，由接口层发 error 事件
        # ★ 判据是"正文**或思考**有东西就留"（2026-10-13 改）：
        #   推理模型常常先想很久、正文一个字都还没吐 —— 只看 buffer 的话，
        #   这一轮会什么都不存，用户回来看到"自己那句话孤零零摆着"，思考一起没了。
        if draft is not None:
            # 中断的候选不得覆盖原稿。普通发送仍按原约定保留中断正文。
            raise
        if buffer or reasoning:
            _keep_partial(db, session, turn, "".join(buffer), reasoning, usage, started)
        else:
            touch_session(db, session)
        raise
    finally:
        adapter.close()

    content = "".join(buffer)
    # ★ 先剥掉生图标签，再做"空回复"判断：
    #   一条只写了 <hne-image>…</hne-image> 的回复，剥完就是空正文 —— 不能当成正常回复落库。
    content, image_requests = imagegen_rules.split_requests(content)

    # ★ 与适配层的 _raise_if_no_content 保持同一套语义，只是这里不能"抛"
    #   （已经 yield 过内容，抛异常只会让前端看到一个断掉的流）：
    #   改成产出一个明确的 error 事件，把原因说清楚。
    if not content.strip():
        if finish_reason == "length" and not reasoning:
            reason_text = (
                "模型输出被 max_tokens 截断，且没有产生正文。"
                "推理模型会先把输出配额花在思考上，请调大「最大输出 Token」。"
            )
        elif reasoning:
            reason_text = "模型只返回了思考过程，没有产生正文。请调大「最大输出 Token」。"
        else:
            reason_text = "模型返回了空回复。"
        detail = {
            "finish_reason": finish_reason,
            "usage": usage.to_dict() if usage else None,
            "reasoning_preview": "".join(reasoning)[:200],
        }
        # ★ 同上：只想着、还没写正文也要留（否则用户看到的是"什么都没有"）
        if draft is not None:
            reason_text += " 已保留原回复。"
        elif content.strip() or reasoning:
            _keep_partial(db, session, turn, content, reasoning, usage, started)
        else:
            touch_session(db, session)
        yield "error", {
            "code": "LLM_EMPTY_REPLY",
            "message": reason_text,
            "status": 502,
            "detail": detail,
        }
        return

    # 重写会移除后续剧情。只收到片段、缺失结束信号时，不能当作完整的替代稿。
    if (
        draft is not None
        or turn.pov
        or (turn.game and (turn.game.changes_game or turn.game.dynamic))
    ) and finish_reason in (None, "length", "content_filter"):
        reason = {
            None: "服务商没有返回生成完成标记",
            "length": "新回复超过输出上限，可调大最大输出 Token 后重试",
            "content_filter": "服务商停止了这次输出",
        }[finish_reason]
        yield "error", {
            "code": "LLM_INCOMPLETE_REPLY",
            "message": f"{reason}。已保留原剧情。" if draft is not None else f"{reason}。本次行动未执行，可重试。",
            "status": 502,
            "detail": {"finish_reason": finish_reason},
        }
        return

    latency_ms = int((time.perf_counter() - started) * 1000)
    cleanup = None
    try:
        if draft is not None:
            if replacement is not None:
                sessions.apply_message_edit(user_message, replacement)
            cleanup = timeline.truncate(db, session, history, targets, user_message.checkpoint_json, draft)
        message = save_assistant_reply(
            db,
            session,
            content=content,
            model_name=_effective_model_name(turn),
            action=turn.game,
            player=user_message,
            memories=memories,
            pov=turn.pov,
            token_count=(usage.completion_tokens if usage else 0)
            or estimate_tokens(content),
            latency_ms=latency_ms,
            usage=usage,
            estimated_input_tokens=turn.context.estimated_tokens,
            # 状态校验的提醒随 "done" 事件一起发给前端
            notes=notes,
            # ★ 流式这一轮攒下来的思考过程，一并落库（见模型的 reasoning 列注释）
            reasoning="".join(reasoning),
        )
    except BaseException:
        db.rollback()
        raise
    if cleanup is not None:
        timeline.after_commit(db, session, *cleanup)
    # ★ 翻译中间件：先把回复译好，再写记忆（记忆写"给人看的那一份"，见 _display_message）
    #   ★ 译之前先告诉前端一声：这一步是**同步的模型调用**（实测好几秒），
    #     不提示的话用户看完英文原文就干等，会以为界面卡住了。
    #     只在**确实会调模型**时才提示（同一套跳过判据），否则"提示了却没译"更让人困惑。
    tr_settings = translate_mod.load_settings(session)
    if translate_mod.will_call_model(
        tr_settings, translate_mod.DIRECTION_REPLY, message.content
    ):
        yield "translating", {
            "direction": translate_mod.DIRECTION_REPLY,
            "lang": tr_settings.get("target_lang"),
        }
    translate_reply(db, session, message, notes)
    if not (turn.pov and turn.pov.isolate):
        remember_turn(
            user_id=session.user_id,
            session_id=session.id,
            user_message=_display_message(user_message),
            assistant_message=_display_message(message),
            char_name=getattr(turn.card, "name", None),
        )

    # ------------------------------------------------------------------
    #  ★ 生图：正文已经完整流给用户了，这里才开始画。
    #  先发 image_start 让界面显示"正在配图…"，再同步执行（最多 timeout 秒），
    #  最后用 image 事件把结果送回。失败只发 image.error + 一条提示，
    #  绝不让整条 SSE 变成 error（用户已经看到正文了）。
    # ------------------------------------------------------------------
    image_plan = imagegen_service.plan_turn(
        db,
        session,
        message,
        card_name=str(getattr(turn.card, "name", "") or ""),
        user_name=current_user_name(db, session.user_id),
        requests=image_requests,
    )
    if image_plan is not None:
        yield "image_start", {"count": len(image_plan.prompts)}
        image_outcome = imagegen_service.execute_plan(db, session, message, image_plan)
        # ★ 错误只走 image 事件：再塞进 done.notes 会在气泡里显示两遍。
        yield "image", {
            "images": image_outcome.images,
            "error": image_outcome.error,
        }

    truncated = finish_reason == "length"
    if truncated:
        notes.append(
            "模型输出达到 max_tokens 上限被截断（该上限包含思考过程 token），"
            "本轮回复可能不完整。"
        )

    yield "done", {
        "message_id": message.id,
        "model_name": message.model_name,
        "latency_ms": latency_ms,
        "finish_reason": finish_reason,
        "truncated": truncated,
        "usage": (usage or TokenUsage()).to_dict(),
        "token_count": message.token_count,
        "reasoning": "".join(reasoning),
        "notes": notes,
        # ★ 骰点随 "done" 一起返回：前端不必等刷新就把骰子气泡显示出来
        #   （`<roll>` 已经被替换成明文点数，界面上再给一颗可读的骰子）
        "rolls": dice_mod.loads(getattr(message, "rolls_json", None)),
        # ★ 翻译中间件：译好了就随 "done" 一起回，前端立刻切成"给人看的那一份"
        #   （否则用户要先看到外语原文，等下一次刷新才变中文）
        "translation": translate_mod.loads(getattr(message, "translation_json", None)),
        # ★ 生图结果也随 done 带一份：即使前端错过了 image 事件，
        #   收尾时仍能按这一份把图片画出来。
        "images": imagegen_service.load_images(message),
        "session": {
            "message_count": session.message_count,
            "total_tokens": session.total_tokens,
            "reported_tokens": session.reported_tokens,
            "rolling_summary_updated": turn.summary_updated,
        },
    }


def should_store_reasoning(db: Session, session: NarrativeSession) -> bool:
    """这条会话的模型配置**是否要把思考过程落库**（用户 2026-10-13 加的开关，默认开）。

    ★ 判据放在"唯一的落库点"里自动生效，而不是让四个调用方各传一次：
      漏传一个就会出现"这个入口存了、那个入口没存"的不一致 ——
      而那正是这个项目最反对的"同一份数据两个口径"。
    ★ 取不到配置时**默认开**：这是用户要的默认行为，而且思考丢了比多存一点更难补救。
    """
    provider_id = getattr(session, "llm_provider_id", None)
    if provider_id is None:
        return True
    stored = db.scalar(select(LLMProvider.store_reasoning).where(
        LLMProvider.user_id == session.user_id, LLMProvider.id == provider_id
    ))
    return True if stored is None else bool(stored)


def _interrupted_reasoning(reasoning_text: str) -> str | None:
    """被中断的那一轮，思考过程也要如实标注"到这里就断了"。

    ★ 用户 2026-10-13 问的正是这件事："思考模式要不要一起像正文输出一样加一个回复中断呢？"
      答案是**要**，而且不能偷懒套用正文那句「（回复中断）」：
      正文被截断与思考被截断是两件事 —— 模型完全可能**思考已经结束**、正文才被打断
      （`finish_reason=length` 就是典型的这种）。套同一句话会让人误以为思考也没想完。
      所以这里的措辞只说**事实**：本轮中断了、以下是我们收到的全部思考。
      思考一个字都没有（普通模型 / 还没开始想就断了）⇒ 返回 None，不硬造空串。
    """
    text = (reasoning_text or "").strip()
    if not text:
        return None
    return text + "\n\n……（本轮被中断：以上是中断前收到的全部思考）"


#: 正文一个字都还没写出来、但思考已经有一堆时，用来当正文的那句占位。
#  ★ 为什么需要占位，而不是"正文为空就整条不存"：
#    推理模型**经常先想很久**（实测思考能占输出的 80% 以上），此时用户切走/中断，
#    如果按"没正文就不存"，他回来看到的还是**自己那句话孤零零摆着** ——
#    思考过程（他明确要看的东西）也跟着一起没了。
#    用户 2026-10-13 报的正是这个："思考过程被中断没有提示你说的标注，
#    又变成了孤零零的用户的最后一句话"。
_ONLY_THINKING_PLACEHOLDER = "（这一轮只来得及思考，正文还没写出来）"


def _interrupted_content(body: str, reasoning_text: str) -> str | None:
    """中断时该往 `content` 里存什么：有正文存正文、只有思考就存占位、都没有就 None。

    ★ 为什么"都没有"要返回 None：一个字都没产生时**不硬造空回复**，
      界面会给「让 AI 写这条走向」的重试入口 —— 那才是那种情况下的"告诉用户"。
    """
    text = (body or "").strip()
    if text:
        return text + "\n\n……（回复中断）"
    if (reasoning_text or "").strip():
        return _ONLY_THINKING_PLACEHOLDER + "\n\n……（回复中断）"
    return None


def keep_interrupted_reply(
    db: Session,
    session_id: int,
    *,
    text: str,
    reasoning_text: str = "",
    model_name: str | None = None,
    notes: list[str] | None = None,
) -> Message | None:
    """把"**已经发给用户、但这一轮没写完**"的那段字落库（标注「（回复中断）」）。

    ==================== ★ 为什么由接口层来存 ====================
    用户 2026-10-13 反馈："在 AI 输出的过程中切换到其他角色卡或者世界线会直接打断
    ai 的生成，再回来就会发现用户输入孤零零的摆在那里。"

    原本指望生成器自己的收尾（`_keep_partial`）把已经写出来的部分存下来。
    但真实断线复现里连撞两次：先是 `generator already executing`，再是
    `ObjectDereferencedError: ... has been garbage collected` ——
    因为那条路要跨「请求任务 / 线程池 / GC」碰**同一个** SQLAlchemy Session，
    时序根本管不住，结果就是"已经写出来的字照样丢"。

    而接口层手里本来就有**已经推送给用户的那段字**（它是一段段发出去的）。
    用它、配一个**自己的新 session** 直接落库，是这条路上唯一没有竞态的写法。

    ★ 幂等：同一句用户消息后面已经有回复了就不再写第二条 ——
      生成器那边的 `_keep_partial` 也可能跑到，两条路只允许一条留下内容。
    """
    session = db.get(NarrativeSession, session_id)
    if session is None:
        return None
    last_role = db.scalar(
        select(Message.role)
        .where(Message.session_id == session_id)
        .order_by(Message.id.desc())
        .limit(1)
    )
    if str(last_role or "") == "assistant":
        return None  # 已经有回复落库了（生成器那边先存了），不能变成同一句话两条回复
    body = text.rstrip()
    content = _interrupted_content(body, reasoning_text)
    if content is None:
        return None  # 正文和思考都一个字没有：不硬造空回复，界面会给重试入口
    return save_assistant_reply(
        db,
        session,
        content=content,
        model_name=model_name,
        token_count=estimate_tokens(content),
        latency_ms=None,
        notes=notes,
        reasoning=_interrupted_reasoning(reasoning_text),
    )


def _keep_partial(
    db: Session,
    session: NarrativeSession,
    turn: PreparedTurn,
    content: str,
    reasoning: list[str],
    usage: TokenUsage | None,
    started: float,
) -> None:
    """中途失败时，把已经生成的部分内容存下来并标记为不完整。

    ★ 为什么不留着不存？
      用户已经看到那半段文字了。如果不落库，刷新页面它就消失了，
      用户会以为"我刚才看到的内容是幻觉"。
      存下来并加上"（回复中断）"的标注，用户能接着往下说。

    ★ 幂等：接口层可能已经用"已经推送给用户的那段字"存过一条了
      （见 `keep_interrupted_reply`）。这里再存一条就会变成同一句话两条回复 ——
      所以先看一眼：这条会话最后一条已经是角色回复，就直接放弃。
    """
    last_role = db.scalar(
        select(Message.role)
        .where(Message.session_id == session.id)
        .order_by(Message.id.desc())
        .limit(1)
    )
    if str(last_role or "") == "assistant":
        return
    content = _interrupted_content(content, "".join(reasoning))
    if content is None:
        return  # 正文与思考都空：交给上层（界面会给重试入口）
    text = content
    try:
        save_assistant_reply(
            db,
            session,
            content=text,
            model_name=turn.provider_row.model_name,
            token_count=(usage.completion_tokens if usage else 0) or estimate_tokens(text),
            latency_ms=int((time.perf_counter() - started) * 1000),
            usage=usage,
            estimated_input_tokens=turn.context.estimated_tokens,
            # 思考过程同样保留（并如实标注中断），措辞见 _interrupted_reasoning
            reasoning=_interrupted_reasoning("".join(reasoning)),
        )
    except BaseException:  # noqa: BLE001 - 落库失败不能盖住原始错误
        logger.exception("保存中断的部分回复失败 | session_id={}", session.id)
        db.rollback()
