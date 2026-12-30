"""游戏对外只接受声明过的操作。写操作共享会话占位，提交时再比较版本。"""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from app.core.exceptions import BadRequestError, ConflictError
from app.db.models import NarrativeSession
from app.narrative import sessions
from . import core, world, director, planner, archive


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal[
        "act", "save", "load", "plan", "describe", "mark", "route", "track", "queue"
    ]
    preference: Literal["fast", "cheap"] = "fast"
    steps: list[str] = Field(default_factory=list, max_length=5)
    text: str = Field(default="", max_length=500)
    name: str = Field(default="", max_length=24)
    ai: bool = False
    rev: str = Field(min_length=32, max_length=32)
    action: str = Field(default="", max_length=160)
    slot: Literal["1", "2", "3", "4", "5", "quick", "auto"] = "quick"
    title: str = Field(default="", max_length=36)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    game: dict
    steps: list[str] = Field(default_factory=list, max_length=5)


def check_opening(payload: Draft):
    """始终从作者草稿起步，测试不会写存档、访问素材或调用模型。"""
    from .rules import parse

    r = parse(payload.game)
    s = core.initial(r)
    outcomes = []
    check = None
    for index, key in enumerate(payload.steps):
        info = core.perform(r, s, key, preview=True, last=False, menu_only=True)
        if info["check"]:
            if index != len(payload.steps) - 1:
                raise BadRequestError("检定只能放在最后一步")
            check = info["check"]
        outcomes.append(
            {
                "label": info["label"],
                "result": s["text"] if not info["check"] else "待检定",
            }
        )
    values = core.facts(s, r)
    choices = [
        {"id": k, "label": x["label"], "group": x["group"], "disabled": x["disabled"]}
        for k, _, x in core.options(r, s, values=values)
        if not x["hidden"]
    ]
    return {
        "title": r.title,
        "location": world.location_name(r, s["location"]),
        "minutes": s["time"] - r.minute,
        "stats": {m.label: s["stats"][k] for k, m in r.stats.items()},
        "steps": outcomes,
        "check": check,
        "choices": [] if check or len(payload.steps) >= 5 else choices,
        "warning": "当前没有可用的菜单行动，请检查条件和消耗。"
        if not check and not any(not x["disabled"] for x in choices)
        else "",
    }


def unpack(session, *, with_slots=True):
    if not session.game_rev:
        raise BadRequestError("该会话没有启用游戏模式")
    return (
        *core.gameplay(session),
        json.loads(session.game_slots_json or "{}") if with_slots else {},
    )


def _story_art(r, interface):
    """只下发资源名，和规则面板共用一份素材。未发现的地点在客户端按剧情解锁。"""
    start = r.scenes.get(r.start) or r.scenes.get("default")
    return {
        "entry": r.dialogue_entry,
        "open_world": r.open_world,
        "currency": r.currency,
        "cover": start.background if start else None,
        "music": start.music if start else None,
        "places": [
            {
                "id": k,
                "name": p.name,
                "info": p.terrain,
                "x": p.x,
                "y": p.y,
                "hidden": p.hidden and k not in interface["map"],
                "image": r.scenes[k].background if k in r.scenes else None,
                "night": r.scenes[k].night if k in r.scenes else None,
            }
            for k, p in r.places.items()
        ],
        "people": [
            {
                "name": p.name,
                "info": p.role,
                "image": p.portrait,
                **(
                    {"where": interface["people"][k]["where"]}
                    if r.open_world and k in interface["people"]
                    else {}
                ),
                "hidden": k not in interface["people"]
                and p.home in r.places
                and r.places[p.home].hidden,
            }
            for k, p in r.people.items()
        ],
    }


def view(session, *, resources=True, loaded=None):
    r, s, slots = loaded or unpack(session)
    scene = r.scenes.get(s["location"])
    if scene is None:
        scene = r.scenes.get("default")
    values = core.facts(s, r)
    interface = world.presentation(r, s, values)
    if r.places and (r.landmarks or getattr(session,"npc_settings_json",None)):
        from sqlalchemy.orm import object_session
        from .. import world_history

        db=object_session(session) if hasattr(session,"_sa_instance_state") else None
        interface["local_history"]=world_history.local(db,session,r,s)
    art = scene.model_dump() if scene else {}
    if scene and scene.people:
        faces = [
            interface["people"][k]["portrait"]
            for k in scene.people
            if values["npc." + k] == s["location"]
        ]
        art["cast"] = (scene.cast + [p for p in faces if p])[:5]
    return {
        "rev": session.game_rev,
        "title": r.title or session.title,
        "theme": r.theme.model_dump(),
        "meters": {k: m.model_dump() for k, m in r.stats.items()},
        "hud": r.hud or list(r.stats)[:5],
        "state": archive.public_state(s),
        "facts": values,
        "world": interface,
        "scene": art,
        **({"story": _story_art(r, interface)} if r.dialogue_entry else {}),
        "actions": [info for _, _, info in core.options(r, s, values=values)],
        "slots": {
            k: {f: snap[f] for f in ("title", "time", "turn", "location", "saved")}
            for k, snap in slots.items()
        },
        **({"assets": dict(r.assets)} if resources else {}),
    }


def snapshot(s, title, story=None):
    return {
        "title": title,
        "time": s["time"],
        "turn": s["turn"],
        "location": s["location"],
        "saved": sessions.now().isoformat(timespec="seconds"),
        "data": s,
        **({"story": json.loads(story)} if story else {}),
    }


def command(db, session, cmd):
    if cmd.rev != session.game_rev:
        raise ConflictError("本局进度已改变，请刷新后再操作")
    if session.status != "active":
        raise BadRequestError("请先恢复已归档的会话")
    if not session.game_rev:
        raise BadRequestError("该会话没有启用游戏模式")
    r, s, store = archive.load(
        session, db=db, query=cmd.text, actions=[cmd.action, *cmd.steps]
    )
    slots = (
        json.loads(session.game_slots_json or "{}")
        if cmd.op not in {"plan", "queue", "route"}
        else {}
    )
    previous = json.loads(session.game_json)
    if cmd.op == "plan":
        return {"proposal": director.proposal(db, session, r, s, cmd)}
    if cmd.op == "route":
        return {"proposal": planner.plan_route(r, s, cmd.action, cmd.preference)}
    if cmd.op == "queue":
        return {"proposal": director.queue(r, s, cmd.steps, cmd.name)}
    story = session.state_json if r.open_world else None
    if cmd.op == "track":
        planner.track_quest(r, s, cmd.action)
    elif cmd.op == "mark":
        if cmd.action not in s["known"]:
            raise BadRequestError("只能标注已发现的地点")
        if cmd.text.strip():
            s["marks"][cmd.action] = cmd.text.strip()[:60]
        else:
            s["marks"].pop(cmd.action, None)
    elif cmd.op == "describe":
        director.describe(db, session, r, s)
    elif cmd.op == "save":
        if cmd.slot == "auto":
            raise BadRequestError("自动存档由系统管理")
        previous = store.store(s) if store else s
        slots[cmd.slot] = snapshot(
            previous,
            cmd.title.strip()
            or ("快速存档" if cmd.slot == "quick" else "存档 " + cmd.slot),
            story,
        )
    elif cmd.op == "load":
        if cmd.slot not in slots:
            raise BadRequestError("这个存档位还是空的")
        r, s, store = archive.load(
            session, db=db, state=json.loads(core.dump(slots[cmd.slot]["data"]))
        )
        if r.open_world and "story" in slots[cmd.slot]:
            session.state_json = core.dump(slots[cmd.slot]["story"])
        slots["auto"] = snapshot(previous, "读档前", story)
    else:
        slots["auto"] = snapshot(previous, "上一步", story)
        director.sequence(r, s, cmd.steps or [cmd.action], name=cmd.name.strip())
        from .. import npc_clock

        projects = npc_clock.direct(db, session, r, s, previous["time"], cmd.steps or [cmd.action])
        if getattr(session,"npc_settings_json",None):
            from .. import world_history

            world_history.direct(db, session, r, s, previous, projects)
        if cmd.text.strip():
            s["log"][-1]["intent"] = cmd.text.strip()
    compact = previous if cmd.op == "save" else (store.store(s) if store else s)
    if "world_ref" in compact:
        s["world_ref"] = compact["world_ref"]
    play = core.dump(compact)
    while len(s["log"]) > 5 and len(play.encode()) > 250000:
        compact["log"] = s["log"] = s["log"][5:]
        play = core.dump(compact)
    if len(play.encode()) > 400000:
        raise BadRequestError("游戏进度超出容量，请缩短变量或事件内容")
    # 使用同一份已校验进度生成返回值。若渲染失败，不提前提交交易。
    response = view(session, resources=False, loaded=(r, s, slots))
    response["rev"] = core.token()
    changes = {"game_rev": response["rev"], "last_active_at": sessions.now()}
    if cmd.op != "save" or play != session.game_json:
        changes["game_json"] = play
    if r.dialogue_entry and cmd.op in {"load", "act"}:
        from .turn import sync

        sync(session, r, s, reset_choices=True)
        changes["state_json"] = session.state_json
    if cmd.op in {"save", "load", "act"}:
        changes["game_slots_json"] = core.dump(slots)
    result = db.execute(
        update(NarrativeSession)
        .where(NarrativeSession.id == session.id, NarrativeSession.game_rev == cmd.rev)
        .values(**changes)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("本局进度已改变，请刷新后再操作")
    db.commit()
    db.expire(session)
    return response
