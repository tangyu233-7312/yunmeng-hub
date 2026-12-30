"""世界档案。游玩时按需装入实体；存储时只写本轮新增和确实变化的行。

world_ref 仅包含时间线、版本、数量和下个编号。实体在 [born, until) 内有效。
普通写入只追加新版本；从旧档向前走时才分出一条独立时间线。
"""

from __future__ import annotations

import json
from sqlalchemy import select, insert, update, func, literal, or_, and_
from sqlalchemy.orm import object_session

from app.core.exceptions import BadRequestError, ConflictError
from app.db.models import WorldEntry
from . import core, open_world as ow

T = WorldEntry.__table__
C = T.c
PAGE = 32
MAPS = ("used", "notes", "bonds", "marks", "quests", "bag")
LISTS = ("visited", "talked", "party")


def _number(key):
    return (
        int(key[2:])
        if isinstance(key, str) and key.startswith("ow") and key[2:].isdecimal()
        else -1
    )


def _common(session_id, ref):
    return and_(C.session_id == session_id, C.line == ref["line"])


def _visible(session_id, ref):
    return and_(
        _common(session_id, ref),
        C.born <= ref["rev"],
        or_(C.until.is_(None), C.until > ref["rev"]),
    )


def _copy(db, where, **overrides):
    columns = [literal(overrides[c.name]) if c.name in overrides else c for c in T.c]
    db.execute(insert(T).from_select(T.c.keys(), select(*columns).where(where)))


def copy_branch(db, source, twin):
    """复制到独立会话，删除原会话不会破坏分支的可回溯记录。"""
    if source.game_rev:
        _copy(db, C.session_id == source.id, session_id=twin.id)


def _split(base, state):
    """运行时视图 → 小存档和各实体的进度。不修改调用者的数据。"""
    rows = ow.pairs(base, state)
    s = state.copy()
    s.pop("_ids", None)
    targets = s.pop("_targets", {})
    born = s.pop("_npc_born", {})
    s.pop("discoveries", None)
    if not rows:
        return s, []
    ids = {k for k, _ in rows}
    progress = {k: {} for k in ids}
    for field in MAPS:
        s[field] = dict(s[field])
        for k in ids.intersection(s[field]):
            progress[k][field] = s[field].pop(k)
    for field in (*LISTS, "known", "learned"):
        if field not in s:
            continue
        if field in LISTS:
            for k in ids.intersection(s[field]):
                progress[k][field] = True
        s[field] = [k for k in s[field] if k not in ids]
        if field == "talked" and not s[field]:
            del s[field]
    s["vars"] = dict(s["vars"])
    if s.get("npc_clock", {}).get("people"):
        s["npc_clock"] = {**s["npc_clock"], "people": dict(s["npc_clock"]["people"])}
    for k, body in rows:
        if body["kind"] == "npc":
            if k in born:
                progress[k]["born_minute"] = born[k]
            plans = s.get("npc_clock", {}).get("people", {})
            if body["name"] in plans:
                progress[k]["life"] = plans.pop(body["name"])
        if k in targets:
            progress[k]["target_kind"] = targets[k]
        if body["kind"] == "enemy":
            progress[k]["won"] = s["vars"].pop("won_" + k)
    s["stock"] = {}
    for site, stock in state["stock"].items():
        rest = {}
        for k, n in stock.items():
            if k in ids:
                progress[k]["stock"] = [site, n]
            else:
                rest[k] = n
        if rest or site in base.places and base.places[site].shop:
            s["stock"][site] = rest
    return s, [(k, body, progress[k]) for k, body in rows]


def _join(s, key, body, progress):
    s["learned"].append(key)
    if body["kind"] == "place":
        s["known"].append(key)
    for field, value in progress.items():
        if field in MAPS:
            s[field][key] = list(value) if isinstance(value, list) else value
        elif field in LISTS:
            s.setdefault(field, []).append(key)
        elif field == "born_minute":
            s.setdefault("_npc_born", {})[key] = value
        elif field == "life":
            s.setdefault("npc_clock", {}).setdefault("people", {})[body["name"]] = dict(
                value
            )
        elif field == "target_kind":
            s.setdefault("_targets", {})[key] = value
        elif field == "won":
            s["vars"]["won_" + key] = value
        elif field == "stock":
            site, remaining = value
            s["stock"].setdefault(site, {})[key] = remaining


class Archive:
    def __init__(self, db, session_id, base, state):
        self.db = db
        self.session_id = session_id
        self.base = base
        self.ref = state.get("world_ref")
        self.loaded = {}
        self.names = {ow.canonical(p.name) for p in base.places.values()}
        if self.ref:
            self.where = _visible(session_id, self.ref)
            if db is None:
                raise BadRequestError("读取世界档案需要当前会话的数据库连接")

    def fetch(self, condition, limit=None):
        stmt = (
            select(C.number, C.body, C.progress)
            .where(self.where, condition)
            .order_by(C.number.desc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        for number, body, progress in self.db.execute(stmt):
            key = f"ow{number}"
            if key not in self.loaded:
                self.loaded[key] = (json.loads(body), json.loads(progress))

    def hydrate(self, s, query="", actions=()):
        if not self.ref:
            return
        focus = [s["location"], (s.get("fight") or {}).get("enemy"), s.get("tracked")]
        focus.extend(a.rsplit(":", 1)[-1] for a in actions)
        for actor, dest in s.get("npc_positions", {}).items():
            focus.extend([actor, dest])
        ids = {_number(k) for k in focus} - {-1}
        if ids:
            self.fetch(C.number.in_(ids))
        if s["location"] not in self.base.places and s["location"] not in self.loaded:
            raise ConflictError("当前位置的世界档案不完整，请检查备份或更换存档")
        loc = (
            self.base.places[s["location"]].name
            if s["location"] in self.base.places
            else self.loaded[s["location"]][0]["name"]
        )
        self.fetch(C.pinned.is_(True))
        self.fetch(C.site == ow.canonical(loc), PAGE)
        self.fetch(literal(True), PAGE)
        term = ow.canonical(query[:2000])
        if term:
            # 短输入先用名称前缀索引缩小候选。长输入避免超出数据库绑定参数上限。
            match = func.instr(term, C.norm) > 0
            if len(term) <= 180:
                prefixes = set(term) | {term[i : i + 2] for i in range(len(term) - 1)}
                match = and_(C.prefix.in_(prefixes), match)
            self.fetch(match, 24)
            names = {
                ow.canonical(b["name"])
                for b, _ in self.loaded.values()
                if ow.canonical(b["name"]) in term
            }
            if names:
                self.fetch(
                    and_(
                        C.kind == "lore",
                        or_(
                            *(
                                C.terms.contains(n, autoescape=True)
                                for n in sorted(names, key=len, reverse=True)[:4]
                            )
                        ),
                    ),
                    8,
                )
        self.attach(s)

    def arrive(self, s, r):
        """新地点的货架和人物也要交给本轮叙事模型。"""
        if not self.ref:
            return r
        before = len(self.loaded)
        self.fetch(C.site == ow.canonical(r.places[s["location"]].name), PAGE)
        if len(self.loaded) == before:
            return r
        self.attach(s)
        return ow.materialize(self.base, s)

    def include(self, s, batch):
        """新提案引用的远方对象也参与去重和合法性校验。"""
        if not self.ref or not batch:
            return
        names = {ow.canonical(v) for e in batch for v in (e.name, e.at, e.target) if v}
        self.fetch(C.norm.in_(names))
        self.attach(s)

    def attach(self, s):
        # 加载任务依赖，再加载实际所在的地点。只向上补足一次能够行走的五段路线。
        from .planner import MAX_LEGS

        targets = {
            ow.canonical(b["target"])
            for b, _ in self.loaded.values()
            if b["kind"] == "quest"
        }
        if targets:
            self.fetch(
                and_(C.kind.in_(("place", "enemy", "npc", "item")), C.norm.in_(targets))
            )
        for _ in range(MAX_LEGS + 1):
            sites = {ow.canonical(b["at"]) for b, _ in self.loaded.values()}
            sites -= self.names | {
                ow.canonical(b["name"])
                for b, _ in self.loaded.values()
                if b["kind"] == "place"
            }
            if not sites:
                break
            self.fetch(and_(C.kind == "place", C.norm.in_(sites)))
        current = dict(ow.pairs(self.base, s))
        for key, (body, progress) in sorted(
            self.loaded.items(), key=lambda p: _number(p[0])
        ):
            if key not in current:
                current[key] = body
                _join(s, key, body, progress)
        if current:
            s["_ids"] = sorted(current, key=_number)
            s["discoveries"] = [current[k] for k in s["_ids"]]

    def store(self, s, *, replay=None):
        """调用方持有会话写入权并负责提交。失败时和消息一起回滚。"""
        compact, rows = _split(self.base, s)
        changed = [
            (k, b, p)
            for k, b, p in rows
            if k not in self.loaded or p != self.loaded[k][1]
        ]
        if not changed:
            return compact
        if replay:
            # 重写同一轮时优先复用已提交的实体版本，核对本轮每项实际变化。
            saved = self.db.execute(
                select(C.number, C.body, C.progress).where(
                    _visible(self.session_id, replay),
                    C.number.in_([_number(k) for k, _, _ in changed]),
                )
            )
            check = {n: (json.loads(b), json.loads(p)) for n, b, p in saved}
            if all(check.get(_number(k)) == (b, p) for k, b, p in changed):
                compact["world_ref"] = replay
                return compact
        old = self.ref
        line = old["line"] if old else core.token()
        rev = old["rev"] + 1 if old else 1
        count = old["count"] if old else 0
        next_id = old["next"] if old else 0
        if old:
            head = self.db.scalar(
                select(func.max(C.born)).where(_common(self.session_id, old))
            )
            if head is None or head < old["rev"]:
                raise ConflictError("世界档案版本与存档不一致")
            if head > old["rev"]:
                # 一个 INSERT SELECT 完成旧档分叉，不把全世界读到进程里。
                line = core.token()
                _copy(self.db, self.where, line=line, until=None)
        updated = [_number(k) for k, _, _ in changed if k in self.loaded]
        if updated:
            result = self.db.execute(
                update(T)
                .where(
                    C.session_id == self.session_id,
                    C.line == line,
                    C.number.in_(updated),
                    C.until.is_(None),
                )
                .values(until=rev)
            )
            if result.rowcount != len(updated):
                raise ConflictError("世界档案已改变，请刷新后重试")
        additions = []
        for key, body, p in changed:
            number = _number(key)
            if key not in self.loaded:
                count += 1
                next_id = max(next_id, number + 1)
            terms = ow.canonical(
                " ".join(
                    body.get(k, "")
                    for k in ("name", "role", "description", "at", "target")
                )
            )
            additions.append(
                dict(
                    session_id=self.session_id,
                    line=line,
                    number=number,
                    born=rev,
                    kind=body["kind"],
                    prefix=ow.canonical(body["name"])[:2],
                    norm=ow.canonical(body["name"]),
                    site=ow.canonical(body["at"]),
                    terms=terms,
                    pinned=bool(
                        p.get("bag") or p.get("party") or p.get("quests") == "active"
                    ),
                    body=core.dump(body),
                    progress=core.dump(p),
                )
            )
        self.db.execute(insert(T), additions)
        compact["world_ref"] = {
            "line": line,
            "rev": rev,
            "count": count,
            "next": next_id,
        }
        return compact


def load(session, *, db=None, state=None, query="", actions=()):
    from .core import base_rules

    base = base_rules(session)
    s = json.loads(session.game_json) if state is None else state
    archive = None
    rules = base
    social = getattr(session, "npc_settings_json", None)
    if (
        db is None
        and (s.get("world_ref") or social)
        and hasattr(session, "_sa_instance_state")
    ):
        db = object_session(session)
    if base.open_world:
        archive = Archive(db, getattr(session, "id", None), base, s)
        archive.hydrate(s, query, actions)
        rules = ow.materialize(base, s)
    if social and rules.people and db is not None:
        from .. import npc_social

        rules = npc_social.game_view(db, session, rules, s)
    if base.landmarks and db is not None:
        from .. import world_history

        rules = world_history.bind(db, session, rules, s)
    return rules, s, archive


def browse(db, session, *, q="", kind="", before=None, limit=PAGE):
    """游标向下翻页。查询只看当前版本，默认按最新发现排序。"""
    if not session.game_rev or not core.base_rules(session).open_world:
        raise BadRequestError("当前会话未启用开放世界")
    if kind and kind not in ow.LABELS:
        raise BadRequestError("未知的发现类型")
    s = json.loads(session.game_json)
    ref = s.get("world_ref")
    term = ow.canonical(q)
    if ref:
        stmt = select(C.number, C.body, C.progress).where(_visible(session.id, ref))
        if before is not None:
            stmt = stmt.where(C.number < before)
        if kind:
            stmt = stmt.where(C.kind == kind)
        if term:
            stmt = stmt.where(C.terms.contains(term, autoescape=True))
        rows = [
            (idx, json.loads(body), json.loads(prog))
            for idx, body, prog in db.execute(
                stmt.order_by(C.number.desc()).limit(limit + 1)
            )
        ]
        total = ref["count"]
    else:
        # 旧档可以直接查阅，读取操作不写数据库。
        rows = []
        entries = _split(core.base_rules(session), s)[1]
        total = len(entries)
        for key, body, progress in reversed(entries):
            n = _number(key)
            if (
                (before is None or n < before)
                and (not kind or body["kind"] == kind)
                and term in ow.canonical(core.dump(body))
            ):
                rows.append((n, body, progress))
                if len(rows) > limit:
                    break
    items = []
    for _, entry, p in rows[:limit]:
        info = {}
        if "stock" in p:
            info["remaining"] = p["stock"][1]
        if "quests" in p:
            info["status"] = p["quests"]
        if p.get("won") or (entry.get("source") == "find" and "used" in p):
            info["finished"] = True
        items.append({**entry, **info})
    return {
        "rev": session.game_rev,
        "total": total,
        "items": items,
        "next": rows[limit - 1][0] if len(rows) > limit else None,
    }


def public_state(s):
    result = s.copy()
    ref = result.pop("world_ref", None)
    result.pop("_ids", None)
    result.pop("_targets", None)
    result.pop("_npc_born", None)
    result.pop("story_path",None)
    if ref:
        result["discovery_count"] = ref["count"]
    return result
