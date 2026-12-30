"""一轮一个知情视角。先在数据库和历史中筛选，再构造模型输入。"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, insert, select

from app.db.models import NpcTurn as T
from app.db.models import StoryFact as F

from . import state
from . import story_memory as memory
from .game import core, turn, world
from .npc_profiles import Network

if TYPE_CHECKING:
    from .world_history import History

PUBLIC = "*"
SEALED = "-"
PRIVATE = re.compile(
    r"秘密|保密|私下|悄悄|偷偷|单独|耳语|低声|只告诉|只对|只让|仅告诉|不许外传|别告诉|不要告诉|密语|密信|暗号|口令"
)
SECRET = re.compile(
    r"秘密|保密|只告诉|私下告诉|悄悄告诉|耳语|暗号|密语|口令|只对|不可外传"
)
TRANSFER = re.compile(r"转告|转达|传达|透露给|告诉了|告知了|传给|捎给|密信送给|告诉给")
NEGATED = re.compile(
    r"不许|不要|不能|不准|不让|不愿|不允许|拒绝|否认|没|未曾|并未|从未|别|禁止|是否|如果|假如|假设|要是|可能|似乎|猜|听说|据说|询问|我问|打听|知道吗|[吗么呢？?]"
)
PUBLIC_CUE = re.compile(r"我(?:向众人|当众|公开|对所有人)(?:宣布|告诉|喊|说|讲|公开)")
NAME = r"[\w·-]{1,36}"


class Settings(Network):
    model_config = ConfigDict(extra="forbid", strict=True)
    isolate: bool = False
    life: Literal["off", "rules", "ai"] = "off"
    interval: int = Field(3, ge=1, le=20)
    clock: bool = False
    on_contact: bool = True
    adaptive: bool = False
    long_reviews: int = Field(1, ge=1, le=3)
    decision_hours: int = Field(4, ge=1, le=168)
    scene_minutes: int = Field(10, ge=0, le=1440)
    cast: list[str] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def private_decisions(self):
        if self.adaptive:
            self.clock = self.autonomy = True
        if self.autonomy:
            self.isolate = True
        if (self.clock or self.autonomy) and self.life == "off":
            self.life = "rules"
        return self

    @field_validator("cast")
    @classmethod
    def names(cls, cast):
        for line in cast:
            parts = [v.strip() for v in line.split("|")]
            if (
                not re.fullmatch(NAME, parts[0])
                or parts[0] in (memory.PUBLIC, SEALED)
                or len(parts) > 4
                or len(line) > 160
                or re.search(r"[<>\r\n]", line)
            ):
                raise ValueError("人物格式为姓名 | 身份 | 所在地 | 目标，每行最多160字")
        if len({x.split("|")[0].strip() for x in cast}) != len(cast):
            raise ValueError("请给同名人物设置不同称呼")
        return cast


def is_private(text):
    if re.match(
        r"^(?:我|我要|我想)?(?:前往|去|赶往|买入|购买|买|接受|挑战|攻击)", text.strip()
    ) and not re.search("告诉|转告|写信|私下|耳语|说|告知", text):
        return False
    return bool(PRIVATE.search(text))


def settings(session):
    raw = getattr(session, "npc_settings_json", None)
    return Settings.model_validate_json(raw) if raw else Settings()


def _rows(room, before=None):
    return select(T).where(memory._scope(room, before, T)).order_by(T.reply_id.desc())


def log(db, room, limit=16):
    rows = db.scalars(_rows(room).where(T.event_json.is_not(None)).limit(limit))
    result = []
    for r in rows:
        data = json.loads(r.event_json)
        if data.get("events"):
            result.append(
                {
                    "step": r.step,
                    "events": data["events"],
                    "summary": data.get("summary"),
                }
            )
    return result


def overview(db, room):
    config = settings(room)
    from app.db.models import CharacterCard

    card = (
        db.get(CharacterCard, room.character_card_id)
        if room.character_card_id
        else None
    )
    cast, place = _roster(db, room, room, config, card, "", None)
    return Perspective(config, 0, cast, place=place)


def panel(db, room):
    from . import npc_clock, world_history

    pov = overview(db, room)
    config, cast = pov.config, pov.cast
    prev = db.scalar(_rows(room).limit(1))
    return {
        "settings": config.model_dump(),
        "people": list(cast),
        "step": prev.step if prev else 0,
        "focus": prev.audience
        if prev and prev.audience not in (PUBLIC, SEALED)
        else "",
        "log": log(db, room),
        "clock": npc_clock.describe(db, room, pov),
        "world_history": world_history.timeline(db, room) if config.clock else [],
    }


def copy_branch(db, source, twin, mapping):
    if not mapping or not getattr(source, "npc_settings_json", None):
        return
    rows = db.execute(
        select(T.__table__).where(T.session_id == source.id, T.reply_id <= max(mapping))
    )
    batch = []
    for row in rows.mappings():
        if row.player_id in mapping and row.reply_id in mapping:
            batch.append(
                {
                    **dict(row),
                    "session_id": twin.id,
                    "reply_id": mapping[row.reply_id],
                    "player_id": mapping[row.player_id],
                }
            )
    if batch:
        db.execute(insert(T.__table__), batch)
        from . import npc_social

        npc_social.copy_branch(db, source, twin, mapping)


@dataclass
class Perspective:
    config: Settings
    step: int
    cast: dict
    audience: str = PUBLIC
    place: str = ""
    history: list = field(default_factory=list)
    events: list = field(default_factory=list)
    grants: list = field(default_factory=list)
    private: bool = False
    blocked: str = ""
    spent: int = 0
    past: list = field(default_factory=list)
    sealed_context: bool = False
    social_prompt: str = ""
    decision: dict | None = None
    replay_stamp: int | None = None
    experiences: list = field(default_factory=list)
    request: tuple | None = None
    apart: bool = False
    clock: dict | None = None
    elapsed: int = 0
    contacts: list[str] = field(default_factory=list)
    clock_note: str = ""
    clock_events: list = field(default_factory=list)
    clock_summary: dict | None = None
    clock_slot: int = 0
    batch: list | None = None
    reviews: list = field(default_factory=list)
    shared: list = field(default_factory=list)
    shared_frames: dict = field(default_factory=dict)
    shared_note: str = ""
    world_history: History | None = None
    shared_replay: bool = False

    def event_json(self):
        data = {"events": self.clock_events + self.events}
        if self.reviews:
            data["reviews"] = self.reviews
        if self.clock is not None:
            data["clock"] = self.clock
        if self.clock_summary:
            data["summary"] = self.clock_summary
        return (
            core.dump(data)
            if data["events"] or self.clock is not None or self.reviews
            else None
        )

    @property
    def isolate(self):
        return self.config.isolate

    def prompt(self):
        lines = []
        if self.isolate:
            if self.audience not in (PUBLIC, SEALED):
                lines.append(
                    "本次对话视角："
                    + self.audience
                    + "。只扮演该人物；旁人没有听到这段对话。其他人物知道的事不能当作自己的记忆。"
                )
            else:
                lines.append(
                    "本轮只使用公开信息。没有亲历或明确传话记录时，人物不知道别人的私事。"
                )
            if self.private:
                lines.append(
                    "这次是私下交流。不得自行安排偷听、转告，不得把谈话内容写入公开的 world、任务、状态、日志或行动建议。"
                )
        if self.clock_note:
            lines.append(
                "世界时间与公开变化："
                + self.clock_note
                + "。按当前时间续写，只通过在场者能获知的迹象展现变化。"
            )
        if self.social_prompt:
            lines.append(self.social_prompt)
        if self.request:
            lines.append(
                "玩家只提出了传话请求。对方可能拒绝、隐瞒、敷衍或欺骗，不能替对方确认信件内容。"
            )
        elif self.blocked:
            lines.append("本轮未转告。" + self.blocked)
        if self.events:
            lines.append(
                "本轮世界实际发生的事："
                + core.dump(
                    self.events
                    if not self.config.clock
                    else [
                        e["text"][:68] + e.get("detail", "")[:45]
                        for e in self.events[:2]
                    ]
                )
                + "。保持当事人的知情范围，合适时让玩家从结果、信件或当事人口中得知。"
            )
        if self.past and not self.clock_note:
            lines.append("近期各地动态：" + core.dump(self.past[:3]))
        return "\n【人物与世界】" + "\n".join(lines) + "\n" if lines else ""

    def projected_state(self, scene):
        if not self.isolate:
            return state.render_for_prompt(scene)
        safe = {}
        if getattr(scene, "game_rev", None):
            rules, s = core.gameplay(scene)
            safe = turn.fields(rules, s)
        current = state.load_state(scene)
        if not current:
            return ""
        # 线索、人情、自定义笔记可能是上一位角色的私语，不能透传给另一人。
        proxy = SimpleNamespace(
            state_json=core.dump({k: v for k, v in safe.items() if k in current}),
            state_schema_json=scene.state_schema_json,
        )
        return state.render_for_prompt(proxy)

    def merge(self, result):
        result = result or memory.Extraction()
        if self.isolate:
            permitted = memory.PUBLIC if self.audience == PUBLIC else self.audience
            result.events = [e for e in result.events if e["actor"] == permitted]
        result.events.extend(self.grants)
        result.spent += self.spent
        return result


def _roster(db, room, scene, config, card, query, before):
    names = {}
    place = ""
    for line in config.cast:
        name, role, home, goal = ([v.strip() for v in line.split("|")] + [""] * 3)[:4]
        names[name] = dict(role=role, place=home, goal=goal)
    game_names = set()
    if getattr(scene, "game_rev", None):
        rules, s = core.gameplay(scene)
        game_names = {p.name for p in rules.people.values()}
        place = world.location_name(rules, s["location"])
        positions = world.positions(rules, s)
        for key, p in rules.people.items():
            if (
                positions[key] not in s["known"]
                or not 0 < len(p.name) <= 48
                or p.name in {PUBLIC, SEALED, memory.PUBLIC}
            ):
                continue
            names[p.name] = dict(
                role=p.role,
                place=world.location_name(rules, positions[key]),
                goal=p.goal,
                key=key,
                **(
                    {"born": s["_npc_born"][key]}
                    if key in s.get("_npc_born", {})
                    else {}
                ),
                party=key in s["party"],
                ties={
                    rules.people[other].name: reason
                    for other, reason in p.ties.items()
                    if other in rules.people
                },
                bond=s["bonds"].get(key, 0),
                personality=p.personality,
                interests=p.interests,
            )
    elif card and not names and not config.profiles and len(card.name) <= 48:
        names[card.name] = dict(role="角色", place="", goal="")
    for profile in config.profiles:
        name = profile.name
        if name in game_names and name not in names:
            continue
        info = names.setdefault(
            name, dict(role=profile.role, place=profile.place, goal=profile.goal)
        )
        info["role"] = info["role"] or profile.role
        info["goal"] = profile.goal or info["goal"]
        info["profile"] = profile
    if config.autonomy:
        for link in config.links:
            for name in (link.actor, link.other):
                if name not in game_names:
                    names.setdefault(name, dict(role="", place="", goal=""))
    # 普通卡上先前记住的人也可以再次点名。只取称呼，不取其他人的私密正文。
    if query:
        known = (
            select(F.actor)
            .where(
                memory._scope(room, before),
                func.instr(query, F.actor) > 0,
                F.actor != memory.PUBLIC,
            )
            .distinct()
            .limit(24)
        )
        for name in db.scalars(known):
            names.setdefault(name, dict(role="旧识", place="", goal=""))
    found = re.search(
        r"(?:只告诉|私下告诉|悄悄告诉|单独告诉|只对)(?:了)?([\w·-]{1,16}?)(?:一个秘密|一件事|这个秘密|我的秘密|说|，|：|[「“])",
        query,
    )
    if found and not any(name in found[1] for name in names):
        names[found[1]] = dict(role="角色", place=place, goal="")
    return names, place


def _actors(text, cast):
    if not cast:
        return []
    pattern = "|".join(re.escape(n) for n in sorted(cast, key=len, reverse=True) if n)
    return list(dict.fromkeys(re.findall(pattern, text)))


def _address(query, cast, named):
    if not named:
        return None
    # “向白蓑打听檀七的事”只让白蓑回答，提到檀七没有授权读取她的记忆。
    for match in re.finditer(
        r"(?:只告诉|告诉|交谈\s*·|问问|我问|去找|我找|我向|我跟|我对|只对|私下对|我和|与|拜访|遇见|见到|转向|询问|请教)\s*了?\s*",
        query,
    ):
        for name in sorted(named, key=len, reverse=True):
            if query.startswith(name, match.end()):
                return name
    return named[0]


def _entry(actor, kind, detail, quote, *, via=None):
    return dict(
        actor=actor,
        kind=kind,
        status="有效",
        detail=detail[:180],
        evidence=quote[:140],
        speaker="转告" if via else "玩家",
        learned_from=via,
        topic=uuid.uuid4().hex,
    )


def _secret_text(text, actor):
    # “不要告诉某人”是发送时的知情限制，不能成为后来写信时的信件内容。
    parts = re.split(r"秘密[，,：:是]|私密[，,：:]|[：:「“]", text, maxsplit=1)
    body = parts[-1].strip("“”「」 ")
    if len(parts) == 1:
        body = re.sub(
            r"^.*?(?:只告诉|私下告诉|悄悄告诉|只对)了?"
            + re.escape(actor)
            + r"(?:说)?[，, ]*",
            "",
            body,
        )
    body = re.split(
        r"[，,。！!；;]\s*(?:你|这件事|请|现在|暂时|务必|先|千万|绝对)*(?:不要|别让|别告诉|不许|不得|不能让|请保密|别外传|不准|切勿)",
        body,
        maxsplit=1,
    )[0]
    return body.strip("。！! ") or text


def _share(db, room, pov, text, named, before):
    if (
        len(named) != 2
        or not TRANSFER.search(text)
        or not re.search("秘密|私密|暗号|密信|口令", text)
    ):
        return False
    a, b = named
    tail = text[text.index(a) + len(a) :]
    evt = TRANSFER.search(tail)
    if not evt or b not in tail[evt.end() :] or NEGATED.search(text):
        return False
    if not re.search(
        "转告了|告诉了|转达了|告知了|已(?:经)?|我(?:委托|请|让|允许|授权)|^请|^让", text
    ):
        return False
    pov.audience = SEALED
    pov.private = True
    if not re.search("写信|寄信|来信|密信|传书|传讯|电话|电报|捎信|送信", text):
        at = pov.cast[a]["place"]
        if at and pov.cast[b]["place"] != at:
            pov.blocked = "两人不在同一地点，可委托写信转告。"
            return True
    lookup = memory._latest(room, before).where(F.actor == a, F.kind == "私密")
    number = re.search(r"[#＃](\d{1,18})", text)
    if number:
        lookup = lookup.where(F.id == int(number[1]))
    rows = list(db.scalars(lookup.limit(2)))
    if len(rows) != 1:
        pov.blocked = "发送者没有对应秘密，或有多条秘密需要指定编号。"
        return True
    source = rows[0]
    if pov.config.autonomy:
        # 玩家可以提出请求，但无法替人物决定。
        pov.request = (a, b, source.topic)
        return True
    pov.grants.append(
        {
            **_entry(b, "私密", source.detail, text, via=a),
            "origin": source.origin or source.topic,
        }
    )
    pov.events.append(
        {"kind": "传话", "actor": a, "other": b, "text": f"{a}已向{b}单独转告。"}
    )
    return True


def prepare(db, room, scene, card, history, config):
    if room.kind == "chat" or not (config.isolate or config.life != "off"):
        return None
    last = history[-1] if history and history[-1].role == "user" else None
    text = last.content if last else ""
    before = last.id if last else None
    cast, place = _roster(db, room, scene, config, card, text, before)
    if config.adaptive and not (config.clock and config.on_contact):
        from . import npc_clock, npc_goals

        state = (
            core.gameplay(scene)[1].get("npc_clock", {})
            if room.game_rev
            else npc_clock._resume(db, room, before)
        )
        for name, person in cast.items():
            row = state.get("people", {}).get(name, {})
            if row.get("active") or row.get("paused"):
                person["current_goal"] = npc_goals.current(person, row)
                if "done" in row:
                    person["current_goal"] += "（已达成，考虑下一目标）"
            if row.get("legacy"):
                person["achieved"] = row["legacy"][-2:]
    prev = db.scalar(_rows(room, before).limit(1))
    pov = Perspective(
        config, (prev.step if prev else 0) + 1, cast, place=place, history=history
    )
    if config.life != "off" and not (config.clock and config.on_contact):
        for row in db.scalars(
            _rows(room, before).where(T.event_json.is_not(None)).limit(8)
        ):
            pov.past.extend(
                {k: v for k, v in e.items() if k != "progress"}
                for e in json.loads(row.event_json)["events"]
                if e["kind"] != "传话"
            )
    names = _actors(text, cast)
    scoped = config.clock and config.on_contact
    if scoped:
        from . import npc_presence

        pov.contacts = npc_presence.mentioned(text, cast, names, place, prev, history)
    if not config.isolate:
        pov.audience = _address(text, cast, names) or PUBLIC
        return pov
    pov.private = is_private(text)
    public = PUBLIC_CUE.search(text) and not pov.private
    if config.clock and not pov.private and not names:
        from .game import timeflow

        public = public or bool(timeflow.duration(text, 480))
    if not public and not _share(db, room, pov, text, names, before):
        addressed = _address(text, cast, pov.contacts if scoped else names)
        locals_ = [n for n, v in cast.items() if place and v["place"] == place]
        if addressed:
            pov.audience = addressed
        elif scoped:
            pov.audience = PUBLIC
        elif re.search("前往|抵达|走到|赶往|回到|我去|返回|拜访", text):
            pov.audience = locals_[0] if len(locals_) == 1 else PUBLIC
        elif (
            prev
            and prev.audience not in (SEALED, PUBLIC)
            and not re.search(
                "离开|告别|独自|转身走|分头行动|各自散去|独处|各忙各的", text
            )
        ):
            pov.audience = prev.audience
        elif len(locals_) == 1 and re.search(
            "跟前|在场|对话|同她|向她|问他|问她", text
        ):
            pov.audience = locals_[0]
        elif not place and len(cast) == 1:
            pov.audience = next(iter(cast))
        if pov.private and pov.audience == PUBLIC:
            pov.audience = SEALED
        if (
            pov.audience not in (SEALED, PUBLIC)
            and (SECRET.search(text) or re.search("私下|单独", text))
            and re.search(
                r"告诉|耳语|我只对|悄悄说|私下说|保密|别告诉|不要告诉|私下.{0,16}说|单独.{0,16}说|秘密[：:]",
                text,
            )
            and not re.search(
                "如果|假如|假设|没有告诉|没告诉|不告诉|别问|告诉过吗|是否|我问|我听说|[?？]",
                text,
            )
        ):
            pov.grants.append(
                _entry(pov.audience, "私密", _secret_text(text, pov.audience), text)
            )
    permitted = [PUBLIC]
    if pov.audience not in (PUBLIC, SEALED):
        permitted.append(pov.audience)
    # 未标注的旧对话和中断回复默认不给角色。原文仍留在玩家自己的窗口。
    selected = (
        _rows(room, before)
        .where(T.audience.in_(permitted))
        .with_only_columns(T.player_id, T.reply_id)
        .limit(160)
    )
    visible = {v for pair in db.execute(selected) for v in pair}
    pov.history = [
        m
        for m in history
        if m is last or m.id in visible or (m is history[0] and m.role == "assistant")
    ]
    pov.sealed_context = pov.private
    if config.autonomy:
        from . import npc_social

        pov.apart = bool(re.search("独自|分头行动|各自散去|独处|各忙各的", text))
        if not scoped:
            pov.social_prompt = npc_social.personal_context(
                db, room, pov, before, names
            )
    return pov
