"""可组合的旅行、物品、委托、交战与经营规则。未声明的子系统不产生操作。"""

from .rules import Action, Check, Effect


def validate(r):
    def require(ok, reason):
        if not ok:
            raise ValueError(reason)

    def goods(bundle):
        require(not (bundle.keys() - r.items.keys()), "未定义的物品")

    def stats(bundle):
        require(not (bundle.keys() - r.stats.keys()), "未定义的属性")

    require(not r.places or r.start in r.places, "启用地图后需指定有效的 start")
    require(not r.enemies or r.health in r.stats, "战斗需要 health 指向生命属性")
    require(
        not r.enemies or r.stats[r.health].start > r.stats[r.health].min,
        "战斗生命值必须高于下限",
    )
    require(not r.attack or r.attack in r.stats, "攻击属性未定义")
    require(not r.currency or r.currency in r.stats, "货币属性未定义")
    if (
        r.properties
        or any(p.shop for p in r.places.values())
        or any(p.hire is not None for p in r.people.values())
    ):
        require(bool(r.currency), "经营、商店和雇佣需要指定 currency")
    goods(r.inventory)
    for item in r.items.values():
        stats(item.bonus)
        if item.use:
            r.validate_effect(item.use)
    for a in r.actions.values():
        goods(a.consume)
    for p in r.places.values():
        goods(p.shop)
        require(not p.routes.keys() - r.places.keys(), "路线终点不存在")
        for route in p.routes.values():
            stats(route.cost)
            goods(route.consume)
            require(route.minutes <= 1440, "单次行程最多一天")
    for rec in r.recipes.values():
        goods(rec.ingredients)
        goods(rec.output)
        require(
            rec.minutes <= 1440 and rec.ingredients and rec.output,
            "配方需要材料和产物，耗时最多一天",
        )
    for p in r.people.values():
        require(not p.home or p.home in r.places, "人物住所不存在")
        require(not set(p.schedule.values()) - r.places.keys(), "日程地点不存在")
        require(not p.ties.keys() - r.people.keys(), "未定义关系人")
        require(not p.portrait or p.portrait in r.assets, "未定义立绘")
        require(not set(p.expressions.values()) - r.assets.keys(), "表情立绘未定义")
        stats(p.bonus)
    for b in r.properties.values():
        require(b.place in r.places, "资产地点不存在")
    for q in r.quests.values():
        r.validate_effect(q.reward)
        r.validate_effect(q.penalty)
    for e in r.enemies.values():
        for outcome in (e.reward, e.loss, e.escape):
            r.validate_effect(outcome)


def setup(r, s):
    s.update(
        bag=dict(r.inventory),
        gear={},
        durability={},
        known=[],
        visited=[],
        marks={},
        quests={},
        bonds={k: p.bond for k, p in r.people.items()},
        party=[],
        notes={},
        owns=[],
        stock={k: dict(p.shop) for k, p in r.places.items() if p.shop},
        fight=None,
        learned=[],
        news=[],
        events={},
        business={},
    )
    if r.places:
        s["known"] = [k for k, v in r.places.items() if not v.hidden]
        move_to(s, r.start)


def remember(values, k):
    if k not in values:
        values.append(k)


def move_to(s, location):
    s["location"] = location
    remember(s["visited"], location)
    remember(s["known"], location)


def positions(r, s):
    hour = s["time"] // 60 % 24
    places = {}
    party = set(s["party"])
    for k, p in r.people.items():
        if k in party:
            places[k] = s["location"]
        elif s.get("npc_positions", {}).get(k) in r.places:
            places[k] = s["npc_positions"][k]
        elif p.schedule:
            current = min(p.schedule, key=lambda h: (hour - int(h)) % 24)
            places[k] = p.schedule[current]
        else:
            places[k] = p.home or s["location"]
    return places


def total_weight(r, s):
    return sum(r.items[k].weight * n for k, n in s["bag"].items())


def facts(r, s):
    day = s["time"] // 1440
    bonus = {key: 0 for key in r.stats}
    for k in s["gear"].values():
        for name, n in r.items[k].bonus.items():
            bonus[name] += n
    for key in s["party"]:
        for name, n in r.people[key].bonus.items():
            bonus[name] += n
    values = {
        "weather": r.weather[day % len(r.weather)] if r.weather else "",
        "season": r.seasons[(day // r.season_days) % len(r.seasons)]
        if r.seasons
        else "",
        "weight": total_weight(r, s),
        "combat": bool(s["fight"]),
        "team": len(s["party"]),
    }
    owned, visited, party = set(s["owns"]), set(s["visited"]), set(s["party"])
    for prefix, d in {
        "items": {k: s["bag"].get(k, 0) for k in r.items},
        "gear": s["gear"],
        "bonus": bonus,
        "bonds": s["bonds"],
        "npc": positions(r, s),
        "quests": {k: s["quests"].get(k, "available") for k in r.quests},
        "owns": {k: k in owned for k in r.properties},
        "visited": {k: k in visited for k in r.places},
        "party": {k: k in party for k in r.people},
        "talked": {k: k in s.get("talked", []) for k in r.people} if r.open_world else {},
        "event": {k: s["events"].get(k, {}).get("stage", "idle") for k in r.events},
        "business": {k: s["business"].get(k, {}).get("level", 0) for k in r.ventures},
    }.items():
        values.update({prefix + "." + k: v for k, v in d.items()})
    return values


def change_bag(s, k, n):
    s["bag"][k] = s["bag"].get(k, 0) + n
    if s["bag"][k] <= 0:
        del s["bag"][k]
        s["durability"].pop(k, None)
        s["gear"] = {slot: v for slot, v in s["gear"].items() if v != k}


def apply(s, e, r):
    for k, n in e.give.items():
        change_bag(s, k, n)
    if e.travel:
        move_to(s, e.travel)
    if e.encounter:
        s["fight"] = {"enemy": e.encounter, "hp": r.enemies[e.encounter].hp, "round": 0}
    for k, n in e.bond.items():
        s["bonds"][k] += n
    for k in e.discover:
        remember(s["known"], k)
    for k in e.unlock:
        remember(s["learned"], k)
    s["quests"].update(e.quests)


def market_price(r, s, key):
    place = r.places[s["location"]]
    base = r.items[key].price * place.factor // 100
    supply = max(1, place.shop[key])
    remaining = s["stock"][s["location"]][key]
    return min(
        1000000,
        max(
            1,
            base * max(60, min(175, 100 + 40 * (supply - remaining) // supply)) // 100,
        ),
    )


def person_goal(person, state):
    row = state.get("npc_clock", {}).get("people", {}).get(person.name, {})
    if row.get("paused"):
        return "已放弃原计划，尚未决定下一步"
    if row.get("active"):
        return row["active"]["goal"] + ("（已达成）" if "done" in row else "")
    return person.goal


def location_name(r, k):
    return r.places[k].name if k in r.places else k


def intent(r, s):
    fight = s["fight"]
    enemy = r.enemies[fight["enemy"]]
    pattern = list(enemy.intents.items())
    return pattern[fight["round"] % len(pattern)]


def catalogue(r, s, values, target=None):
    """从作者配置生成内置操作。命名空间含冒号，不会与作者操作重名。"""
    from .core import matches

    # 单步执行只实例化指定物品或地点的操作，校验逻辑和完整菜单共用。
    action, _, ref = (target or "").partition(":")

    def entries(source, *kinds):
        if target is None:
            return source.items()
        if action in kinds and ref in source:
            return ((ref, source[ref]),)
        return ()

    place = r.places.get(s["location"])
    if s["fight"]:
        # 互动卡的普通攻击与格挡也使用服务端检定。保留原离线卡的固定伤害设定。
        attack = Check(stat=r.attack, dc=11) if r.dialogue_entry and r.attack else None
        yield (
            "fight:attack",
            Action(label="攻击", combat=True, damage=2, minutes=1, check=attack),
            "行动",
        )
        yield (
            "fight:block",
            Action(label="格挡", combat=True, guard=5, damage=1, minutes=1, check=attack),
            "行动",
        )
        yield (
            "fight:escape",
            Action(
                label="撤退",
                combat=True,
                minutes=5,
                description="放弃本场奖励并承受撤退后果",
            ),
            "行动",
        )
        return

    def money(n):
        return {r.currency: n} if n else {}

    if place:
        known = set(s["known"]) if target is None else s["known"]
        for k, way in entries(place.routes, "go"):
            if k in known and matches(values, way.when):
                name = r.places[k].name
                yield (
                    "go:" + k,
                    Action(
                        label="前往 " + name,
                        minutes=way.minutes,
                        cost=way.cost,
                        consume=way.consume,
                        description=way.via,
                        success=Effect(
                            travel=k,
                            text="乘行方式 · " + way.via + "。抵达" + name + "。",
                        ),
                    ),
                    "地图",
                )
        for k, n in entries(s["stock"].get(s["location"], {}), "buy", "sell"):
            item = r.items[k]
            price = market_price(r, s, k)
            if n:
                yield (
                    "buy:" + k,
                    Action(
                        label="买入 " + item.name,
                        cost=money(price),
                        description=f"库存 {n} · {item.quality} · 重量 {item.weight}",
                        success=Effect(give={k: 1}),
                    ),
                    "市集",
                )
            if s["bag"].get(k):
                sell = max(1, price * 55 // 100)
                yield (
                    "sell:" + k,
                    Action(
                        label="卖出 " + item.name,
                        consume={k: 1},
                        description=f"获得 {sell} {r.stats[r.currency].label}",
                        success=Effect(add=money(sell)),
                    ),
                    "市集",
                )
    for k, n in entries(s["bag"], "use", "off", "equip", "repair", "drop"):
        item = r.items[k]
        if item.use:
            yield (
                "use:" + k,
                Action(
                    label="使用 " + item.name,
                    description=item.description,
                    consume={k: 1},
                    success=item.use,
                ),
                "行囊",
            )
        if item.slot:
            if k in s["gear"].values():
                yield "off:" + k, Action(label="卸下 " + item.name), "行囊"
            elif s["durability"].get(k, item.durability) or not item.durability:
                yield (
                    "equip:" + k,
                    Action(label="装备 " + item.name, description=item.description),
                    "行囊",
                )
            if r.currency and s["durability"].get(k, item.durability) < item.durability:
                yield (
                    "repair:" + k,
                    Action(
                        label="修理 " + item.name,
                        cost=money(max(1, item.price // 4)),
                        minutes=20,
                    ),
                    "行囊",
                )
        yield (
            "drop:" + k,
            Action(
                label="放下 " + item.name, consume={k: 1}, description="丢弃一件物品"
            ),
            "行囊",
        )
    for k, rec in entries(r.recipes, "craft"):
        yield (
            "craft:" + k,
            Action(
                label=("拆解 " if rec.salvage else "合成 ") + rec.name,
                when=rec.when,
                consume=rec.ingredients,
                minutes=rec.minutes,
                success=Effect(give=rec.output),
                description="产物 · "
                + "、".join(
                    r.items[i].name + " × " + str(n) for i, n in rec.output.items()
                ),
            ),
            "工坊",
        )
    for k, q in entries(r.quests, "accept"):
        if k not in s["quests"] and matches(values, q.when):
            yield (
                "accept:" + k,
                Action(
                    label="接受 " + q.name,
                    description=q.description,
                    success=Effect(quests={k: "active"}),
                ),
                "任务",
            )
    for k, p in entries(r.people, "talk", "leave", "hire"):
        if values["npc." + k] != s["location"]:
            continue
        yield (
            "talk:" + k,
            Action(
                label="交谈 · " + p.name,
                minutes=10,
                success=Effect(text=p.dialogue or person_goal(p,s)),
            ),
            "人物",
        )
        if k in s["party"]:
            yield "leave:" + k, Action(label="告别 " + p.name), "人物"
        elif p.hire is not None:
            yield (
                "hire:" + k,
                Action(
                    label="招募 " + p.name,
                    cost=money(p.hire),
                    description=f"日薪 {p.wage}",
                ),
                "人物",
            )
    for k, b in entries(r.properties, "own"):
        if k not in s["owns"] and b.place == s["location"] and matches(values, b.when):
            yield (
                "own:" + k,
                Action(
                    label="购置 " + b.name,
                    cost=money(b.price),
                    description=f"每日收益 {b.income}，至少需要 {b.staff} 名雇员",
                    minutes=30,
                ),
                "经营",
            )
    for k, v in entries(r.ventures, "build", "improve"):
        b = s["business"].get(k)
        if not b and matches(values, v.when):
            yield (
                "build:" + k,
                Action(
                    label="开设" + v.name,
                    cost=money(v.price),
                    minutes=v.minutes,
                    aliases=v.aliases,
                    description=f"每日收入 {v.income}，维护 {v.upkeep}，需 {v.staff} 名雇员",
                ),
                "经营",
            )
        elif b and b["place"] == s["location"] and v.upgrade and b["level"] < 3:
            yield (
                "improve:" + k,
                Action(
                    label="扩建" + b["name"],
                    cost=money(v.upgrade),
                    minutes=v.minutes,
                    description="升级后每日增加一份产出和一份收入",
                ),
                "经营",
            )
    if (
        r.places
        or r.people
        or r.properties
        or r.weather
        or r.seasons
        or r.events
        or r.ventures
    ):
        yield "wait:hour", Action(label="等候一小时", minutes=60), "行动"
        yield (
            "wait:day",
            Action(
                label="休息至次日",
                minutes=1440 - s["time"] % 1440 + min(480, s["time"] % 1440),
            ),
            "行动",
        )


def disabled(r, s, key, a, load):
    misses = [
        r.items[k].name + "不足" for k, n in a.consume.items() if s["bag"].get(k, 0) < n
    ]
    if r.capacity and (key.startswith(("go:", "buy:", "craft:")) or a.success.travel):
        weight = (
            load
            + sum(r.items[k].weight * n for k, n in a.success.give.items())
            - sum(r.items[k].weight * n for k, n in a.consume.items())
        )
        if weight > r.capacity:
            misses.append("负重超限")
    return misses


def run(r, s, key, name):
    kind, _, target = key.partition(":")
    if kind in ("equip", "off", "repair"):
        item = r.items[target]
        if kind == "equip":
            s["gear"][item.slot] = target
        elif kind == "off":
            s["gear"].pop(item.slot, None)
        else:
            s["durability"][target] = item.durability
    elif kind in ("sell", "buy"):
        s["stock"][s["location"]][target] += 1 if kind == "sell" else -1
    elif kind == "own":
        remember(s["owns"], target)
    elif kind == "accept" and not s.get("tracked"):
        s["tracked"] = target
    elif kind == "build":
        s["business"][target] = {
            "place": s["location"],
            "name": name or r.ventures[target].name,
            "level": 1,
        }
    elif kind == "improve":
        s["business"][target]["level"] += 1
    elif kind == "hire":
        remember(s["party"], target)
    elif kind == "leave":
        s["party"].remove(target)
    elif kind == "talk":
        if r.open_world:
            remember(s.setdefault("talked", []), target)
        notes = s["notes"].setdefault(target, [])
        notes.append(
            f"第 {s['time'] // 1440 + 1} 日，在{location_name(r, s['location'])}交谈"
        )
        s["notes"][target] = notes[-8:]


def duel(r, s, key, a, roll, values):
    from .core import apply_effect

    fight = s["fight"]
    enemy = r.enemies[fight["enemy"]]
    if key == "fight:escape":
        s["fight"] = None
        apply_effect(r, s, enemy.escape)
        return enemy.escape.text or "你退出了战斗。"
    name, hit = intent(r, s)
    damage = a.damage
    if r.attack and damage:
        damage += values["stats." + r.attack] + values["bonus." + r.attack]
    if roll:
        damage = 0 if not roll["ok"] else damage * (2 if roll["face"] == 20 else 1)
    fight["hp"] -= max(0, damage)
    fight["round"] += 1
    for slot, k in list(s["gear"].items()):
        if limit := r.items[k].durability:
            s["durability"][k] = s["durability"].get(k, limit) - 1
            if not s["durability"][k]:
                del s["gear"][slot]
    if fight["hp"] <= 0:
        s["fight"] = None
        apply_effect(r, s, enemy.reward)
        return "击败" + enemy.name + "。" + enemy.reward.text
    place = r.places.get(s["location"])
    incoming = max(
        0,
        hit
        - (a.guard if not roll or roll["ok"] else 0)
        - (place.defense if place else 0),
    )
    apply_effect(r, s, Effect(add={r.health: -min(incoming, 100000000)}))
    if s["stats"][r.health] <= r.stats[r.health].min:
        s["fight"] = None
        apply_effect(r, s, enemy.loss)
        return "战败。" + enemy.loss.text
    return f"造成 {max(0, damage)} 点伤害。{enemy.name}使出「{name}」，受到 {incoming} 点伤害。"


def daily(r, s):
    from .core import apply_effect

    notice = []
    for k in list(s["party"]):
        p = r.people[k]
        if not p.wage:
            continue
        if s["stats"][r.currency] - r.stats[r.currency].min < p.wage:
            s["party"].remove(k)
            notice.append(p.name + "因欠薪离队")
        else:
            s["stats"][r.currency] -= p.wage
            notice.append("支付" + p.name + "日薪 " + str(p.wage))
    for k, b in s["business"].items():
        v = r.ventures[k]
        if (
            len(s["party"]) < v.staff
            or s["stats"][r.currency] - r.stats[r.currency].min < v.upkeep
        ):
            notice.append(b["name"] + "停业，需补充人手或维护费")
            continue
        profit = v.income * b["level"] - v.upkeep
        apply_effect(r, s, Effect(add={r.currency: profit}))
        for ref, count in v.produce.items():
            change_bag(s, ref, count * b["level"])
        notice.append(b["name"] + "净收入 " + str(profit))
    for k in s["owns"]:
        b = r.properties[k]
        if len(s["party"]) >= b.staff:
            apply_effect(r, s, Effect(add={r.currency: b.income}))
            notice.append(b.name + "收益 " + str(b.income))
        else:
            notice.append(b.name + "缺人停业")
    for loc, stock in s["stock"].items():
        for k, n in stock.items():
            base = r.places[loc].shop[k]
            stock[k] += int(n < base) - int(n > base)
    return notice


def resolve(r, s, values):
    from .core import facts as current, matches, apply_effect

    notices = []
    for k, q in r.quests.items():
        if s["quests"].get(k) != "active":
            continue
        failed = bool(q.fail and matches(values, q.fail))
        if failed or matches(values, q.complete):
            reward = q.penalty if failed else q.reward
            apply_effect(r, s, reward)
            s["quests"][k] = "failed" if failed else "done"
            # 后续任务可能依赖这次奖励，只有结算后才刷新。
            values = current(s, r)
            notices.append(
                q.name + (" · 失败 " if failed else " · 完成 ") + reward.text
            )
    if s["quests"].get(s.get("tracked")) != "active":
        s["tracked"] = ""
    learned = set(s["learned"])
    for k, e in r.codex.items():
        if e.when and k not in learned and matches(values, e.when):
            s["learned"].append(k)
            notices.append("解锁" + e.category + " · " + e.name)
    return notices, values


def presentation(r, s, values=None):
    """只向玩家显示已经发现的内容。未解锁的地点和结局不下发。"""
    from .core import matches, facts as current

    v = current(s, r) if values is None else values
    known = set(s["known"])
    places = {}
    for k in s["known"]:
        p = r.places[k]
        places[k] = {
            "name": p.name,
            "x": p.x,
            "y": p.y,
            "terrain": p.terrain,
            "routes": [
                t
                for t, route in p.routes.items()
                if t in known and matches(v, route.when)
            ],
        }
    bag = {}
    for k in s["bag"]:
        item = r.items[k]
        bag[k] = {
            **item.model_dump(exclude={"use"}),
            "remaining": s["durability"].get(k, item.durability),
        }
    # 玩家已听说的异地人物和委托可查看，交谈或接受仍按实际位置判定。
    discovered = {(e["kind"], e["name"]) for e in s.get("discoveries", [])}
    people = {}
    for k, p in r.people.items():
        if (
            v["npc." + k] == s["location"]
            or k in s["notes"]
            or k in s["party"]
            or k in s.get("npc_positions", {})
            or ("npc", p.name) in discovered
        ):
            portrait = p.expressions.get(s["vars"].get("mood." + k), p.portrait)
            people[k] = {
                "name": p.name,
                "role": p.role,
                "goal": person_goal(p,s),
                "portrait": portrait,
                "home": location_name(r, p.home) if p.home else "",
                "where": location_name(r, v["npc." + k]),
                "wage": p.wage,
                "ties": {r.people[ref].name: text for ref, text in p.ties.items()},
            }
    from .planner import objectives

    quests = {
        k: {"name": q.name, "kind": q.kind, "description": q.description,
            **({"at":location_name(r,q.when["location"])} if ("quest",q.name) in discovered else {})}
        for k, q in r.quests.items()
        if k in s["quests"] or ("quest",q.name) in discovered or (not q.hidden and matches(v, q.when))
    }
    fight = s["fight"]
    for k, q in quests.items():
        if s["quests"].get(k) == "active":
            q["objectives"] = objectives(r, s, k, v)
    names = {k: p["name"] for k, p in people.items()}
    return {
        "labels": {
            "items": {k: i.name for k, i in r.items.items()},
            "bonds": names,
            "party": names,
            "npc": names,
            "quests": {k: q["name"] for k, q in quests.items()},
            "bonus": {k: m.label for k, m in r.stats.items()},
            "visited": {k: p["name"] for k, p in places.items()},
            "event": {k: r.events[k].title for k in s["events"]},
            "business": {k: v["name"] for k, v in s["business"].items()},
            "owns": {k: r.properties[k].name for k in s["owns"]},
        },
        "capacity": r.capacity,
        "bag": bag,
        "map": places,
        "people": people,
        "quests": quests,
        "properties": [r.properties[k].model_dump() for k in s["owns"]],
        "business": [
            {
                **b,
                "location": location_name(r, b["place"]),
                **r.ventures[k].model_dump(
                    include={"income", "staff", "upkeep", "produce"}
                ),
            }
            for k, b in s["business"].items()
        ],
        "codex": [r.codex[k].model_dump(exclude={"when"}) for k in s["learned"]],
        "fight": {
            "name": r.enemies[fight["enemy"]].name,
            "intent": intent(r, s),
            "hp": fight["hp"],
            "max": r.enemies[fight["enemy"]].hp,
        }
        if fight
        else None,
    }
