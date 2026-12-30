"""一个时钟服务普通卡、对话行动和游戏面板。按里程碑推进，跨度不决定调用次数。"""

from __future__ import annotations

import copy
import heapq
import json
import uuid
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import select

from app.db.models import NpcTurn

from . import npc_goals, npc_social
from .game import core, events, intent, timeflow, world


def _project(person):
    profile = person.get("profile")
    return profile.project if profile else None


def _spec(name, person, row=None):
    if row and row.get("active"):
        active = row["active"]
        return active["hours"] * 60, active["stages"], None
    plan = _project(person)
    if plan:
        return plan.hours * 60, plan.stages, plan.after
    role = person["role"][:16] or "日常"
    hours = 2 + sum(map(ord, name)) % 5
    return (
        hours * 60,
        [
            "为" + role + "事务做准备",
            "着手处理" + role + "事务",
            "完成了一轮" + role + "事务",
        ],
        None,
    )


def _signature(project):
    return (
        uuid.uuid5(uuid.NAMESPACE_URL, project.model_dump_json()).hex[:12]
        if project
        else ""
    )


def _public(actor, minute, kind, text, **extra):
    return {
        "actor": actor,
        "time": minute,
        "kind": kind,
        "text": text,
        "method": "时间推进",
        **extra,
    }


def initialize(state, cast):
    stats = state.setdefault("people", {})
    for a, person in cast.items():
        signature = _signature(_project(person))
        if stats.get(a, {}).get("key") != signature:
            stats[a] = {"key": signature, "work": 0, "stage": 0, "cycles": 0}


def advance(state, cast, edges, start, stop):
    """每人至多首次完成一次计划、接受一次协助。余下的日常循环用除法结算。"""
    initialize(state, cast)
    stats = state["people"]
    active = {
        a: person
        for a, person in cast.items()
        if not person.get("party") and not stats[a].get("paused")
    }
    specs = {a: _spec(a, p, stats[a]) for a, p in active.items()}
    waiting = defaultdict(list)
    outgoing = defaultdict(list)
    for (a, b), edge in edges.items():
        if a in active and b in active and a != b:
            outgoing[a].append((b, edge["affinity"] + edge["trust"]))
    queue = []
    due = {}
    targets = {}
    starts = {}
    completed = {}
    changes = []
    interventions = {}

    def schedule(a, minute):
        due[a] = minute
        starts.setdefault(a, max(start, minute - targets[a]))
        if minute <= stop:
            heapq.heappush(queue, (minute, a))

    for a, (period, stages, after) in specs.items():
        old = stats[a]
        total = period * len(stages)
        if "done" in old:
            total += (old["cycles"] + 1) * period * 3
        targets[a] = total
        if (
            "done" not in old
            and after
            and not npc_goals.fulfilled(stats.get(after, {}))
        ):
            waiting[after].append(a)
        else:
            # 按需补算时，前置人物可能在最近一次见面之后才完成工作。
            parent = stats.get(after, {}) if after else {}
            available = (
                parent.get("delivered", parent.get("done", start))
                if "done" not in old
                else start
            )
            schedule(a, max(start, available) + total - old["work"])

    while queue:
        minute, a = heapq.heappop(queue)
        if a in completed or due[a] != minute:
            continue
        completed[a] = minute
        # 显式承接只使用前置完成之后的时间，不能把整段跨度分给下游。
        children = waiting.get(a, ()) if "original" not in stats[a] else ()
        for b in children:
            pace, stages, _ = specs[b]
            schedule(b, minute + pace * len(stages) - stats[b]["work"])
            changes.append(
                _public(b, minute, "接力", f"{a}完成计划，{b}接手下一段工作。", cause=a)
            )
        if children:
            continue
        # 未指定接力时按有向关系支援或干扰，影响对方实际完成时间。单人本批只受一次影响。
        for b, score in sorted(outgoing[a], key=lambda pair: -abs(pair[1])):
            if (
                b in interventions
                or b not in due
                or due[b] <= minute
                or abs(score) < 20
            ):
                continue
            pace, stages, _ = specs[b]
            amount = min(60, pace // 2)
            worked = targets[b] + minute - due[b]
            # 竞争至多损失本阶段的部分工时，不撤销已经完成的里程碑。
            time = (
                max(minute, due[b] - amount)
                if score > 0
                else due[b] + min(amount, worked % pace)
            )
            if time == due[b]:
                continue
            diff = due[b] - time
            interventions[b] = (minute, due[b])
            schedule(b, time)
            verb = "帮忙分担" if diff > 0 else "争用资源"
            result = "提前" if diff > 0 else "推迟"
            changes.append(
                _public(
                    b,
                    minute,
                    "协助" if diff > 0 else "竞争",
                    f"{a}{verb}，{b}的进度{result}{abs(diff)}分钟。",
                    cause=a,
                )
            )
            break

    for a, (period, stages, after) in specs.items():
        old = stats[a]
        target = len(stages) * period
        if a in due:
            work = targets[a] + stop - due[a]
        else:
            continue
        count = min(len(stages), work // period)
        if count > old["stage"]:
            # 只记录实际跨过的有限阶段。大量重复事务合成一条经历。
            for i in range(old["stage"], count):
                when = due[a] - target + (i + 1) * period
                if a in interventions:
                    moment, original = interventions[a]
                    prior = original - target + (i + 1) * period
                    when = prior if prior <= moment else max(moment, when)
                when = max(starts[a], when)
                changes.append(
                    _public(
                        a,
                        when,
                        "完成" if i + 1 == len(stages) else "进展",
                        f"{a} · {stages[i]}",
                        stage=i + 1,
                    )
                )
        old.update(work=work, stage=count)
        if a in completed and "done" not in old:
            old["done"] = completed[a]
            if "original" not in old:
                old["delivered"] = completed[a]
            npc_goals.finish(old, a, completed[a], stop, active[a]["place"], changes)
        period, stages, _ = _spec(a, active[a], old)
        cycles = max(0, old["work"] - len(stages) * period) // (period * 3)
        if cycles > old["cycles"]:
            amount = cycles - old["cycles"]
            changes.append(
                _public(
                    a,
                    stop,
                    "近况",
                    f"{a}继续打理{active[a]['role'][:16] or '日常'}事务，完成{amount}轮。",
                    cycles=amount,
                )
            )
        old["cycles"] = cycles
    changes.sort(
        key=lambda e: (
            e["time"],
            {
                "完成": 0,
                "建成": 1,
                "达成": 1,
                "接力": 2,
                "接续": 2,
                "竞争": 2,
                "协助": 2,
            }.get(e["kind"], 3),
        )
    )
    state["now"] = stop
    return changes


def _summary(start, stop, changes):
    people = len({e["actor"] for e in changes})
    linked = sum(1 for e in changes if e.get("cause"))
    cycles = sum(e.get("cycles", 0) for e in changes)
    return {
        "from": start,
        "to": stop,
        "people": people,
        "links": linked,
        "cycles": cycles,
        "text": f"{timeflow.span(stop - start)}过去，{timeflow.at(stop)}。{people}人有进展，{linked}次联动。"
        + (f"另合并{cycles}轮日常。" if cycles else ""),
    }


def _highlights(changes):
    # 主叙事只取三件有代表性的公开变化。完整时间线供玩家查阅。
    picked = []
    for event in sorted(
        changes,
        key=lambda e: (
            e["kind"] not in {"建成", "接续", "放弃", "调整", "达成", "制定"},
            not e.get("cause"),
            e["kind"] != "完成",
            -e["time"],
        ),
    ):
        if not any(old["actor"] == event["actor"] for old in picked):
            picked.append(event)
        if len(picked) >= 3:
            break
    return sorted(picked, key=lambda e: e["time"])


def _resume(db, room, before=None):
    from .npc import _rows

    row = db.scalar(
        _rows(room, before).where(NpcTurn.event_json.contains('"clock":')).limit(1)
    )
    return json.loads(row.event_json).get("clock", {}) if row else {}


def describe(db, room, pov):
    if not pov.config.clock:
        return None
    state = (
        core.gameplay(room)[1].get("npc_clock", {})
        if room.game_rev
        else _resume(db, room)
    )
    now = core.gameplay(room)[1]["time"] if room.game_rev else state.get("now", 480)
    rows = []
    for a, person in pov.cast.items():
        old = state.get("people", {}).get(a, {})
        if old.get("key") != _signature(_project(person)):
            old = {}
        pace, steps, after = _spec(a, person, old)
        count = min(len(steps), old.get("stage", 0))
        parent = state.get("people", {}).get(after, {})
        waiting = after and not npc_goals.fulfilled(parent)
        stalled = waiting and parent.get("original")
        rows.append(
            dict(
                actor=a,
                seen=old.get("seen") if pov.config.on_contact else None,
                seen_label=timeflow.at(old["seen"])
                if pov.config.on_contact and "seen" in old
                else "",
                absent=timeflow.span(now - old["seen"])
                if pov.config.on_contact and old.get("seen", now) < now
                else "",
                goal=npc_goals.current(person, old),
                policy=getattr(person.get("profile"), "goal_policy", None) or "free",
                legacy=old.get("legacy", []),
                queued=old.get("queued", {}).get("goal", ""),
                source="暂停"
                if old.get("paused")
                else "AI"
                if old.get("active")
                else "作者"
                if _project(person)
                else "日常",
                stage=count,
                total=len(steps),
                cycles=old.get("cycles", 0),
                status="同行中"
                if person.get("party")
                else "已放弃 · 待定新目标"
                if old.get("paused")
                else "前置计划已改变 · 等待改道"
                if stalled
                else "等待" + after
                if waiting
                else "已完成 · 继续日常"
                if count == len(steps)
                else "下一步 · " + steps[count],
                progress=100
                if count == len(steps)
                else old.get("work", 0) * 100 // (pace * len(steps)),
            )
        )
    return {
        "time": now,
        "label": timeflow.at(now),
        "plans": rows,
        "reviews": npc_goals.history(db, room) if pov.config.adaptive else [],
        "last": state.get("last"),
        "highlights": state.get("highlights", []),
    }


def _settle_game(r, s, state, changes):
    s["npc_clock"] = state
    if not changes:
        return
    s["news"] = (
        s["news"]
        + [
            {
                "day": e["time"] // 1440 + 1,
                "title": e["kind"] + " · " + e["actor"],
                "text": e["text"],
            }
            for e in changes
        ]
    )[-40:]
    # 由人物计划触发的任务和图鉴在同一次提交里可用。
    _, values = events.advance(r, s)
    world.resolve(r, s, values)


def _simulate(
    db,
    room,
    pov,
    state,
    start,
    stop,
    before=None,
    *,
    adapter=None,
    replay=None,
    news=(),
    jump=None,
):
    edges = npc_social.relations(db, room, pov, before) if pov.config.autonomy else {}
    changes = []
    elapsed = stop - start
    gap = pov.config.decision_hours * 60
    due = state.get("credit", 0) + elapsed >= gap
    # 从按需模式切回并行后，以更新过的世界时刻作为之后重启按需模式的起点。
    state.pop("origin", None)
    paused = any(data.get("paused") for data in state.get("people", {}).values())
    ready = due and (elapsed >= 30 * 1440 or paused or state.get("slot", 0) % 2 == 0)
    slots = []
    replayed = None if replay is None else replay.get("reviews", [])
    if pov.config.adaptive and adapter and elapsed > 0:
        if replayed is not None:
            slots = sorted({r["time"] for r in replayed if start <= r["time"] < stop})
        elif ready and pov.config.life == "ai" and not (pov.private or pov.request):
            count = pov.config.long_reviews if elapsed >= 30 * 1440 else 1
            slots = [start + elapsed * i // count for i in range(count)]
    cursor = start
    used = set()
    initialize(state, pov.cast)
    for moment in slots:
        if moment > cursor:
            changes.extend(advance(state, pov.cast, edges, cursor, moment))
            if jump:
                jump.until(moment, changes)
        if jump:
            news = jump.news()
        changes.extend(
            npc_goals.review(
                db,
                room,
                pov,
                before,
                state,
                edges,
                moment,
                stop,
                changes or state.get("highlights", []),
                news,
                adapter,
                replayed,
                used,
            )
        )
        cursor = moment
    changes.extend(advance(state, pov.cast, edges, cursor, stop))
    state["last"] = _summary(start, stop, changes)
    state["highlights"] = _highlights(changes)
    return changes


def schedule_jump(db, room, r, s, minutes, before, adapter, replay, turn, jump):
    """先推算里程碑，随后由游戏时钟在各自发生的时刻公布。"""
    from . import npc

    cfg = npc.settings(room)
    if not cfg.clock or cfg.on_contact:
        return None, None
    scene = SimpleNamespace(game_rev=True, _gameplay=(r, s))
    cast, place = npc._roster(db, room, scene, cfg, None, "", before)
    pov = npc.Perspective(cfg, 0, cast, place=place)
    state = copy.deepcopy(s.get("npc_clock", {}))
    initialize(state, pov.cast)
    previous = s.setdefault("npc_clock", {}).setdefault("people", {})
    for name, record in state["people"].items():
        if previous.get(name, {}).get("key") != record["key"]:
            previous[name] = {"stage": 0, "cycles": 0}
    changes = _simulate(
        db,
        room,
        pov,
        state,
        s["time"],
        s["time"] + minutes,
        before,
        adapter=adapter,
        replay=replay,
        jump=jump,
    )
    turn.reviews = pov.reviews
    turn.spent += pov.spent
    return state, changes


def direct(db, room, r, s, start, actions=()):
    """面板结算没有发言或模型授权，使用相同的计划和见闻规则。"""
    from . import npc

    if not getattr(room, "npc_settings_json", None):
        return
    cfg = npc.settings(room)
    if not cfg.clock:
        return
    if cfg.on_contact:
        from . import npc_presence

        return npc_presence.direct(db, room, cfg, r, s, start, actions)
    if s["time"] <= start:
        return
    scene = SimpleNamespace(game_rev=True, _gameplay=(r, s))
    cast, place = npc._roster(db, room, scene, cfg, None, "", None)
    pov = npc.Perspective(cfg, 0, cast, place=place)
    state = s.get("npc_clock", {})
    changes = _simulate(db, room, pov, state, start, s["time"])
    _settle_game(r, s, state, changes)


def tick(db, room, pov, action, player, replay, adapter):
    """返回是否有额外决策机会。批量时间推进本身从不访问模型。"""
    if action:
        state = action.after.get("npc_clock", {})
        start, stop = action.before["time"], action.after["time"]
    elif room.game_rev:
        return bool(pov.request)
    else:
        state = _resume(db, room, player.id)
        start = state.get("now", 480)
        duration = timeflow.duration(player.content, start)
        if not duration and intent.passive(player.content):
            duration = 0
        elif not duration:
            duration = pov.config.scene_minutes
        stop = start + duration
        pov.clock = state
    pov.elapsed = stop - start
    if stop > start:
        changes = (
            action.scheduled
            if action and action.scheduled is not None
            else _simulate(
                db,
                room,
                pov,
                state,
                start,
                stop,
                player.id,
                adapter=adapter,
                replay=replay,
                news=[e["title"] + " " + e["text"] for e in action.after["news"][-2:]]
                if action
                else [e["text"] for e in reversed(pov.past[:2])],
            )
        )
        if action and action.scheduled is not None:
            pov.reviews = action.reviews
        pov.clock_events = changes
        npc_goals.publish(action, changes)
        npc_social.record_handoffs(db, room, pov, player.id)
        pov.clock_summary = state["last"]
        pov.clock_note = state["last"]["text"] + " ".join(
            x["text"] for x in state["highlights"]
        )
        if action:
            if action.scheduled is None:
                _settle_game(
                    core.gameplay(action.scene)[0], action.after, state, changes
                )
            action.report = action.report or {}
            action.report["clock"] = state["last"]
            if changes:
                action.report.setdefault("changes", []).append(
                    f"世界动态 · {state['last']['people']}人推进 · {state['last']['links']}次联动"
                )
        else:
            state["now"] = stop
        memories = defaultdict(list)
        for e in sorted(
            changes,
            key=lambda item: item["kind"]
            not in {"制定", "接续", "达成", "建成", "放弃", "调整"},
        ):
            memories[e["actor"]].append(e["text"])
            if "cause" in e:
                memories[e["cause"]].append(e["text"])
        for a, lines in memories.items():
            text = (timeflow.at(stop) + " · " + " ".join(lines))[:180]
            pov.grants.append(
                dict(
                    actor=a,
                    kind="经历",
                    status="有效",
                    detail=text,
                    evidence=text[:140],
                    speaker="世界时钟",
                    topic=uuid.uuid4().hex,
                )
            )
        if pov.elapsed >= 120:
            pov.apart = True
    gap = pov.config.decision_hours * 60
    credit = state.get("credit", 0) + pov.elapsed
    if pov.elapsed:
        state["credit"] = credit % gap
        state["slot"] = state.get("slot", 0) + int(credit >= gap)
    pov.clock_slot = state.get("slot", 0)
    if replay is not None:
        pov.replay_stamp = db.scalar(
            select(NpcTurn.stamp).where(
                NpcTurn.session_id == room.id, NpcTurn.player_id == player.id
            )
        )
        return bool(replay.get("social") or replay.get("activity"))
    # 跨过任意多个周期也只允许一次推理。
    return bool(pov.request or (pov.elapsed and credit >= gap))
