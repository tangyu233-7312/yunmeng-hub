"""按实际接触补算人物经历。先结算世界，绝不为缺席者调模型或写进度。"""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from types import SimpleNamespace

from sqlalchemy import select

from app.db.models import NpcTurn

from . import npc_clock, npc_goals, npc_shared, npc_social
from .game import core, intent, timeflow

_CONDITIONAL = re.compile(
    "假如|如果|假设|要是|假装|梦见|想象|倘若|并未|没有见|不去找|没去找|不要去找|不想见|不见面"
)
_NO_CONTACT = re.compile(
    r"(?:别|不|没|未|无须|无需)(?:要|想|用|去|再|曾|必|愿|让)*(?:见到?|碰到|去找|找|叫|问|提到?|提起|拜访|告诉|联系|理会|打扰|通知|邀约|喊|请|带上|让)?(?:了)?\s*$"
)
_CONTINUES = re.compile(
    r"(?:我|再|继续|接着|转身|转头|又)?(?:向|对|问|跟|与|和|追问|叫住|看向|看着|请教|回答|听|打量|递给|望向)(?:了)?[他她]|继续(?:和|与)?(?:交谈|追问|聊天|对话)"
)
_MEET = re.compile("交谈|搭话|攀谈|打招呼|上前询问|问候|拜访|遇到|碰见|迎上去")
_PEER_ACTIONS = {"talk", "hire", "leave"}


def mentioned(text, cast, names, place, prev, history):
    from . import npc

    if not text.strip() or _CONDITIONAL.search(text):
        return []
    if names:
        eligible = [n for n in names if not _NO_CONTACT.search(text[: text.index(n)])]
        if len(eligible) > 1:
            # 「问白蓑，你和檀七…」只让白蓑出场。「我邀请白蓑和檀七」仍是两人同场。
            prefix = text[: text.index(eligible[1])]
            if re.search("打听|听说|有没有|知道|提起|关于|的事", text) or re.search(
                r"(?:问|请教|我对|我向|拜访|见到).*(?:[，,。：:「“]|你与|你和|你跟|当年|以前|之前)",
                prefix,
            ):
                return eligible[:1]
        if npc.is_private(text) and not npc.TRANSFER.search(text):
            return eligible[:1]
        return eligible
    if _CONTINUES.search(text):
        if prev and prev.audience in cast:
            return [prev.audience]
        # 叙述中只有一人出场时，玩家接话才视作接触，单独出现的旁白不会触发推演。
        if len(history) > 1 and history[-2].role == "assistant":
            recent = npc._actors(history[-2].content or "", cast)
            if len(recent) == 1:
                return recent
    if _MEET.search(text) and place:
        here = [n for n, p in cast.items() if p.get("place") == place]
        if len(here) == 1:
            return here
    return []


def _targets(r, keys):
    result = []
    for key in keys:
        op, _, ref = key.partition(":")
        if op in _PEER_ACTIONS and ref in r.people:
            result.append(r.people[ref].name)
        if key in r.actions:
            result.extend(
                person.name
                for person in r.people.values()
                if person.name and person.name in r.actions[key].label
            )
    return result


def _begin(state, start, stop):
    # 只有元数据。首次遇到预设人物之前不建立人物记录。
    state.setdefault("origin", start)
    state["now"] = stop
    if stop > start:
        state["last"] = {
            "from": start,
            "to": stop,
            "people": 0,
            "links": 0,
            "cycles": 0,
            "text": f"经过{timeflow.span(stop - start)}，{timeflow.at(stop)}。人物经历在相遇时更新。",
        }
        state["highlights"] = []


def _since(state, person, row, now):
    start = state["origin"]
    if "born" in person:
        start = max(start, person["born"])
    elif person.get("role") == "旧识" and "seen" not in row:
        start = now
    return min(now, max(start, row.get("seen", start)))


def _summary(state, windows, changes):
    if not windows:
        return
    start = min(t for _, t in windows)
    stop = state["now"]
    last = npc_clock._summary(start, stop, changes)
    last["people"] = len(windows)
    last["text"] = "此次重逢 · " + "，".join(
        a + "相隔" + timeflow.span(stop - t) for a, t in windows[:3]
    )
    if len(windows) > 3:
        last["text"] += f"等{len(windows)}人"
    lives = [e for e in changes if e["kind"] == "重逢"]
    state.update(
        last=last,
        highlights=(
            lives + npc_clock._highlights([e for e in changes if e["kind"] != "重逢"])
        )[:3],
    )


def _advance(
    state, pov, contacts, *, db, room, adapter=None, before=None, replay=None, news=()
):
    """按人读取各自上次出现的时间。时间差仅用于补算个人，不能二次推进世界。"""
    stop = state["now"]
    windows = []
    changes = []
    gap = pov.config.decision_hours * 60
    used = set()
    dirty = False
    for a in dict.fromkeys(contacts):
        if a not in pov.cast:
            continue
        person = pov.cast[a]
        solo = {a: person}
        old = state.get("people", {}).get(a, {})
        start = _since(state, person, old, stop)
        elapsed = stop - start
        npc_clock.initialize(state, solo)
        row = state["people"][a]
        if row.get("seen") != stop:
            dirty = True
        row["seen"] = stop
        if not elapsed or person.get("party"):
            continue
        windows.append((a, start))
        credit = row.get("credit", 0) + elapsed
        row["credit"] = credit % gap
        limit = pov.config.long_reviews if elapsed >= 30 * timeflow.DAY else 1
        prior = (
            None
            if replay is None
            else [r for r in replay.get("reviews", []) if r["actor"] == a]
        )
        if (
            adapter
            and not pov.request
            and (
                prior
                or (
                    prior is None
                    and pov.config.life == "ai"
                    and credit >= gap
                    and len(used) < limit
                )
            )
        ):
            edges = npc_social.relations(db, room, pov, before, actor=a)
            changes.extend(
                npc_goals.review(
                    db,
                    room,
                    pov,
                    before,
                    state,
                    edges,
                    start,
                    stop,
                    [],
                    news,
                    adapter,
                    prior,
                    used,
                    focus=a,
                )
            )
        # 单人视图禁止补算时顺带改动邻居、前置人物或未出场的收信人。
        changes.extend(npc_clock.advance(state, solo, {}, start, stop))
        for entry in pov.reviews:
            if entry["actor"] == a and entry.get("life"):
                changes.append(
                    {
                        "actor": a,
                        "time": stop,
                        "kind": "重逢",
                        "method": entry["method"],
                        "text": entry["life"]
                        if a in entry["life"]
                        else a + " · " + entry["life"],
                    }
                )
    changes.sort(key=lambda item: item["time"])
    _summary(state, windows, changes)
    return changes, windows, dirty


def direct(db, room, cfg, r, s, start, actions):
    """直接游戏操作只用规则，绝不因点击、预览或路过触发付费推演。"""
    from . import npc

    contacts = _targets(r, actions)
    if not contacts and start == s["time"]:
        return
    state = s.setdefault("npc_clock", {})
    _begin(state, start, s["time"])
    if not contacts:
        return
    scene = SimpleNamespace(game_rev=True, _gameplay=(r, s))
    cast, place = npc._roster(db, room, scene, cfg, None, "", None)
    pov = npc.Perspective(cfg, 0, cast, place=place)
    changes, _, _ = _advance(state, pov, contacts, db=db, room=room)
    npc_clock._settle_game(r, s, state, changes)
    return changes


def _social(db, room, pov, contacts, state, player, replay, adapter):
    """共同出场才有自主交流的机会。严格缩小发起和接收对象的名单。"""
    if not pov.config.autonomy or pov.private or pov.request:
        return False
    present = {
        a: pov.cast[a]
        for a in contacts
        if a in pov.cast and not pov.cast[a].get("party")
    }
    if len(present) < 2:
        return False
    stop = state["now"]

    def due(name):
        row = state.get("people", {}).get(name, {})
        return (
            stop - _since(state, present[name], row, stop) + row.get("credit", 0)
            >= pov.config.decision_hours * 60
        )

    if not any(due(a) for a in present):
        return False
    scene = replace(pov, cast=present, apart=True, audience="*", clock_slot=1)
    if not npc_social.advance(
        db, room, scene, player, adapter, replay, private_only=pov.config.adaptive
    ):
        return False
    pov.decision = scene.decision
    pov.spent = scene.spent
    return True


def tick(db, room, pov, action, player, replay, adapter):
    """游戏和普通卡在主剧情生成前取得同一份重逢资料。"""
    contacts = pov.contacts.copy()
    if action:
        r, s = core.gameplay(action.scene)
        state = s.setdefault("npc_clock", {})
        start, stop = action.before["time"], s["time"]
        contacts.extend(_targets(r, action.keys))
        news = [e["title"] + " " + e["text"] for e in s["news"][-2:]]
    elif room.game_rev:
        return
    else:
        state = npc_clock._resume(db, room, player.id)
        start = state.get("now", 480)
        elapsed = timeflow.duration(player.content, start)
        if not elapsed and not intent.passive(player.content):
            elapsed = pov.config.scene_minutes
        stop = start + elapsed
        news = [e["text"] for e in state.get("highlights", []) if e["kind"] != "重逢"][
            -2:
        ]
        pov.clock = state
    _begin(state, start, stop)
    from .world_history import History

    pov.world_history = History(
        db,
        room,
        pov,
        stop,
        before=player.id,
        query=player.content,
        rules=r if action else None,
        state=s if action else None,
    )
    if action:
        pov.world_history.rules(r, s, action.before)
        if action.keys and not pov.private:
            pov.world_history.observe(s["log"][-1]["text"], result=True)
    pov.elapsed = stop - start
    if replay is not None:
        pov.replay_stamp = db.scalar(
            select(NpcTurn.stamp).where(
                NpcTurn.session_id == room.id, NpcTurn.player_id == player.id
            )
        )
    if pov.request:
        contacts = [*pov.request[:2]]
    if contacts:
        pov.shared_replay = replay is not None
        for a in dict.fromkeys(contacts):
            if a not in pov.cast:
                continue
            since = _since(state, pov.cast[a], state.get("people", {}).get(a, {}), stop)
            npc_shared.frame(
                db, room, pov, a, since, stop, player.content[:256], player.id
            )
            if a == pov.audience and stop > since:
                npc_shared.candidates(pov, state, a, {})
        if replay:
            for event in replay.get("shared", []):
                npc_shared.restore(pov, event)
    social = _social(db, room, pov, contacts, state, player, replay, adapter)
    changes, windows, dirty = _advance(
        state,
        pov,
        contacts,
        db=db,
        room=room,
        adapter=None if social else adapter,
        before=player.id,
        replay=replay,
        news=news,
    )
    pov.world_history.projects(
        changes, {name: p["place"] for name, p in pov.cast.items()}
    )
    pov.shared_note = npc_shared.prompt(pov)
    if not pov.private and not pov.sealed_context:
        local = pov.world_history.prompt(pov.shared_note)
        if local:
            pov.shared_note += "\n" + local
    if dirty and action:
        action.activity = {"contact": list(dict.fromkeys(contacts))}
    if pov.elapsed or windows:
        pov.clock_summary = state["last"]
        pov.clock_note = (
            state["last"]["text"]
            if windows
            else f"经过{timeflow.span(pov.elapsed)}，{timeflow.at(stop)}。只写当前可见的环境与既有世界事件，不补写未出场人物的生活、对白或新任务。"
        )
        if windows:
            pov.clock_note += "。这是缺席期间的经历，不要再次跳过时间。" + " ".join(
                e["text"][:84] for e in state["highlights"]
            )
        if action:
            action.report = action.report or {}
            action.report["clock"] = state["last"]
            if windows and changes:
                action.report.setdefault("changes", []).append(state["last"]["text"])
    if changes:
        pov.clock_events = changes
        npc_goals.publish(action, changes)
        if action:
            npc_clock._settle_game(
                core.gameplay(action.scene)[0],
                s,
                state,
                [e for e in changes if e["kind"] != "重逢"],
            )
        for name, _ in windows:
            own = [e["text"] for e in changes if e["actor"] == name]
            if own:
                own.sort(
                    key=lambda text: not any(
                        text == row.get("life") for row in pov.reviews
                    )
                )
                detail = (timeflow.at(stop) + " · " + " ".join(own))[:180]
                pov.grants.append(
                    dict(
                        actor=name,
                        kind="经历",
                        status="有效",
                        detail=detail,
                        evidence=detail[:140],
                        speaker="世界时钟",
                        topic=uuid.uuid4().hex,
                    )
                )
    if pov.config.autonomy:
        a = pov.audience
        if a in pov.cast:
            row = state.get("people", {}).get(a, {})
            if row.get("active") or row.get("paused"):
                pov.cast[a]["current_goal"] = npc_goals.current(pov.cast[a], row) + (
                    "（已达成）" if "done" in row else ""
                )
            if row.get("legacy"):
                pov.cast[a]["achieved"] = row["legacy"][-2:]
            pov.social_prompt = npc_social.personal_context(
                db, room, pov, player.id, contacts
            )
        if pov.request:
            npc_social.advance(db, room, pov, player, adapter, replay)
