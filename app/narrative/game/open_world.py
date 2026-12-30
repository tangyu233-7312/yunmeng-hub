"""剧情发现的定义随存档走。卡片初始规则只读，模型仅提交白名单内的描述数据。"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter, ValidationError

from app.core.exceptions import BadRequestError, LLMProviderError
from app.llm.schema import ChatMessage, ChatRequest
from . import core
from .rules import (
    Action,
    Effect,
    Enemy,
    Entry,
    Item,
    Person,
    Place,
    Quest,
    Route,
    Rule,
    Scene,
)

Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=36,
        pattern=r"^[\p{L}\p{N}· _-]+$",
    ),
]
Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=140, pattern=r"^[^<>\p{Cc}]*$"),
]
LABELS = {
    "place": "地点",
    "npc": "人物",
    "item": "物品",
    "quest": "委托",
    "enemy": "敌人",
    "lore": "见闻",
}
TABLE = {
    "place": "places",
    "npc": "people",
    "item": "items",
    "quest": "quests",
    "enemy": "enemies",
    "lore": "codex",
}


class Discovery(Rule):
    kind: Literal["place", "npc", "item", "quest", "enemy", "lore"]
    name: Name
    description: Text = ""
    at: Text = ""
    target: Text = ""
    minutes: int = Field(30, ge=1, le=360)
    landscape: Literal["valley", "ridge", "harbor"] = "valley"
    price: int = Field(5, ge=1, le=1000)
    stock: int = Field(3, ge=1, le=20)
    source: Literal["shop", "find"] = "shop"
    heal: int = Field(0, ge=0, le=20)
    role: Text = ""
    personality:Text=""
    interests:Text=""
    hire: int | None = Field(None, ge=0, le=200)
    reward: int = Field(5, ge=0, le=50)
    hp: int = Field(12, ge=1, le=200)
    damage: int = Field(3, ge=1, le=20)


_BATCH = TypeAdapter(Annotated[list[Discovery], Field(max_length=8)])
_SAVED = TypeAdapter(list[Discovery])


def extend_schema(schema, r):
    """补齐互动所需的字段，保留卡片自己定义的类型和顺序。"""
    from app.narrative.state_schema import MAX_FIELDS

    schema["open_world"] = True
    fields = schema.setdefault("fields", [])
    names = {f["name"] for f in fields}
    default = [
        ("行动建议", "list"),
        ("地点", "text"),
        ("时刻", "text"),
        ("天色", "text"),
        (r.stats[r.health].label, "number"),
        (r.stats[r.currency].label, "number"),
        ("行囊", "list"),
        ("同行", "list"),
        ("新路", "list"),
        ("线索", "list"),
    ]
    for key, kind in default:
        if key not in names and len(fields) < MAX_FIELDS:
            fields.append({"name": key, "label": key, "type": kind})
            names.add(key)


def canonical(name):
    return re.sub(r"[\s·]", "", unicodedata.normalize("NFKC", name)).casefold()


def _index(r):
    return {
        (kind, canonical(obj.name)): key
        for kind, group in TABLE.items()
        for key, obj in getattr(r, group).items()
    }


@lru_cache(maxsize=256)
def _point(others):
    """从空旷位置选点，固定遍历顺序，读档和重放不会打乱地图。"""
    return max(
        ((x, y) for y in range(2, 100, 6) for x in range(2, 100, 6)),
        key=lambda pt: min((pt[0] - x) ** 2 + (pt[1] - y) ** 2 for x, y in others),
    )


def allocate(base, start, count):
    reserved = {
        k
        for name in (*TABLE.values(), "scenes", "actions", "variables")
        for k in getattr(base, name)
    }
    i = start
    for _ in range(count):
        while f"ow{i}" in reserved or f"won_ow{i}" in reserved:
            i += 1
        yield f"ow{i}"
        i += 1


def pairs(base, s):
    """数据库窗口内的记录可能不连续，旧档按原始顺序分配同样的键。"""
    raw = s.get("discoveries", [])
    ids = s.get("_ids")
    if ids is None:
        ids = list(allocate(base, 0, len(raw)))
    return list(zip(ids, raw, strict=True))


def _reward(r, n):
    return {r.currency: n} if n else {}


def _objective(r, ids, entry, target_kind=None):
    candidates = [
        (kind, ids[kind, canonical(entry.target)])
        for kind in ("place", "item", "npc", "enemy")
        if (not target_kind or target_kind == kind)
        and (kind, canonical(entry.target)) in ids
    ]
    if len(candidates) != 1:
        raise ValueError("任务目标不存在或重名")
    kind, key = candidates[0]
    if kind == "place":
        return {"location": key}
    if kind == "item":
        return {"items." + key: {"gte": 1}}
    if kind == "npc":
        return {"talked." + key: True}
    if key not in r.enemies or "won_" + key not in r.enemies[key].reward.set:
        raise ValueError("讨伐目标必须是新发现的敌人")
    return {"vars.won_" + key: True}


def materialize(base, s):
    """用稀疏记录派生本局规则。只复制表和改动的地点，绝不改共享缓存或重复存储美术。"""
    raw = s.get("discoveries")
    if not base.open_world or not raw:
        return base
    keys = [k for k, _ in pairs(base, s)]
    rows = list(zip(keys, _SAVED.validate_python(raw, strict=True), strict=True))
    ids = _index(base)
    r = base.model_copy(
        update={
            name: dict(getattr(base, name))
            for name in (*TABLE.values(), "actions", "scenes")
        }
    )
    for key, entry in rows:
        ids[entry.kind, canonical(entry.name)] = key
    for key, entry in rows:
        if entry.kind != "place":
            continue
        origin = ids.get(("place", canonical(entry.at)))
        road = Route(minutes=entry.minutes)
        x, y = _point(tuple((p.x, p.y) for p in r.places.values()))
        if origin in r.places:
            parent = r.places[origin]
            r.places[origin] = parent.model_copy(
                update={"routes": {**parent.routes, key: road}}
            )
        r.places[key] = Place(
            name=entry.name,
            x=x,
            y=y,
            terrain=entry.description,
            hidden=True,
            routes={origin: road} if origin in r.places else {},
        )
        r.scenes[key] = Scene(
            name=entry.name, landscape=entry.landscape, text=entry.description
        )
    for key, entry in rows:
        loc = ids.get(("place", canonical(entry.at)))
        desc = entry.description
        here = {"location": loc}
        if entry.kind == "item":
            use = (
                Effect(add={r.health: entry.heal}, text="使用了" + entry.name)
                if entry.heal
                else None
            )
            r.items[key] = Item(
                name=entry.name, description=desc, price=entry.price, weight=1, use=use
            )
            if entry.source == "shop":
                p = r.places[loc]
                r.places[loc] = p.model_copy(
                    update={"shop": {**p.shop, key: entry.stock}}
                )
            else:
                r.actions[key] = Action(
                    label="拾取" + entry.name,
                    when=here,
                    once=True,
                    minutes=1,
                    description=desc,
                    success=Effect(give={key: 1}, text="收好" + entry.name),
                )
        elif entry.kind == "npc":
            r.people[key] = Person(
                name=entry.name,
                home=loc,
                role=entry.role or "旅人",
                personality=entry.personality,
                interests=entry.interests,
                goal=desc,
                dialogue=desc,
                hire=entry.hire or None,
            )
        elif entry.kind == "enemy":
            won = "won_" + key
            r.enemies[key] = Enemy(
                name=entry.name,
                hp=entry.hp,
                intents={"反击": entry.damage},
                reward=Effect(set={won: True}, text="威胁已解除。"),
            )
            r.actions[key] = Action(
                label="挑战" + entry.name,
                description=desc,
                when={**here, "vars." + won: False},
                success=Effect(encounter=key, text=entry.name + "迎战。"),
            )
        r.codex[key] = Entry(
            name=entry.name, category=LABELS[entry.kind], description=desc or entry.at
        )
    for key, entry in rows:
        if entry.kind == "quest":
            loc = ids["place", canonical(entry.at)]
            r.quests[key] = Quest(
                name=entry.name,
                description=entry.description,
                when={"location": loc},
                complete=_objective(r, ids, entry, s.get("_targets", {}).get(key)),
                reward=Effect(add=_reward(r, entry.reward), text="委托已经兑现。"),
            )
    return r


def add(base, s, proposals, *, archive=None):
    """整批验证成功后再换入新进度。同名条目只取第一次，不改价、不刷新掉落或库存。"""
    try:
        batch = _BATCH.validate_python(proposals, strict=True)
        if archive is not None:
            archive.include(s, batch)
        saved = s.get("discoveries", [])
        old = materialize(base, s)
        ids = _index(old)
        locations = {
            canonical(old.places[k].name): old.places[k].name for k in s["known"]
        }
        origin = old.places[s["location"]].name
        fresh = []
        for entry in sorted(batch, key=lambda e: e.kind != "place"):
            name = canonical(entry.name)
            if (
                not name
                or len(name) > 192
                or name in {"__proto__", "constructor", "prototype"}
            ):
                raise ValueError("无效名称")
            if (entry.kind, name) in ids:
                continue
            at = (
                origin
                if entry.at
                in ("", "当前", "当前地点", "这里", "此地", "当前位置", "current")
                else entry.at
            )
            if canonical(at) not in locations:
                raise ValueError("关联地点尚不可用")
            entry.at = locations[canonical(at)]
            if entry.kind == "place":
                locations[name] = entry.name
            ids[entry.kind, name] = None
            fresh.append(entry.model_dump(exclude_defaults=True))
        if not fresh:
            return old, []
        for record in fresh:
            if record["kind"] == "quest":
                target = canonical(record.get("target", ""))
                if ("place", target) in ids and target not in locations:
                    raise ValueError("委托目标尚不可用")
        data = saved + fresh
        current_ids = [key for key, _ in pairs(base, s)]
        start = max(
            s.get("world_ref", {}).get("next", 0),
            int(current_ids[-1][2:]) + 1 if current_ids else 0,
        )
        new_ids = list(allocate(base, start, len(fresh)))
        candidate = {**s, "discoveries": data, "_ids": current_ids + new_ids}
        r = materialize(base, candidate)
        ids = _index(r)
        keys = zip(new_ids, _SAVED.validate_python(fresh), strict=True)
        trial = {
            **candidate,
            "known": list(s["known"]),
            "stock": dict(s["stock"]),
            "bonds": dict(s["bonds"]),
            "vars": dict(s["vars"]),
            "learned": list(s["learned"]),
        }
        # 目标类型仅在接入新委托时判定。后续同名的其他类型不能改变已接任务。
        targets = dict(s.get("_targets", {}))
        for key, e in keys:
            if e.kind == "quest":
                targets[key] = next(
                    kind
                    for kind in ("place", "item", "npc", "enemy")
                    if (kind, canonical(e.target)) in ids
                )
            loc = ids["place", canonical(e.at)]
            trial["learned"].append(key)
            if e.kind == "place":
                trial["known"].append(key)
            elif e.kind == "item" and e.source == "shop":
                trial["stock"][loc] = {**trial["stock"].get(loc, {}), key: e.stock}
            elif e.kind == "npc":
                trial["bonds"][key] = 0
                trial["_npc_born"] = {**trial.get("_npc_born", {}), key: s["time"]}
            elif e.kind == "enemy":
                trial["vars"]["won_" + key] = False
        if targets:
            trial["_targets"] = targets
    except ValidationError:
        raise BadRequestError("新发现的格式或数值超出范围，本批未加入世界") from None
    except (ValueError, KeyError) as exc:
        raise BadRequestError(
            "新发现未保存，"
            + (str(exc) if isinstance(exc, ValueError) else "引用不存在")
        ) from None
    s.update(trial)
    return r, fresh


# 主叙事回复和单独的探索请求复用同一份短约定。未开启的卡不传入这些文字。
CONTRACT = """世界可以生长。world 是本轮首次出现的事物数组，至多8条。没有新发现时为空数组。不要重复已有对象，不可用它直接修改钱袋、位置、经验或战斗结果。
每条必填 kind、name，可填 description（简短特征）、at（所在地点的完整名称，默认此地）。名称简短唯一。kind 和可用附加字段如下，数字直接写整数。
place 地点，at 为相连的已知地点，minutes 路程1到360分钟，landscape 选 valley/harbor/ridge。
item 物品，source 选 shop 售卖或 find 供拾取，price 单价1到1000，stock 库存1到20，heal 治疗0到20。
npc 人物，role 身份，personality 性格，interests 在意的利益，hire 雇金1到200（不可招募为0）。enemy 敌人，hp 体力1到200，damage 反击伤害1到20。
quest 任务，target 必填，必须是已存在或同批新增的地点、物品、人物或新敌人的准确名称，分别以到达、持有、交谈、击败为目标，reward 奖金0到50。
lore 见闻。只写剧情里实际出现的内容。新增本身不等于已经购买、拾取、出行、招募、接任务或开战。"""


def context(r, s, query="", budget=640):
    """从本局账本取相关条目，显式点名和未完任务优先，不依赖模型长对话记忆。"""
    from app.narrative.context_manager import estimate_tokens

    loc = r.places[s["location"]].name
    entries = s.get("discoveries", [])
    active = {q.name for key, q in r.quests.items() if s["quests"].get(key) == "active"}
    related = {e.get("target") for e in entries if e["name"] in active}
    owned = {r.items[k].name for k in s["bag"]}
    party = {r.people[k].name for k in s["party"]}
    query = canonical(query[:2000])
    named = {e["name"] for e in entries if canonical(e["name"]) in query}

    def score(e):
        name = e["name"]
        return (
            100 * int(name in named)
            + 30 * int(name in active or name in related)
            + 20 * int(name == loc or name in party)
            + 10 * int(e["at"] == loc)
            + 5 * int(name in owned)
            + 2 * int(e["at"] in named)
            + 25
            * int(
                e["kind"] == "lore"
                and any(n in e.get("description", "") for n in named)
            )
        )

    data = {"所在": loc, "相关记录": []}
    used = estimate_tokens(core.dump(data))
    ids = _index(r)
    for entry in sorted(reversed(entries), key=score, reverse=True):
        if not score(entry) and len(data["相关记录"]) >= 3:
            break
        kind, name = entry["kind"], entry["name"]
        key = ids[kind, canonical(name)]
        line = [LABELS[kind], name, entry["at"]]
        if kind == "quest":
            line.extend([entry["target"], s["quests"].get(key, "可接")])
        if kind == "npc":
            line.extend(
                [
                    entry.get("role", "旅人")[:20],
                    "同行" if name in party else "关系" + str(s["bonds"][key]),
                ]
            )
            line.extend(n[:60] for n in s["notes"].get(key, [])[-1:])
        if kind == "enemy":
            line.append("已击败" if s["vars"].get("won_" + key) else "尚在")
        if kind == "item":
            line.append("持有" + str(s["bag"].get(key, 0)))
            if entry.get("source", "shop") == "shop":
                shop = ids["place", canonical(entry["at"])]
                line.append("库存" + str(s["stock"].get(shop, {}).get(key, 0)))
                if shop == s["location"]:
                    from .world import market_price

                    line.append("单价" + str(market_price(r, s, key)))
        line.append(entry.get("description", "")[:84])
        cost = estimate_tokens(core.dump(line)) + 2
        # 小窗口优先留下点名对象的身份和状态，再尽可能保留描述。
        if name in named and used + cost > budget:
            line[-1] = line[-1][
                : max(0, budget - used - estimate_tokens(core.dump(line[:-1])) - 5)
            ]
            cost = estimate_tokens(core.dump(line)) + 2
        if used + cost <= budget:
            data["相关记录"].append(line)
            used += cost
        if len(data["相关记录"]) >= 10:
            break
    return data


def request_kind(r, s, text):
    """只对有明确探索或新目标的请求预生成，以便同一回合用到路线、库存和骰点。"""
    from . import intent

    if not r.open_world or s["fight"] or not text or len(text) > 500:
        return None
    clean = intent.compact(text)
    if any(clean == intent.compact(x["label"]) for x in intent.visible(r, s).values()):
        return None
    if re.search(
        r"(?:探索|开拓|搜寻|发现|寻找|探访|探查)(?:一个|一座|一处|这片|一片|全)?(?:未知|新的|陌生|未标|未曾|地图外|地图上没有)",
        clean,
    ) and not re.search("不要|别|先不|不想|不去|如果|假如|[?？]", clean):
        return "探索"
    if intent.passive(text) or re.search("然后|接着|随后|[；;→]", clean):
        return None
    short = intent._PREFIX.sub("", clean)
    move = intent._MOVE.match(short)
    if move:
        dest = short[move.end() :]
        if not dest or re.match(
            "找|问|看|帮|跟|打听|检查|买|卖|调查|追|取|拿|见|哪", dest
        ):
            return None
        if not any(intent.compact(p.name) in dest for p in r.places.values()):
            return "地点"
    trade = intent._TRADE.fullmatch(short)
    if (
        trade
        and trade[1] not in ("卖", "出售", "卖出", "卖掉", "来")
        and not any(intent.compact(it.name) in short for it in r.items.values())
    ):
        return "货物"
    if re.match("挑战|攻击|迎战", short) and not any(
        name in short or e.name in short for name, e in r.enemies.items()
    ):
        return "敌人"
    return None


def propose(adapter, r, s, text, purpose, history):
    """只给模型少量邻近背景。它无权决定玩家动作或返回任意效果。"""
    from . import turn

    task = (
        "设计一处地图上尚未出现的新地点和四个相关对象。按 place、npc、item、enemy、quest 的顺序各给一条。"
        "此行所有实体属于同一新地点，省略 at 字段，由引擎统一连接到当前位置。"
        "物品为当地可买到的货物。任务 target 只用同批 item 或 enemy 的完整名称。"
        "只填下面列出的字段，不要额外嵌套。"
        if purpose == "探索"
        else f"只生成玩家提到的这个新{purpose}，名称要和原文一致，地点接在此地，货物在此地出售。"
    )
    payload = {
        "世界": r.title,
        "风格": r.narration[:350],
        "前情": history[-1].content[-400:] if history else "",
        **context(r, s, text, 440),
        "账本": {k: v for k, v in turn.fields(r, s).items() if not isinstance(v, list)},
        "已知地点": [r.places[k].name for k in s["known"]][-20:],
        "本次行动": text,
    }
    try:
        result = adapter.chat(
            ChatRequest(
                messages=[
                    ChatMessage.system(
                        '你是这款冒险游戏的世界设计者。只输出 {"world":[...]} 格式的 JSON，无代码围栏。'
                        + task
                        + CONTRACT
                    ),
                    ChatMessage.user(core.dump(payload)),
                ],
                max_tokens=1200,
                temperature=0.56,
            )
        )
    except LLMProviderError:
        return None, 0
    spent = result.usage.total_tokens if result.usage else 0
    try:
        data = json.loads(
            (result.content or "")
            .strip()
            .removeprefix("```json")
            .removesuffix("```")
            .strip()
        )
    except (ValueError, RecursionError):
        return None, spent
    if not isinstance(data, dict) or set(data) != {"world"}:
        return None, spent
    rows = data["world"]
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= 8
        or not all(isinstance(e, dict) for e in rows)
    ):
        return None, spent
    if purpose == "探索":
        places = [e.get("name") for e in rows if e.get("kind") == "place"]
        # 主动探索的批次属于同一目的地，路线锚点和附属地点由引擎推导。
        if len(places) != 1 or not isinstance(places[0], str):
            return None, spent
        if any(canonical(p.name) == canonical(places[0]) for p in r.places.values()):
            return None, spent
        rows = [
            {**e, "at": "" if e.get("kind") == "place" else places[0]} for e in rows
        ]
    else:
        # 只为明确指名的新对象补一条定义。拒绝模型擅自替换目的地、商品或对手。
        kind = {"地点": "place", "货物": "item", "敌人": "enemy"}[purpose]
        row = rows[0]
        name = row.get("name")
        if (
            len(rows) != 1
            or row.get("kind") != kind
            or not isinstance(name, str)
            or not canonical(name)
            or canonical(name) not in canonical(text)
        ):
            return None, spent
        rows = [{**row, "at": ""}]
    return rows, spent
