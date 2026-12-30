"""按游戏发生时间查询本条世界线。只有局部物理结果能跨越人物视角。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from types import SimpleNamespace

from sqlalchemy import and_, func, insert, or_, select, tuple_

from app.db.models import WorldChange as W

from . import story_memory, world_evidence
from .context_manager import estimate_tokens
from .game import core, timeflow


@dataclass(frozen=True)
class Change:
    minute: int
    site: str
    subject: str
    status: str
    source: str
    origin: str | None = None

    @property
    def key(self):
        return self.site, self.subject

    def brief(self):
        return [
            timeflow.at(self.minute),
            self.site,
            self.subject,
            self.status,
            self.source,
        ]

    def public(self):
        return dict(
            date=timeflow.at(self.minute),
            site=self.site,
            name=self.subject,
            state=self.status,
            source=self.source,
        )


def _change(row):
    return Change(row.minute, row.site, row.subject, row.status, row.source, row.origin)


def _scope(room, before=None, state=None):
    if state is not None:
        room = SimpleNamespace(
            id=room.id,
            game_rev=True,
            game_json=core.dump({"story_path": state.get("story_path", [])}),
        )
    scope = story_memory._scope(room, model=W)
    if before:
        scope = and_(scope, or_(W.reply_id.is_(None), W.reply_id < before))
    return scope


def _latest(db, scope, limit, query=""):
    # 先按对象选取当前版本，再按问题排序，防止曾经的状态覆盖新状态。
    rank = func.row_number().over(
        partition_by=(W.site, W.subject), order_by=(W.minute.desc(), W.id.desc())
    )
    # 到访是对展示内容的确认，不改变设施的实际变更日期。
    versions = (
        select(W.id, rank.label("pos")).where(scope, W.source != "到访").subquery()
    )
    stmt = select(W).join(versions, W.id == versions.c.id).where(versions.c.pos == 1)
    if query:
        stmt = stmt.order_by(
            (func.instr(query, W.subject) > 0).desc(),
            (func.instr(query, W.site) > 0).desc(),
        )
    return [
        _change(r)
        for r in db.scalars(stmt.order_by(W.minute.desc(), W.id.desc()).limit(limit))
    ]


def bind(db, room, rules, state):
    """只把作者显式绑定的状态交给条件系统。不改动共享的卡片模板。"""
    keys = {(rules.places[v.place].name, v.name): k for k, v in rules.landmarks.items()}
    scope = and_(
        _scope(room, state=state),
        W.minute <= state["time"],
        tuple_(W.site, W.subject).in_(list(keys)),
    )
    view = rules.model_copy()
    view._site_values = {
        keys[c.key]: (c.minute, c.status)
        for c in _latest(db, scope, len(keys))
        if c.key in keys
    }
    return view


def _local(db, room, rules, state):
    if (
        not db
        or not rules.places
        or not (rules.landmarks or getattr(room, "npc_settings_json", None))
    ):
        return []
    site = rules.places[state["location"]].name
    active = {}
    if state.get("story_path"):
        for c in _latest(
            db,
            and_(_scope(room, state=state), W.site == site, W.minute <= state["time"]),
            12,
        ):
            active[c.subject] = c
    for k, marker in rules.landmarks.items():
        if marker.place == state["location"]:
            minute, status = state.get("landmarks", {}).get(
                k, [rules.minute, marker.initial]
            )
            if marker.name not in active or minute >= active[marker.name].minute:
                active[marker.name] = Change(minute, site, marker.name, status, "规则")
    return sorted(active.values(), key=lambda c: -c.minute)[:12]


def local(db, room, rules, state):
    return [c.public() for c in _local(db, room, rules, state)]


def timeline(db, room):
    rows = db.scalars(
        select(W).where(_scope(room)).order_by(W.minute.desc(), W.id.desc()).limit(20)
    )
    return [_change(row).public() for row in rows]


def copy_branch(db, source, twin, mapping):
    # 现场直接操作没有对应消息，由新线的存档路径限定可见性。
    rows = db.execute(
        select(W.__table__).where(
            W.session_id == source.id,
            or_(W.reply_id.is_(None), W.reply_id <= max(mapping)),
        )
    ).mappings()
    batch = []
    for row in rows:
        if row.reply_id is not None and row.reply_id not in mapping:
            continue
        data = dict(row)
        data.pop("id")
        batch.append(
            {**data, "session_id": twin.id, "reply_id": mapping.get(row.reply_id)}
        )
        if len(batch) == 500:
            db.execute(insert(W.__table__), batch)
            batch = []
    if batch:
        db.execute(insert(W.__table__), batch)


def direct(db, room, rules, state, previous, projects=()):
    """面板只记录实际执行的行动。预览、读档与查看地图均不产生历史。"""
    import time
    from . import npc

    cfg = npc.settings(room)
    if not (cfg.clock and cfg.on_contact) or not rules.places:
        return
    here = rules.places[state["location"]].name
    pov = npc.Perspective(cfg, 0, {}, place=here)
    history = History(db, room, pov, state["time"], rules=rules, state=state)
    history.rules(rules, state, previous)
    history.projects(
        projects or (),
        {
            v.name: rules.places[v.home].name
            for v in rules.people.values()
            if v.home in rules.places
        },
    )
    for entry in state["log"][-5:]:
        if entry["turn"] > previous["turn"] and entry["time"] == state["time"]:
            history.observe(entry["text"], result=True)
    if history.pending:
        newest = story_memory.newest_stamp(db, room)
        stamp = max(time.time_ns(), newest + 1)
        history.save(db, room, None, stamp)
        story_memory.extend_path(state, newest, {stamp})


def _budget(records, maximum, limit):
    selected = []
    seen = set()
    for change in records:
        if change in seen:
            continue
        seen.add(change)
        item = change.brief()
        if estimate_tokens(core.dump([*selected, item])) <= maximum:
            selected.append(item)
            if len(selected) == limit:
                break
    return selected


class History:
    """仅存活一轮。待提交变化与本局数据库一起校验，主回复失败时两者都不提交。"""

    def __init__(
        self, db, room, pov, now, *, before=None, query="", rules=None, state=None
    ):
        self.db = db
        self.room = room
        self.scope = and_(_scope(room, before, state), W.minute <= now)
        self.now = now
        self.here = pov.place
        self.actors = tuple(pov.cast)
        self.query = query[:256]
        self.places = {p["place"] for p in pov.cast.values() if p.get("place")}
        self.initial = {}
        self.pending = []
        self.warnings = []
        self.constraints = {}
        if rules:
            self.places.update(
                rules.places[k].name for k in state["known"] if k in rules.places
            )
            for key, m in rules.landmarks.items():
                site = rules.places[m.place].name
                self.initial[site, m.name] = Change(
                    rules.minute, site, m.name, m.initial, "初始"
                )
        if self.here:
            self.places.add(self.here)
        self.places = sorted(self.places, key=len, reverse=True)

    def save(self, db, room, reply_id, stamp):
        if self.pending:
            db.execute(
                insert(W.__table__),
                [
                    dict(
                        session_id=room.id, reply_id=reply_id, stamp=stamp, **asdict(c)
                    )
                    for c in self.pending
                ],
            )

    def _neighbors(self, c):
        base = select(W).where(self.scope, W.site == c.site, W.subject == c.subject)
        prior = self.db.scalar(
            base.where(W.minute <= c.minute)
            .order_by(W.minute.desc(), W.id.desc())
            .limit(1)
        )
        earlier = _change(prior) if prior else self.initial.get(c.key)
        later = None
        if c.minute < self.now:
            row = self.db.scalar(
                base.where(W.minute > c.minute).order_by(W.minute, W.id).limit(1)
            )
            if row:
                later = _change(row)
        for other in self.pending:
            if other.key != c.key:
                continue
            if other.minute <= c.minute:
                if not earlier or earlier.minute <= other.minute:
                    earlier = other
            elif not later or other.minute < later.minute:
                later = other
        return earlier, later

    def conflict(self, c, earlier, later):
        if c.source == "规则":
            return None
        if (
            earlier
            and earlier.status != c.status
            and (
                c.source == "目击"
                or earlier.minute == c.minute
                and (
                    c.source == "旧事"
                    or earlier.source == "规则"
                    or earlier in self.pending
                )
            )
        ):
            return earlier
        if later and later.source in ("到访", "目击") and later.status != c.status:
            return later
        return None

    def admit(self, c):
        """目击只约束状态，明确的后续变化才允许状态不同。禁止为填补空白编造第二次变化。"""
        if not 0 <= c.minute <= self.now:
            return False
        earlier, later = self._neighbors(c)
        conflict = self.conflict(c, earlier, later)
        if conflict:
            self.constraints[c.key] = conflict
            self.warnings.append(
                f"{c.site}的{c.subject}在{timeflow.at(conflict.minute)}有记录「{conflict.status}」，未采纳冲突描述。"
            )
            return False
        if earlier and earlier.status == c.status:
            if earlier.minute == c.minute or c.source not in ("规则", "目击"):
                return True
        self.pending.append(c)
        return True

    def past(self, text, when, *, origin=None, hint=None, home="", source="旧事"):
        """私有生活摘要只能投影出有证据的公开变化。模糊的抢修、准备工作不等于完工。"""
        fields = world_evidence.extract(
            text, self.places, home, hint=hint, objects=self.initial
        )
        if not fields or not fields[3]:
            return hint is None
        if any(actor in fields[0] or actor in fields[1] for actor in self.actors):
            return False
        return self.admit(Change(when, *fields[:3], source, origin))

    def projects(self, changes, homes):
        for e in changes:
            if e["kind"] not in ("建成", "完成", "达成"):
                continue
            home = e.get("at") or homes.get(e["actor"], "")
            # 阶段标题常用动词原形。只有时钟给出完工时间，才允许把标题解析为已完成。
            text = re.sub(
                r"(修复|修建|修缮|建造|重建)(?!了|完|成)", "修好了", e["text"]
            )
            hint = None
            if e["kind"] == "建成" and home and e.get("place"):
                hint = {"at": home, "name": e["place"], "state": "完好"}
            if not self.past(text, e["time"], home=home, hint=hint, source="完工"):
                e["kind"] = "进展"
                e["text"] = e["actor"] + "完成了原定工作，现场仍以已确认的状态为准。"

    def rules(self, r, s, previous):
        if s["location"] != previous["location"] and r.places:
            # 在本轮补算之前固定抵达时看到的状态，不能事后用新故事覆盖已显示过的地图。
            for visible in _local(self.db, self.room, r, s):
                if visible.minute < self.now and not any(
                    c.site == visible.site and c.subject == visible.subject
                    for c in self.pending
                ):
                    self.pending.append(
                        Change(
                            self.now,
                            visible.site,
                            visible.subject,
                            visible.status,
                            "到访",
                            visible.origin,
                        )
                    )
        for key, value in s.get("landmarks", {}).items():
            if previous.get("landmarks", {}).get(key) == value:
                continue
            m = r.landmarks[key]
            site = r.places[m.place].name
            self.admit(Change(value[0], site, m.name, value[1], "规则"))

    def observe(self, content, *, result=False):
        from .npc_shared import _DATE

        # 不读取玩家的自由输入、引用对白、建议、传闻或回忆来更改当前世界。
        clean = re.sub(r"「[^」]*」|“[^”]*”|『[^』]*』|\"[^\"]*\"", "", content[:3600])
        count = 0
        for sentence in re.split(r"(?<=[。！？!?；;\n])", clean)[:32]:
            if _DATE.search(sentence) or re.search(
                "说[道：:]|自言自语|记得|听说|传来消息|那年|当时|那天|当年", sentence
            ):
                continue
            fields = world_evidence.extract(
                sentence, self.places, self.here, objects=self.initial
            )
            if not fields:
                continue
            place, name, status, active = fields
            if any(actor in place or actor in name for actor in self.actors):
                continue
            if self.here and place != self.here:
                continue
            historical = re.search(
                "已经|早已|依然|仍|早就|看见|看到|发现|映入眼帘|眼前|可见|不知何时",
                sentence,
            )
            changed = active and (result or not historical)
            if self.admit(
                Change(self.now, place, name, status, "变化" if changed else "目击")
            ):
                count += 1
            if count >= 4:
                break

    def _context(self, query, sites):
        criteria = [W.site.in_(sites)] if sites else []
        if query:
            criteria.append(func.instr(query, W.site) > 0)
        if not criteria:
            return []
        relevant = and_(self.scope, or_(*criteria))
        picked = _latest(self.db, relevant, 8, query)
        for change in [*self.initial.values(), *self.pending]:
            if change.site not in sites and change.site not in query:
                continue
            old = next((x for x in picked if x.key == change.key), None)
            if old and old.minute > change.minute:
                continue
            if old:
                picked.remove(old)
            picked.append(change)
        picked.sort(
            key=lambda x: (x.subject in query, x.site in query, x.minute), reverse=True
        )
        return picked

    def for_person(self, pov, actor):
        person = pov.cast[actor]
        profile = person.get("profile")
        query = " ".join(
            (
                self.query,
                person.get("goal", ""),
                getattr(profile, "personality", ""),
                getattr(profile, "interests", ""),
            )
        )
        sites = {p for p in (self.here, person.get("place")) if p}
        scope = pov.shared_frames[actor]
        for e in scope["facts"][:3]:
            query += " " + e["text"]
        picks = self._context(query, sites)
        # 只列与补算窗口有关的少量前后节点，离场期间的目击是不可跨越的证据。
        if picks:
            keys = [e.key for e in picks[:3]]
            versions = self.db.scalars(
                select(W)
                .where(
                    self.scope,
                    W.minute >= scope["from"],
                    tuple_(W.site, W.subject).in_(keys),
                )
                .order_by(W.source.in_(("目击", "到访")).desc(), W.minute.desc())
                .limit(5)
            )
            picks[1:1] = [_change(e) for e in versions]
        if len(picks) < 4:
            # 问题未指明地点时，也让补算知道离场期间最近的目击。不给出目击者身份。
            seen = self.db.scalars(
                select(W)
                .where(
                    self.scope,
                    W.minute >= scope["from"],
                    W.source.in_(("目击", "到访")),
                )
                .order_by(W.minute.desc(), W.id.desc())
                .limit(3)
            )
            picks.extend(_change(c) for c in seen)
        return _budget(picks, 150, 4)

    def align(self, profile):
        """人物设定中夹带的有日期的旧事也需对时，不更改作者原文。"""
        from .npc_shared import _DATE

        for field in ("性格", "目标", "利益"):
            kept = []
            for clause in re.split(r"(?<=[。；;])", profile[field]):
                date = _DATE.search(clause)
                if date:
                    offset = timeflow.number(date["n"]) * timeflow.UNITS[date["u"]]
                    fields = world_evidence.extract(
                        clause, self.places, objects=self.initial
                    )
                    if fields and fields[3] and 0 < offset <= self.now:
                        c = Change(self.now - offset, *fields[:3], "旧事")
                        witness = self.conflict(c, *self._neighbors(c))
                        if witness:
                            self.constraints[c.key] = witness
                            continue
                if any(
                    site in clause and subject in clause
                    for site, subject in self.constraints
                ):
                    continue
                kept.append(clause)
            profile[field] = "".join(kept)
        return profile

    def prompt(self, related=""):
        rows = self._context(self.query + related, {self.here} if self.here else set())
        selected = _budget([*self.constraints.values(), *rows], 155, 5)
        if not selected:
            return ""
        return (
            "【地点现状】"
            + core.dump(selected)
            + "。日期、地点、对象、状态、依据。取最近状态，见到结果不代表知道原因和人物。异地信息不可当作亲历。"
            + (
                "\n【剧情约束】和现场记录冲突的旧事已排除。不得声称人物参与过对上述设施的改变，也不要虚构中间变故。只讲本轮确认的个人经历，未确认的共同活动不要编造。"
                if self.constraints
                else ""
            )
        )
