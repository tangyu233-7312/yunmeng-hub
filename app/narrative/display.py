"""会话的显示层正则。每次请求共用一套规则，保持数据库中的模型原文不变。"""

from __future__ import annotations

from functools import cached_property
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Message, NarrativeSession, PromptPreset
from app.narrative import tavern_regex as regex
from app.services import prompt_preset_service


def effective_preset(db: Session, session: NarrativeSession) -> PromptPreset | None:
    """只从会话所有者的预设选择。纯聊天不套用全局规则。"""
    if session.kind == "chat":
        return None
    return prompt_preset_service.resolve_for_session(db, session)


class DisplayRules:
    def __init__(self, preset: PromptPreset | None):
        self.preset_id = preset.id if preset else None
        # 显示只用原始扩展。长预设中大量的提示词块和采样参数不参与美化。
        config = preset.config if preset else None
        self.scripts = regex.load_scripts(
            config.get("raw_extensions") if isinstance(config, dict) else None
        )

    @cached_property
    def compiled(self):
        return regex.compile_scripts([s for s in self.scripts if s.markdown_only])

    def state(self) -> dict | None:
        if not self.scripts:
            return None
        enabled = [s for s in self.scripts if not s.disabled]
        targets = {regex.PLACEMENT_AI_OUTPUT, regex.PLACEMENT_REASONING}
        return {
            "preset_id": self.preset_id,
            "total": len(self.scripts),
            "enabled": len(enabled),
            "display_count": sum(
                s.markdown_only and not targets.isdisjoint(s.placement) for s in enabled
            ),
            "prompt_count": sum(s.prompt_only and not s.markdown_only for s in enabled),
            "unwired": regex.describe_unwired_placements(self.scripts),
            "unsupported": regex.describe_unsupported(self.scripts),
            "has_timeout_engine": regex.HAS_TIMEOUT_ENGINE,
        }

    def render(self, message: Any, depth: int) -> tuple[str, str, str]:
        if self.preset_id is None:
            return "", "", "这条会话没有生效的提示词预设，没有可用的显示层正则。"
        if not self.scripts:
            return "", "", "这份预设里没有正则脚本，界面保持原样。"
        body = message.content or ""
        if not body.strip():
            return "", "", "这条消息是空的，没什么可渲染的。"
        placement = (
            regex.PLACEMENT_USER_INPUT
            if message.role == "user"
            else regex.PLACEMENT_AI_OUTPUT
        )
        html, stats = regex.apply_scripts(
            body, self.compiled, placement=placement, is_markdown=True, depth=depth
        )
        reasoning_html = ""
        if message.reasoning:
            reasoning_html, _ = regex.apply_scripts(
                message.reasoning,
                self.compiled,
                placement=regex.PLACEMENT_REASONING,
                is_markdown=True,
                depth=depth,
            )
        note = (
            f"跑了 {stats.scripts_run} 条显示层正则，替换 {stats.replacements} 处"
            if stats.replacements
            else "这份预设的显示层正则没有匹配到这条消息（看起来就是原样）"
        )
        if stats.errors:
            note += "；部分正则没能执行：" + "；".join(stats.errors[:3])
        return html, reasoning_html, note


def depth_after(db: Session, session_id: int, message_id: int) -> int:
    """不含 system 的后续消息数。只用于单条或翻至历史页时定位起点。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.session_id == session_id,
                Message.id > message_id,
                Message.role != "system",
            )
        )
        or 0
    )


def page(
    db: Session, session: NarrativeSession, *, limit: int, before_id: int | None
) -> dict:
    rules = DisplayRules(effective_preset(db, session))
    state = rules.state()
    scope = Message.session_id == session.id
    total = db.scalar(select(func.count()).select_from(Message).where(scope)) or 0
    # 空规则不返回正文；只数当前页有多少行。
    if not state or not state["display_count"]:
        available = total
        if before_id is not None:
            available = (
                db.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(scope, Message.id < before_id)
                )
                or 0
            )
        scanned = min(available, limit)
        return dict(
            items=[],
            changed=0,
            scanned=scanned,
            total=total,
            truncated=scanned < total,
            state=state,
        )

    stmt = select(Message.id, Message.role, Message.content, Message.reasoning).where(
        scope
    )
    if before_id is not None:
        stmt = stmt.where(Message.id < before_id)
    rows = db.execute(stmt.order_by(Message.id.desc()).limit(limit)).all()
    # 降序只扫一遍。起始深度按整条世界线计算，不能把旧页末尾当作最新回复。
    depth = (
        depth_after(db, session.id, rows[0].id) if rows and before_id is not None else 0
    )
    items = []
    for row in rows:
        if row.role == "system":
            continue
        if row.role == "assistant":
            html, reasoning_html, note = rules.render(row, depth)
            if html and html != row.content:
                items.append(
                    dict(
                        message_id=row.id,
                        html=html,
                        raw=row.content,
                        reasoning_html=reasoning_html,
                        raw_reasoning=row.reasoning or "",
                        note=note,
                    )
                )
        depth += 1
    items.reverse()
    return dict(
        items=items,
        changed=len(items),
        scanned=len(rows),
        total=total,
        truncated=len(rows) < total,
        state=state,
    )
