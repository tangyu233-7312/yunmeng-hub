"""一次行动的输入只有 ID 和当前存档。条件、价格、检定和结果都在服务端计算。"""

from __future__ import annotations

import json
import operator
import uuid
from functools import lru_cache

from pydantic import TypeAdapter, ValidationError

from app.core.exceptions import BadRequestError
from app.narrative import dice
from .rules import Condition, Rules, parse
from . import world


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def token():
    return uuid.uuid4().hex


@lru_cache(maxsize=8)
def _parse_frozen(raw):
    return Rules.model_validate_json(raw)


def base_rules(session):
    """只复用开局定义，绝不缓存会话状态。内嵌大素材只在当前请求中解析一次。"""
    raw = session.game_rules_json
    if len(raw) <= 256_000:
        return _parse_frozen(raw)
    cached = getattr(session, "_loaded_game", None)
    if cached is None or cached[0] != raw:
        cached = session._loaded_game = (raw, Rules.model_validate_json(raw))
    return cached[1]


def gameplay(session):
    """同一请求中的提示和条件共用视图。数据库只保存紧凑的进度。"""
    scene = getattr(session, "_gameplay", None)
    if scene is not None:
        return scene
    base=base_rules(session)
    raw=session.game_json
    cached=getattr(session, "_world_view", None)
    if cached is None or cached[0] is not base or cached[1] != raw:
        from .archive import load
        cached=session._world_view=(base,raw,load(session)[:2])
    return cached[2]


def initial(r: Rules):
    s = {
        "stats": {k: v.start for k, v in r.stats.items()},
        "vars": dict(r.variables),
        "location": r.start or next(iter(r.scenes), ""),
        "time": r.minute,
        "turn": 0,
        "used": {},
        "log": [],
        "text": r.opening,
        "media": {},
    }
    world.setup(r, s)
    from .events import advance

    advance(r, s)
    return s


def initialize(session, hne):
    raw = hne.get("game") if isinstance(hne, dict) else None
    if raw is None:
        return
    rules = parse(raw)
    session.game_rules_json = dump(raw)
    session.game_json = dump(initial(rules))
    session.game_rev = token()
    return rules


def facts(s, r):
    result = {
        "location": s["location"],
        "time": s["time"],
        "turn": s["turn"],
        "hour": s["time"] // 60 % 24,
        "day": s["time"] // 1440 + 1,
    }
    for group in ("stats", "vars", "used"):
        result.update({group + "." + k: v for k, v in s[group].items()})
    result.update(world.facts(r, s))
    result.update(r._social_values)
    for key, marker in r.landmarks.items():
        local = s.get("landmarks", {}).get(key, [-1, marker.initial])
        past = r._site_values.get(key)
        result["landmark." + key] = (past if past and past[0] > local[0] else local)[1]
    plans = s.get("npc_clock", {}).get("people")
    if plans:
        for key, person in r.people.items():
            plan = plans.get(person.name, {})
            root = plan.get("original", plan)
            result["stage." + key] = root.get("stage", 0)
            result["project." + key] = bool(root.get("done"))
            result["cycles." + key] = root.get("cycles", 0)
            result["goal." + key] = plan.get("active", {}).get("goal", "")
            result["achievements." + key] = plan.get("achievements", 0)
            result["abandoned." + key] = plan.get("abandoned", 0)
            result["goal_stage." + key] = plan.get("stage", 0)
    return result


OPS = {
    "gte": operator.ge,
    "lte": operator.le,
    "lt": operator.lt,
    "gt": operator.gt,
    "ne": operator.ne,
}


def matches(values, condition):
    for path, need in condition.items():
        value = values.get(path)
        if isinstance(need, dict):
            for op, threshold in need.items():
                try:
                    if value is None or not OPS[op](value, threshold):
                        return False
                except (TypeError, KeyError):
                    return False
        elif value != need:
            return False
    return True


def apply_effect(r, s, e):
    world.apply(s, e, r)
    for key, change in e.add.items():
        meter = r.stats[key]
        s["stats"][key] = max(
            meter.min,
            min(
                meter.max if meter.max is not None else 10**9, s["stats"][key] + change
            ),
        )
    s["vars"].update(e.set)
    for key, value in e.landmarks.items():
        s.setdefault("landmarks", {})[key] = [s["time"], value]
    for key, change in e.increment.items():
        old = s["vars"].get(key, 0)
        if type(old) is not int:
            raise BadRequestError("变量 " + key + " 不是数值，本次未结算")
        s["vars"][key] = max(-(10**9), min(10**9, old + change))
    for place, changes in e.stock.items():
        for item, change in changes.items():
            s["stock"][place][item] = max(0, s["stock"][place][item] + change)
    for media in ("sound", "illustration"):
        if ref := getattr(e, media):
            s["media"][media] = ref


def options(r, s, *, values=None, target=None):
    from itertools import chain

    if values is None:
        values = facts(s, r)
    source = (
        r.actions.items()
        if target is None
        else (((target, r.actions[target]),) if target in r.actions else ())
    )
    custom = ((k, a, "行动") for k, a in source if a.combat == bool(s["fight"]))
    builtin = (
        world.catalogue(r, s, values, target) if target is None or ":" in target else ()
    )
    for key, a, group in chain(custom, builtin):
        if target is not None and key != target:
            continue
        if not matches(values, a.when):
            continue
        if key in s["used"] and (a.once or s["time"] - s["used"][key] < a.cooldown):
            continue
        unavailable = [
            r.stats[k].label + "不足"
            for k, n in a.cost.items()
            if s["stats"][k] - n < r.stats[k].min
        ]
        unavailable += world.disabled(r, s, key, a, values["weight"])
        check = None
        if c := a.check:
            mod = values["stats." + c.stat] + values["bonus." + c.stat] + c.bonus
            # 天然 1 和 20 始终分别是大失败与大成功。
            check = {
                "stat": r.stats[c.stat].label,
                "bonus": mod,
                "dc": c.dc,
                "chance": max(1, min(19, 21 + mod - c.dc)) * 5,
            }
        yield (
            key,
            a,
            {
                "id": key,
                "label": a.label,
                "description": a.description,
                "minutes": a.minutes,
                "cost": {r.stats[k].label: v for k, v in a.cost.items()},
                "disabled": "、".join(unavailable),
                "check": check,
                "hidden": a.hidden,
                "consume": {r.items[k].name: v for k, v in a.consume.items()},
                "aliases": a.aliases,
                "group": group,
            },
        )


def perform(r, s, key, *, rng=None, name="", preview=False, last=True, menu_only=False):
    before = facts(s, r)
    opt = next(options(r, s, values=before, target=key), None)
    if not opt:
        raise BadRequestError("当前无法使用该行动，请刷新游戏")
    _, a, info = opt
    if menu_only and info["hidden"]:
        raise BadRequestError("该步骤不在可选菜单中")
    if info["disabled"]:
        raise BadRequestError(info["disabled"])
    if preview and menu_only and a.check:
        return info
    if a.check and not last:
        raise BadRequestError("先完成检定，再决定下一步行动")
    if preview and last:
        return info
    s["media"] = {}
    for stat, amount in a.cost.items():
        s["stats"][stat] -= amount
    for item, amount in a.consume.items():
        world.change_bag(s, item, -amount)
    roll = None
    effect = a.success
    if c := a.check:
        roll = info["check"].copy()
        die = dice.evaluate("1d20", rng=rng).total
        total = die + roll["bonus"]
        ok = die == 20 or (die != 1 and total >= c.dc)
        rank = (
            "大成功"
            if die == 20
            else "大失败"
            if die == 1
            else "成功"
            if ok
            else "失败"
        )
        roll.update(face=die, total=total, ok=ok, rank=rank)
        effect = (c.critical if die == 20 else c.fumble if die == 1 else None) or (
            a.success if ok else a.failure
        )
    s["time"] += a.minutes
    s["turn"] += 1
    if key in r.actions:
        s["used"][key] = s["time"]
    world.run(r, s, key, name)
    apply_effect(r, s, effect)
    s["text"] = effect.text or (a.label + " · " + roll["rank"] if roll else a.label)
    if before["combat"] and s["fight"]:
        s["text"] += "　" + world.duel(r, s, key, a, roll, before)
    for who in effect.bond:
        memory = s["notes"].setdefault(who, [])
        memory.append(f"第 {s['time'] // 1440 + 1} 日 · {a.label} · {s['text'][:100]}")
        s["notes"][who] = memory[-8:]
    notices = world.daily(r, s) if s["time"] // 1440 + 1 > before["day"] else []
    from .events import advance

    events, values = advance(r, s)
    completed, after = world.resolve(r, s, values)
    notices.extend(events)
    notices.extend(completed)
    if notices:
        s["text"] += "\n" + "　".join(notices)
    if preview:
        return info
    delta = {
        k: [before.get(k), after.get(k)]
        for k in dict.fromkeys([*after, *before])
        if before.get(k) != after.get(k)
        and k not in ("turn", "time", "hour")
        and not k.startswith("used.")
    }
    entry = {
        "turn": s["turn"],
        "time": s["time"],
        "label": a.label,
        "text": s["text"],
        "delta": dict(list(delta.items())[:32]),
        "roll": roll,
    }
    s["log"] = (s["log"] + [entry])[-80:]
    return entry


def context(session):
    """游戏事实单独注入。普通状态块和模型文本没有写入权限。"""
    if not getattr(session, "game_rev", None):
        return ""
    rules,s = gameplay(session)
    if rules.dialogue_entry:
        from .turn import describe
        return (
            "\n【游戏实时状态】按实际位置、财物、队伍与战况推进剧情。"
            "不要重复结算行记，不可伪造游戏事件或检定。\n" + describe(rules, s, query=getattr(session,"world_query",""), budget=getattr(session,"world_budget",640))
        )
    values = facts(s, rules)
    near = {
        p.name: [p.role, world.person_goal(p,s), s["notes"].get(k, [])[-2:], s["bonds"][k]]
        for k, p in rules.people.items()
        if values["npc." + k] == s["location"]
    }
    return (
        "\n【游戏实况，以此为准。只叙述已结算的结果，不改数值、不重掷】\n"
        + dump(
            {
                "location": world.location_name(rules, s["location"]),
                "time": s["time"],
                "stats": s["stats"],
                "recent": [
                    [v.get("intent") or v["label"], v["text"][:300], v["roll"]]
                    for v in s["log"][-3:]
                ],
                "vars": s["vars"],
                "items": s["bag"],
                "people": near,
                "quests": s["quests"],
                "fight": s["fight"],
                "business": s["business"],
                "news": s["news"][-2:],
                "season": values["season"],
                "weather": values["weather"],
            }
        )[:4500]
    )


_conditions = TypeAdapter(Condition)


def book_for_session(session, book):
    """条件条目先筛选，再进入现有检索预算。允许没有触发词的条件条目。"""
    if book is None:
        return None
    from types import SimpleNamespace

    entries = []
    rules,game = gameplay(session) if getattr(session,"game_rev",None) else (None,None)
    values = facts(game, rules) if game else {}
    changed = False
    for entry in getattr(book, "entries", None) or []:
        ext = entry.get("extensions") if isinstance(entry, dict) else None
        hne = ext.get("hne") if isinstance(ext, dict) else None
        if not isinstance(hne, dict) or "when" not in hne:
            entries.append(entry)
            continue
        changed = True
        try:
            if game and matches(
                values, _conditions.validate_python(hne["when"], strict=True)
            ):
                entries.append({**entry, "_game_hit": True})
        except ValidationError:
            continue
    if not changed:
        return book
    return SimpleNamespace(
        id=book.id,
        name=book.name,
        entries=entries,
        extra_data=book.extra_data,
        game_filtered=True,
        description=book.description,
    )
