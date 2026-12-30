"""按行程推进时钟和沿途事件。只在副本试走，玩家确认后仍由正式动作入口逐步结算。"""

from heapq import heappop, heappush
from itertools import count

from app.core.exceptions import BadRequestError
from . import core
from .director import staged_copy

MAX_LEGS = 5
MAX_TRIALS = 512


def plan_route(r, state, destination, preference):
    """非负边权的优先队列。地点相同但时间、背包不同的路径不能合并。"""
    if destination not in state["known"] or destination not in r.places:
        raise BadRequestError("只能规划已发现的地点")
    if destination == state["location"]:
        raise BadRequestError("你已在目的地")
    if state["fight"]:
        raise BadRequestError("须先结束当前战斗")
    # 路线到达前才模拟对应的一段。待处理分支仅引用前一步的副本。
    serial = count()
    queue = [((0, 0), next(serial), state, (), (state["location"],), None)]
    for _ in range(MAX_TRIALS):
        if not queue:
            raise BadRequestError("五段行程内没有可通行路线，请检查物资、负重和路况。")
        cost, _, s, steps, visited, edge = heappop(queue)
        if edge:
            s = staged_copy(s)
            try:
                step = core.perform(r, s, "go:" + edge, preview=True, last=False)
            except BadRequestError:
                continue
            if s["location"] != edge:
                continue
            steps = (*steps, step)
            visited = (*visited, edge)
            if edge == destination:
                return {
                    "steps": list(steps),
                    "name": "",
                    "route": {
                        "locations": [r.places[k].name for k in visited],
                        "arrival": s["time"],
                        "minutes": s["time"] - state["time"],
                        "fare": cost[0] if preference == "cheap" else cost[1],
                        "currency": r.stats[r.currency].label if r.currency else "",
                        "preference": preference,
                    },
                }
        if len(steps) >= MAX_LEGS or s["fight"]:
            continue
        place = r.places[s["location"]]
        known = set(s["known"])
        values = core.facts(s, r)
        for key, route in place.routes.items():
            if (
                key in visited
                or key not in known
                or not core.matches(values, route.when)
            ):
                continue
            if any(s["stats"][k] - n < r.stats[k].min for k, n in route.cost.items()):
                continue
            if any(s["bag"].get(k, 0) < n for k, n in route.consume.items()):
                continue
            fare = route.cost.get(r.currency, 0)
            inc = (
                (fare, route.minutes)
                if preference == "cheap"
                else (route.minutes, fare)
            )
            score = (cost[0] + inc[0], cost[1] + inc[1])
            heappush(queue, (score, next(serial), s, steps, visited, key))
    raise BadRequestError("可选岔路过多，请先选择一个较近的中转点。")


def track_quest(r, s, quest):
    if quest and (quest not in r.quests or s["quests"].get(quest) != "active"):
        raise BadRequestError("只能追踪已经接受且尚未结束的任务")
    s["tracked"] = quest


def objectives(r, s, k, values):
    """可见的目标与剩余进度。隐藏地点不给出位置或路由。"""
    quest = r.quests[k]
    rows = []
    for key, need in quest.complete.items():
        subject, _, ref = key.partition(".")
        value = values.get(key)
        data = {"met": core.matches(values, {key: need})}
        if key == "location" and isinstance(need, str):
            if need not in s["known"]:
                rows.append({**data, "text": "探索未知地点"})
            else:
                rows.append(
                    {**data, "text": "抵达" + r.places[need].name, "destination": need}
                )
        elif subject == "talked" and ref in r.people:
            rows.append({**data, "text": "交谈 · " + r.people[ref].name})
        elif subject == "vars" and ref.startswith("won_") and ref[4:] in r.enemies:
            rows.append({**data, "text": "击败 " + r.enemies[ref[4:]].name})
        elif subject in ("items", "stats", "bonds"):
            source = {"items": r.items, "stats": r.stats, "bonds": r.people}[subject]
            if ref not in source:
                continue
            label = r.stats[ref].label if subject == "stats" else source[ref].name
            if subject == "bonds":
                label += "关系"
            if isinstance(need, dict):
                symbols = {"gte": "≥", "gt": ">", "ne": "≠", "lt": "<", "lte": "≤"}
                target = " ".join(symbols[op] + str(n) for op, n in need.items())
            else:
                target = "=" + str(need)
            rows.append({**data, "text": f"{label} {target}（当前 {value}）"})
    return rows
