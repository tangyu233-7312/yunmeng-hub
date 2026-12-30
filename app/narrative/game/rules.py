"""角色卡游戏协议 v1。卡片、编辑器和运行时共用此校验边界。"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    PrivateAttr,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
    field_validator,
)

from app.core.exceptions import BadRequestError

Key = Annotated[str, StringConstraints(pattern=r"^[\p{L}\p{N}_-]{1,48}$")]
Path = Annotated[str, StringConstraints(pattern=r"^[\p{L}\p{N}_.-]{1,96}$")]
Number = Annotated[int, Field(ge=-100000000, le=100000000)]
Amount = Annotated[int, Field(ge=1, le=1000000)]
Price = Annotated[int, Field(ge=0, le=1000000)]
Value = Number | bool | Annotated[str, StringConstraints(max_length=240)]
Text = Annotated[str, StringConstraints(max_length=800)]
Color = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Condition = dict[Path, Value | dict[Literal["gte", "lte", "ne", "gt", "lt"], Value]]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    @field_validator("variables", "set", "increment", mode="before", check_fields=False)
    @classmethod
    def flatten(cls, value):
        """既可写嵌套对象，也可直接写点分路径。拒绝同名字段静默覆盖。"""
        if not isinstance(value, dict):
            return value
        flat = {}

        def visit(data, prefix):
            if len(prefix) > 8:
                raise ValueError("游戏变量最多嵌套八层")
            for key, item in data.items():
                path = (*prefix, key)
                if isinstance(item, dict):
                    visit(item, path)
                else:
                    name = ".".join(path)
                    if name in flat:
                        raise ValueError("重复的变量路径 " + name)
                    flat[name] = item

        visit(value, ())
        return flat


class Style(Rule):
    accent: Color = "#e7b984"
    surface: Color = "#181924"
    ink: Color = "#f3ecdf"
    font: Literal["serif", "sans"] = "serif"


class Meter(Rule):
    label: Annotated[str, StringConstraints(min_length=1, max_length=48)]
    max: Amount | None = None
    min: Number = 0
    start: Number = 0

    @model_validator(mode="after")
    def valid_range(self):
        if self.start < self.min or (self.max is not None and self.start > self.max):
            raise ValueError("初值超出范围")
        return self


LandmarkStatus = Literal["完好", "损毁", "在建", "拆除", "开放", "封闭", "营业", "停业", "有水", "干涸", "点亮", "熄灭"]


class Landmark(Rule):
    place: Key
    name: Key
    initial: LandmarkStatus


class Effect(Rule):
    landmarks: dict[Key, LandmarkStatus] = {}
    text: Text = ""
    add: dict[Key, Number] = {}
    set: dict[Path, Value] = {}
    increment: dict[Path, Number] = {}
    stock: dict[Key, dict[Key, Number]] = {}
    sound: Key | None = None
    illustration: Key | None = None
    give: dict[Key, Amount] = {}
    travel: Key | None = None
    discover: list[Key] = []
    encounter: Key | None = None
    bond: dict[Key, Number] = {}
    quests: dict[Key, Literal["active", "done", "failed"]] = {}
    unlock: list[Key] = []


class Check(Rule):
    stat: Key
    dc: Annotated[int, Field(ge=-999, le=999)]
    bonus: Number = 0
    critical: Effect | None = None
    fumble: Effect | None = None


class Action(Rule):
    label: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    description: Text = ""
    when: Condition = {}
    cost: dict[Key, Amount] = {}
    consume: dict[Key, Amount] = {}
    combat: bool = False
    damage: Price = 0
    guard: Price = 0
    minutes: Annotated[int, Field(ge=0, le=1440)] = 0
    check: Check | None = None
    success: Effect = Field(default_factory=Effect)
    failure: Effect = Field(default_factory=Effect)
    once: bool = False
    cooldown: Price = 0
    aliases: list[Key] = []
    hidden: bool = False


class Scene(Rule):
    landscape: Literal["valley", "harbor", "ridge", "none"] = "valley"
    name: Text = ""
    text: Text = ""
    background: Key | None = None
    night: Key | None = None
    cast: Annotated[list[Key], Field(max_length=5)] = []
    music: Key | None = None
    ambient: Key | None = None
    html: Annotated[str, StringConstraints(max_length=16000)] = ""
    people: Annotated[list[Key], Field(max_length=5)] = []


class Route(Rule):
    minutes: Amount = 30
    via: Annotated[str, StringConstraints(max_length=80)] = "步行"
    cost: dict[Key, Amount] = {}
    when: Condition = {}
    consume: dict[Key, Amount] = {}


class Place(Rule):
    name: Text
    x: Annotated[int, Field(ge=0, le=100)] = 50
    y: Annotated[int, Field(ge=0, le=100)] = 50
    hidden: bool = False
    routes: dict[Key, Route] = {}
    shop: dict[Key, Price] = {}
    factor: Amount = 100
    terrain: Text = ""
    defense: Number = 0


class Item(Rule):
    name: Text
    description: Text = ""
    quality: Text = "普通"
    weight: Price = 0
    price: Price = 0
    slot: Key | None = None
    durability: Price = 0
    bonus: dict[Key, Number] = {}
    use: Effect | None = None


class Recipe(Rule):
    name: Text
    ingredients: dict[Key, Amount]
    output: Annotated[dict[Key, Amount], Field(max_length=10)]
    minutes: Price = 20
    when: Condition = {}
    salvage: bool = False


class Quest(Rule):
    name: Text
    description: Text = ""
    kind: Text = "支线"
    when: Condition = {}
    complete: Condition
    fail: Condition = {}
    reward: Effect = Field(default_factory=Effect)
    penalty: Effect = Field(default_factory=Effect)
    hidden: bool = False


class Person(Rule):
    name: Text
    role: Text = ""
    personality: Text = ""
    interests: Text = ""
    home: Key | None = None
    schedule: dict[
        Annotated[str, StringConstraints(pattern=r"^([0-9]|1[0-9]|2[0-3])$")], Key
    ] = {}
    goal: Text = ""
    dialogue: Text = ""
    ties: dict[Key, Text] = {}
    portrait: Key | None = None
    expressions: dict[Key, Key] = {}
    hire: Price | None = None
    wage: Price = 0
    bonus: dict[Key, Number] = {}
    bond: Number = 0


class Property(Rule):
    name: Text
    place: Key
    price: Price
    income: Price = 0
    staff: Price = 0
    when: Condition = {}


class Enemy(Rule):
    name: Text
    hp: Amount
    intents: Annotated[dict[Key, Price], Field(min_length=1)]
    reward: Effect = Field(default_factory=Effect)
    loss: Effect = Field(default_factory=Effect)
    escape: Effect = Field(default_factory=Effect)


class Entry(Rule):
    name: Text
    category: Text = "图鉴"
    description: Text = ""
    when: Condition = {}


class Event(Rule):
    title: Text
    when: Condition = {}
    delay: Price = 0
    duration: Price = 0
    cooldown: Price = 0
    effect: Effect
    expire: Effect = Field(default_factory=Effect)


class Venture(Rule):
    name: Key
    aliases: list[Key] = []
    when: Condition = {}
    price: Price
    minutes: Annotated[int, Field(ge=1, le=1440)] = 60
    staff: Price = 0
    income: Price = 0
    upgrade: Price = 0
    upkeep: Price = 0
    produce: dict[Key, Amount] = {}


class Rules(Rule):
    landmarks: dict[Key, Landmark] = Field(default_factory=dict, max_length=64)
    _site_values: dict = PrivateAttr(default_factory=dict)
    _social_values: dict[str, int] = PrivateAttr(default_factory=dict)
    version: Literal[1] = 1
    title: Text = ""
    # 按卡启用。发现记录跟随本局存档，作者的初始规则保持冻结。
    open_world: bool = False
    dialogue_entry: Annotated[str, StringConstraints(max_length=24)] = ""
    opening: Text = ""
    theme: Style = Style()
    assets: dict[Key, str] = {}
    stats: dict[Key, Meter] = {}
    variables: dict[Path, Value] = {}
    actions: dict[Key, Action] = {}
    start: Key | None = None
    scenes: dict[Key, Scene] = {}
    minute: Price = 480
    hud: Annotated[list[Key], Field(max_length=8)] = []
    places: dict[Key, Place] = {}
    items: dict[Key, Item] = {}
    inventory: dict[Key, Amount] = {}
    capacity: Amount | None = None
    recipes: dict[Key, Recipe] = {}
    people: dict[Key, Person] = {}
    properties: dict[Key, Property] = {}
    quests: dict[Key, Quest] = {}
    enemies: dict[Key, Enemy] = {}
    codex: dict[Key, Entry] = {}
    currency: Key | None = None
    health: Key | None = None
    attack: Key | None = None
    weather: Annotated[list[Key], Field(max_length=60)] = []
    seasons: Annotated[list[Key], Field(max_length=24)] = []
    season_days: Amount = 30
    events: dict[Key, Event] = {}
    ventures: dict[Key, Venture] = {}
    narration: Text = ""
    improvise: Key | None = None

    @model_validator(mode="before")
    @classmethod
    def open_world_defaults(cls, raw):
        """普通角色卡也能从一个地点开始。已有规则优先，缺少的基础能力按需补齐。"""
        if not isinstance(raw, dict) or raw.get("open_world") is not True:
            return raw
        data = dict(raw)
        data["dialogue_entry"] = data.get("dialogue_entry") or "进入世界"
        if not isinstance(data.get("stats", {}), dict) or not isinstance(data.get("scenes", {}), dict) or not isinstance(data.get("places", {}), dict):
            raise ValueError("属性、场景和地点应为对象")
        if not data.get("places"):
            origin = data.get("start") or next(iter(data.get("scenes") or {}), "origin")
            if not isinstance(origin, str):
                raise ValueError("开局地点必须是名称")
            data["start"] = origin
            data["places"] = {origin: {"name": "出发地"}}
        elif not data.get("start"):
            data["start"] = next(iter(data["places"]))
        stats = dict(data.get("stats") or {})
        for key, label, value in (("health", "体魄", 20), ("currency", "钱币", 30), ("attack", "武力", 2)):
            if data.get(key):
                continue
            ref = "ow_" + key
            data[key] = ref
            stats.setdefault(ref, {"label": label, "start": value, **({"max": value} if key == "health" else {})})
        data["stats"] = stats
        return data

    @model_validator(mode="after")
    def validate_rules(self):
        from .world import validate

        validate(self)
        seen = set()
        for marker in self.landmarks.values():
            if marker.place not in self.places or (marker.place, marker.name) in seen:
                raise ValueError("地标须对应有效地点，同地点不得重名")
            seen.add((marker.place, marker.name))
        if self.ventures and not self.currency:
            raise ValueError("自建产业需要指定 currency")
        if self.improvise and self.improvise not in self.actions:
            raise ValueError("自由行动需指定已定义的行动 ID")
        for project in self.ventures.values():
            if project.produce.keys() - self.items.keys():
                raise ValueError("产业产物未定义")
        for event in self.events.values():
            self.validate_effect(event.effect)
            self.validate_effect(event.expire)
        for group in (
            self.items,
            self.people,
            self.quests,
            self.places,
            self.properties,
            self.recipes,
        ):
            if any(len(v.name) > 48 or not v.name.strip() for v in group.values()):
                raise ValueError("物品、角色、地点、资产、配方和任务名限 1 至 48 字")
        if len(self.stats) > 64 or len(self.actions) > 256 or len(self.assets) > 150:
            raise ValueError("属性、操作或资源数量超限")
        if any(
            len(collection) > 256
            for collection in (
                self.items,
                self.quests,
                self.events,
                self.people,
                self.places,
                self.ventures,
                self.recipes,
            )
        ):
            raise ValueError("物品、委托、事件、人物、地点、产业和配方各自最多 256 条")
        for name, src in self.assets.items():
            if not re.fullmatch(
                r"https://[^\s<>\"'\\]{1,2048}|data:(?:image/(?:png|jpeg|webp|gif)|audio/(?:mpeg|wav|ogg|mp4));base64,[A-Za-z0-9+/]+=*",
                src,
            ):
                raise ValueError(f"资源 {name} 仅支持 HTTPS 或内嵌位图、音频")
        for name in self.hud:
            if name not in self.stats:
                raise ValueError(f"未定义属性 {name}")
        for scene in self.scenes.values():
            if set(scene.people) - self.people.keys():
                raise ValueError("场景引用了不存在的人物")
            for ref in [
                scene.background,
                scene.night,
                scene.music,
                scene.ambient,
                *scene.cast,
            ]:
                if ref and ref not in self.assets:
                    raise ValueError(f"未定义资源 {ref}")
        for action in self.actions.values():
            effects = [action.success, action.failure]
            if action.check:
                if action.check.stat not in self.stats:
                    raise ValueError(f"检定属性不存在 {action.check.stat}")
                effects += [action.check.critical, action.check.fumble]
            if action.cost.keys() - self.stats.keys():
                raise ValueError(f"{action.label} 消耗未声明的属性")
            for effect in effects:
                if effect:
                    self.validate_effect(effect)
        return self

    def validate_effect(self, effect):
        if effect.landmarks.keys() - self.landmarks.keys():
            raise ValueError("效果引用了未定义的地标")
        for place, bundle in effect.stock.items():
            if (
                place not in self.places
                or bundle.keys() - self.places[place].shop.keys()
            ):
                raise ValueError("商队须补给已存在的商店和货品")
        if (
            effect.give.keys() - self.items.keys()
            or effect.bond.keys() - self.people.keys()
            or effect.quests.keys() - self.quests.keys()
            or set(effect.unlock) - self.codex.keys()
            or set(effect.discover) - self.places.keys()
            or (effect.travel and effect.travel not in self.places)
            or (effect.encounter and effect.encounter not in self.enemies)
        ):
            raise ValueError("效果引用了未定义的地点、物品、人物、任务、图鉴或敌人")
        if effect.add.keys() - self.stats.keys():
            raise ValueError("效果修改了未声明的属性")
        if any(v and v not in self.assets for v in [effect.illustration, effect.sound]):
            raise ValueError("效果引用了不存在的资源")


def parse(data) -> Rules:
    try:
        if len(json.dumps(data, ensure_ascii=False).encode()) > 6_000_000:
            raise ValueError("游戏配置超过 6 MB")
        result = Rules.model_validate(data)
        if (
            len(
                result.model_dump_json(
                    exclude={"assets"}, exclude_defaults=True
                ).encode()
            )
            > 300_000
        ):
            raise ValueError("游戏规则正文超过 300 KB")
        return result
    except ValidationError as exc:
        err = exc.errors(include_input=False, include_url=False)[0]
        loc = ".".join(map(str, err["loc"]))
        raise BadRequestError(f"游戏配置 {loc} 有误，{err['msg']}") from None
    except (ValueError, RecursionError) as exc:
        raise BadRequestError(f"游戏配置有误，{exc}") from None
