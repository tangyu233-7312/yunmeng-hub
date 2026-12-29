"""跨页查找。只读取当前账号的目录信息，关键字和固定项目放在请求体中。"""

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, literal, or_, select, union_all

from app.api.deps import CurrentUser, DbSession
from app.db.models import (
    CharacterCard,
    LLMProvider,
    NarrativeSession,
    Plugin,
    PromptPreset,
    WorldBook,
)
from app.schemas.common import ApiResponse
from app.services import prompt_preset_service, world_book_service

router = APIRouter()
Area = Literal["chat", "cards", "books", "presets", "providers", "plugins"]
# 只投影可显示的列。模型的鉴权信息、插件配置、正文、预设块和世界书条目均不参与查询。
_catalog = {
    "chat": (NarrativeSession, NarrativeSession.title, NarrativeSession.branch_label),
    "cards": (CharacterCard, CharacterCard.name, None),
    "books": (WorldBook, WorldBook.name, None),
    "presets": (PromptPreset, PromptPreset.name, None),
    "providers": (LLMProvider, LLMProvider.name, LLMProvider.model_name),
    "plugins": (Plugin, Plugin.name, None),
}


class Reference(BaseModel):
    area: Area
    id: int = Field(gt=0, le=2**53 - 1)


class Lookup(BaseModel):
    q: str = Field(default="", max_length=100)
    area: Area | None = None
    pins: list[Reference] = Field(default_factory=list, max_length=12)


class Match(Reference):
    title: str
    subtitle: str = ""
    archived: bool = False


class Option(BaseModel):
    id: int
    name: str


class ProviderOption(Option):
    model_name: str
    provider_type: str
    is_default: bool


class PresetOption(Option):
    is_active: bool


class CardOption(Option):
    is_owner: bool
    has_greeting: bool


@router.get("/options/providers", summary="模型下拉选项")
def providers(
    db: DbSession, current_user: CurrentUser
) -> ApiResponse[list[ProviderOption]]:
    p = LLMProvider
    stmt = (
        select(p.id, p.name, p.model_name, p.provider_type, p.is_default)
        .where(p.user_id == current_user.id)
        .order_by(p.is_default.desc(), p.id)
    )
    return ApiResponse.ok(
        [ProviderOption(**row) for row in db.execute(stmt).mappings()]
    )


@router.get("/options/presets", summary="预设下拉选项")
def presets(
    db: DbSession, current_user: CurrentUser
) -> ApiResponse[list[PresetOption]]:
    p = PromptPreset
    prompt_preset_service.ensure_builtin(db, current_user.id, brief=True)
    stmt = (
        select(p.id, p.name, p.is_active)
        .where(p.user_id == current_user.id)
        .order_by(p.is_builtin, p.is_active.desc(), p.updated_at.desc(), p.id.desc())
    )
    return ApiResponse.ok([PresetOption(**row) for row in db.execute(stmt).mappings()])


def _recent(table, selected: int | None):
    order = [table.updated_at.desc(), table.id.desc()]
    if selected:
        order.insert(0, (table.id == selected).desc())
    return order


@router.get("/options/cards", summary="会话中可选的角色与已绑定项")
def cards(
    db: DbSession,
    current_user: CurrentUser,
    selected: int | None = Query(None, gt=0, le=2**53 - 1),
    q: str = Query("", max_length=100),
) -> ApiResponse[list[CardOption]]:
    c = CharacterCard
    owned = c.user_id == current_user.id
    ids = select(c.id).where(or_(owned, c.is_public.is_(True)))
    if q.strip():
        ids = ids.where(c.name.contains(q.strip(), autoescape=True))
    order = _recent(c, selected)
    page = ids.order_by(*order).limit(100).subquery()
    stmt = (
        select(
            c.id,
            c.name,
            owned.label("is_owner"),
            (func.length(func.coalesce(c.greeting, "")) > 0).label("has_greeting"),
        )
        .join(page, page.c.id == c.id)
        .order_by(*order)
    )
    return ApiResponse.ok([CardOption(**row) for row in db.execute(stmt).mappings()])


@router.get("/options/books", summary="世界书引用选项")
def books(
    db: DbSession,
    current_user: CurrentUser,
    selected: int | None = Query(None, gt=0, le=2**53 - 1),
    q: str = Query("", max_length=100),
) -> ApiResponse[list[Option]]:
    b = WorldBook
    ids = select(b.id).where(b.user_id == current_user.id)
    if q.strip():
        ids = ids.where(b.name.contains(q.strip(), autoescape=True))
    order = _recent(b, selected)
    page = ids.order_by(*order).limit(100).subquery()
    length = (
        func.json_array_length
        if db.get_bind().dialect.name == "sqlite"
        else func.json_length
    )
    stmt = (
        select(b.id, b.name, length(b.entries))
        .join(page, page.c.id == b.id)
        .order_by(*order)
    )
    return ApiResponse.ok(
        [
            Option(
                id=row_id,
                name=f"{name}（{count} 条）"
                if name
                else world_book_service.display_name_for(name, count),
            )
            for row_id, name, count in db.execute(stmt)
        ]
    )


@router.post("/find", summary="查找自己的会话、创作资源与配置")
def find(
    payload: Lookup, db: DbSession, current_user: CurrentUser
) -> ApiResponse[list[Match]]:
    term = payload.q.strip().lower()
    pins = {(p.area, p.id): i for i, p in enumerate(payload.pins)}
    queries = []
    # 每类独立限量，避免大量会话挤掉其它类型。空词且未指定范围时只解析常用项。
    resolve = not term and not payload.area
    for area, (table, name, extra) in _catalog.items():
        if payload.area and payload.area != area:
            continue
        ids = [item_id for kind, item_id in pins if kind == area]
        if resolve and not ids:
            continue
        conditions = [table.user_id == current_user.id]
        order = [table.updated_at.desc(), table.id.desc()]
        if resolve:
            conditions.append(table.id.in_(ids))
        elif term:
            label = func.lower(name)
            fields = [label] if extra is None else [label, func.lower(extra)]
            conditions.append(or_(*(f.contains(term, autoescape=True) for f in fields)))
            order.insert(
                0,
                case(
                    (label == term, 0),
                    (label.startswith(term, autoescape=True), 1),
                    else_=2,
                ),
            )
        archived = table.status == "archived" if area == "chat" else literal(False)
        stmt = select(
            literal(area).label("area"),
            table.id,
            name.label("title"),
            (extra if extra is not None else literal("")).label("subtitle"),
            archived.label("archived"),
            table.updated_at.label("changed"),
        ).where(*conditions)
        if not resolve:
            stmt = stmt.order_by(*order).limit(24 if payload.area else 4)
        # 独立派生表使 LIMIT 在 SQLite 与 MySQL 下均只作用于当前类别。
        queries.append(select(stmt.subquery()))

    if not queries:
        return ApiResponse.ok([])
    rows = list(db.execute(union_all(*queries)).mappings())
    if resolve:
        rows.sort(key=lambda r: pins[(r.area, r.id)])
    else:

        def score(r):
            title = (r.title or "").lower()
            return 0 if title == term else 1 if title.startswith(term) else 2

        rows.sort(key=lambda r: (r.changed, r.id), reverse=True)
        rows.sort(key=score)
    return ApiResponse.ok(
        [
            Match(
                area=r.area,
                id=r.id,
                title=r.title or f"未命名世界书 #{r.id}",
                subtitle=r.subtitle or "",
                archived=bool(r.archived),
            )
            for r in rows
        ]
    )
