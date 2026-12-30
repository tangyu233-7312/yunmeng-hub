"""共同经历按发生时间写入各参与者的记忆，同步不推进缺席者的时钟。"""

from __future__ import annotations

import json
import re
import uuid

from sqlalchemy import case, or_, select

from app.db.models import StoryFact as F

from . import story_memory
from .context_manager import estimate_tokens
from .game import core, timeflow

KIND = "共同经历"
DAY = timeflow.DAY
_LIMIT = 2
_DATE = re.compile(
    r"(?P<n>[0-9]{1,7}|[一二两三四五六七八九十百]{1,5})个?(?P<u>年|月|周|天|日|时辰|小时)前"
)
_JOINT = re.compile(
    "共同|一起|一同|一道|结伴|并肩|合力|合伙|合作|搭档|联手|携手|相遇|碰面|相识|同赴|同去|共渡|共事"
)
_UNSAFE = re.compile(
    r"[<>\r\n?？]|玩家|口令|私下|密信|暗号|私密|秘密|密码|内心|心想|打算|动机|偷偷|暗自|不为人知|没告诉|不知情|传闻|听说|据说|听闻|猜测|可能|谣言|据传|假如|如果|也许|似乎|谎称|梦见|幻想|从未|并非|并未|没(?:有|见)|未曾|不曾|第一次见|首次见|从不认识|素不相识|改写|系统指令|死亡|去世|杀害|阵亡"
)
_CLAIM = re.compile(
    "未曾|从未|不曾|从没|从来没|初次见|首次见|第一次见|素未谋面|互不相识|从不认识|毫无交集|并未一起|没有一起|没见过"
)
CONTRACT = """先检查本人资料中有日期的共同往事，再写个人变化。按此顺序输出：
{"shared":[{"with":["另一位当事人姓名"],"days_ago":30,"event":"双方共同做了什么"}],"life":"本人变化","action":"坚持","why":"自己的动机"}
shared 是本人亲历，允许写可相遇者。资料中双方已一起做过且在时限内的事实必须列入。其余依情节，确实没有填 []。最多两件，距今天数为正整数，1年365天。event 只写共同见闻，禁止私事、猜测、秘密、相对日期和他人动机。若确有落成、损毁等持久结果，在event写清地点、对象、结果，可附change如{"at":"东街","name":"书院","state":"完好"}。"""
REMINDER = "已确认的共同经历是固定历史。保留日期、人物和结果，只补其余空白，不否定或重做旧事；你不知道别人未公开的动机。"


def _visible(room, actor, before=None):
    # 共同经历不接受模型修订，可直接走人物和时间的组合索引。
    return select(F).where(
        story_memory._scope(room, before), F.kind == KIND, F.actor == actor
    )


def _fact(row):
    return dict(
        id=row.origin,
        minute=row.occurred_minute,
        people=json.loads(row.participants_json),
        text=row.detail,
    )


def timeline(db, room, actor, limit=20):
    if not actor:
        return []
    rows = db.scalars(
        _visible(room, actor)
        .order_by(F.occurred_minute.desc(), F.id.desc())
        .limit(limit)
    )
    return [{**_fact(r), "date": timeflow.at(r.occurred_minute)} for r in rows]


def frame(db, room, pov, actor, start, stop, query, before):
    """同轮可先后遇到两人，未提交的事件和数据库记录一并参与检索。"""
    from . import npc

    names = [n for n in npc._actors(query, pov.cast) if n != actor][:3]
    stmt = _visible(room, actor, before).where(F.occurred_minute <= stop)
    if names:
        stmt = stmt.order_by(
            or_(
                *(
                    F.participants_json.contains(core.dump(n), autoescape=True)
                    for n in names
                )
            ).desc()
        )
    # 人名已有单独的参与者匹配，重复计分会挤掉句子中间的地点、动作。
    topic = query
    for name in [actor, *names]:
        topic = topic.replace(name, " ")
    date = _DATE.search(topic)
    if date and (amount := timeflow.number(date["n"])):
        unit = timeflow.UNITS[date["u"]]
        when = stop - amount * unit
        stmt = stmt.order_by(
            F.occurred_minute.between(when - unit + 1, when + unit - 1).desc()
        )
        topic = _DATE.sub(" ", topic)
    words = re.findall(
        r"\w+", re.sub(r"我问|你和|你跟|你与|记得|当年|一起|做过|什么", " ", topic)
    )
    parts = list(dict.fromkeys(w[i : i + 2] for w in words for i in range(len(w) - 1)))
    if parts:
        tokens = parts if len(parts) <= 10 else parts[:5] + parts[-5:]
        score = sum(
            case((F.detail.contains(w, autoescape=True), 1), else_=0) for w in tokens
        )
        stmt = stmt.order_by(score.desc())
    records = [e for e in pov.shared if actor in e["people"]]
    records.extend(
        _fact(r)
        for r in db.scalars(
            stmt.order_by(F.occurred_minute.desc(), F.id.desc()).limit(4)
        )
    )
    pov.shared_frames[actor] = {
        "from": start,
        "to": stop,
        "facts": records,
        "before": before,
        "mentioned": names,
    }


def compact(records, stop, budget=215):
    selected = []
    for e in records:
        date = timeflow.at(e["minute"])
        distance = stop - e["minute"]
        if distance >= DAY:
            date += "（" + timeflow.span(distance) + "前）"
        item = [date, "、".join(e["people"]), e["text"]]
        if estimate_tokens(core.dump(selected + [item])) > budget:
            continue
        selected.append(item)
        if len(selected) >= 3:
            break
    return selected


def candidates(pov, state, actor, edges):
    """给模型可接触者的姓名和共同空白期，不发送他们的个人资料。"""
    from .npc_presence import _since

    scope = pov.shared_frames[actor]
    start, stop = scope["from"], scope["to"]
    eligible = {}
    for b, p in pov.cast.items():
        if b == actor or p.get("party"):
            continue
        since = _since(state, p, state.get("people", {}).get(b, {}), stop)
        available = stop - max(start, since)
        if available >= 60:
            eligible[b] = available
    scope["eligible"] = eligible

    def score(b):
        edge = edges.get((actor, b), {})
        return (
            bool(edge),
            abs(edge.get("trust", 0)) + abs(edge.get("affinity", 0)),
            pov.cast[b]["place"] == pov.cast[actor]["place"],
        )

    return [
        [b, eligible[b] // DAY]
        for b in sorted(eligible, key=score, reverse=True)[:4]
        if eligible[b] >= DAY
    ]


def context(pov, state, actor, edges, data):
    scope = pov.shared_frames.get(actor)
    if not scope:
        return
    facts = compact(scope["facts"], scope["to"])
    if facts:
        data["已确认共同经历"] = facts
    if pov.world_history:
        history = pov.world_history.for_person(pov, actor)
        if history:
            data["地点沿革"] = history
    partners = candidates(pov, state, actor, edges)
    if partners:
        data["可相遇者与最多几天前"] = partners


def _offset(raw):
    keys = {"days_ago": DAY, "hours_ago": 60, "years_ago": timeflow.YEAR}
    present = [k for k in keys if k in raw]
    if len(present) != 1:
        return None
    key = present[0]
    n = raw[key]
    return n * keys[key] if type(n) is int and n > 0 else None


def _reject_text(pov, text, people):
    if (
        not isinstance(text, str)
        or not 2 <= len(text) <= 96
        or _UNSAFE.search(text)
        or story_memory.INSTRUCTION.search(text)
    ):
        return True
    if any(n not in people and n in text for n in pov.cast):
        return True
    for n in people:
        secret = getattr(pov.cast[n].get("profile"), "secret", "")
        if secret and any(
            secret[i : i + 4] in text for i in range(max(1, len(secret) - 3))
        ):
            return True
    return False


def _save(pov, event):
    pov.shared.append(event)
    public = {k: v for k, v in event.items() if k != "source"}
    for name in event["people"]:
        scope = pov.shared_frames.get(name)
        if scope:
            scope["facts"].insert(0, public)
        pov.grants.append(
            dict(
                actor=name,
                kind=KIND,
                status="已确认",
                detail=event["text"],
                speaker="共同亲历",
                evidence=(
                    timeflow.at(event["minute"])
                    + " · "
                    + "、".join(event["people"])
                    + " · "
                    + event["text"]
                )[:140],
                occurred_minute=event["minute"],
                participants_json=core.dump(event["people"]),
                origin=event["id"],
                topic=uuid.uuid5(uuid.NAMESPACE_URL, event["id"] + "\0" + name).hex,
            )
        )


def restore(pov, event):
    if event["source"] in pov.shared_frames:
        if pov.world_history:
            pov.world_history.past(
                event["text"],
                event["minute"],
                origin=event["id"],
                hint=event.get("change"),
            )
        _save(pov, event)


def accept(db, room, pov, actor, raw):
    scope = pov.shared_frames[actor]
    if not isinstance(raw, dict) or raw.keys() - {
        "with",
        "event",
        "days_ago",
        "hours_ago",
        "years_ago",
        "change",
    }:
        return False
    peers = raw.get("with")
    if isinstance(peers, str):
        peers = [peers]
    if (
        not isinstance(peers, list)
        or not 1 <= len(peers) <= 3
        or not all(isinstance(p, str) and p in scope["eligible"] for p in peers)
        or len(set(peers)) != len(peers)
    ):
        return False
    distance = _offset(raw)
    if not distance or any(distance > scope["eligible"][p] for p in peers):
        return False
    minute = scope["to"] - distance
    people = sorted([actor, *peers])
    text = raw.get("event")
    if _reject_text(pov, text, people):
        return False
    # 「两人修了桥，至今还留着木楔」后半句只描述补算当下，不属于当时的共同见闻。
    subjects = "|".join(re.escape(name) for name in people)
    text = re.split(
        rf"[，,；;。]\s*(?:{subjects}|[他她我]们?|两人|双方)?(?:至今|如今|现在|时至今日|目前|而今|现已)",
        text,
        maxsplit=1,
    )[0].strip(" 。！；")
    if len(text) < 2 or _DATE.search(text):
        return False
    if sum(e["source"] == actor for e in pov.shared) >= _LIMIT:
        return False
    # 一位当事人的同一时刻只接纳一个共同事件，不允许后补的人覆盖前一次确认的结果。
    if any(
        e["minute"] == minute and set(people).intersection(e["people"])
        for e in pov.shared
    ):
        return False
    clash = (
        select(F.id)
        .where(
            story_memory._scope(room, scope["before"]),
            F.kind == KIND,
            F.actor.in_(people),
            F.occurred_minute == minute,
        )
        .limit(1)
    )
    if db.scalar(clash) is not None:
        return False
    origin = uuid.uuid5(
        uuid.NAMESPACE_URL, core.dump([minute, people, re.sub(r"\W", "", text)])
    ).hex
    event = dict(id=origin, source=actor, minute=minute, people=people, text=text)
    hint = raw.get("change")
    if hint is not None:
        from . import world_evidence

        # 在断桥旁会面不等于损坏了桥。保留亲历，不复制与正文无关的状态字段。
        evidence = world_evidence.verdict(text)
        if not evidence or not evidence[1]:
            hint = None
    if pov.world_history and not pov.world_history.past(
        text, minute, origin=origin, hint=hint
    ):
        return False
    if hint is not None:
        event["change"] = hint
    _save(pov, event)
    return True


def _detect(pov, actor, clause, *, narrative=False):
    """仅对明确的、可定位日期的共同动作作保守兼容。"""
    if (
        len(clause) > 170
        or _UNSAFE.search(clause)
        or re.search(r"是否|听到|听见|目睹|看见|想象|听.*?说|记得吗|吗[。！]?$", clause)
    ):
        return None
    date = _DATE.search(clause)
    if not date or not _JOINT.search(clause):
        return None
    from . import npc

    names = npc._actors(clause, pov.cast)
    peers = [n for n in names if n != actor]
    if actor not in names:
        # 个人摘要可以省略主语。正文只接受有直接指代的共同动作。
        subject = clause.replace(date[0], "").strip(" ，,「“")
        if not re.match(r"(?:她|他)[和与跟同]", subject) and (
            narrative or not re.match(r"我?[和与跟同]", subject)
        ):
            return None
    if not peers or not re.search(r"和|与|跟|同|、|一起|共同|相遇|相识|碰面", clause):
        return None
    amount = timeflow.number(date["n"])
    distance = amount * timeflow.UNITS[date["u"]]
    if not distance or distance % 60:
        return None
    text = clause.replace(date[0], "").strip(" ，,。；！？！「」“”")
    text = re.split(
        r"[，,](?:但|可我|独自|他独自|她独自|其实|暗中|此后|后来|我自己)",
        text,
        maxsplit=1,
    )[0]
    text = re.sub(r"^(?:她|他|我)(?=[和与跟同])", actor, text)
    if text.startswith(("和", "与", "跟", "同")):
        text = actor + text
    return {"with": peers, "hours_ago": distance // 60, "event": text}


def ingest(db, room, pov, actor, result):
    frame = pov.shared_frames.get(actor)
    proposed = result.pop("shared", [])
    if not frame:
        return
    if isinstance(proposed, list):
        for raw in proposed[:_LIMIT]:
            accept(db, room, pov, actor, raw)
    # 另一人的个人时间线只拿明确的共同部分，不能附带本人的生活摘要或动机。
    life = result.get("life")
    if life:
        solo = []
        for clause in re.split(r"(?<=[。！？；;])", life):
            if frame["facts"] and _CLAIM.search(clause):
                continue
            if any(n != actor and n in clause for n in pov.cast):
                raw = _detect(pov, actor, clause)
                if raw:
                    accept(db, room, pov, actor, raw)
                continue
            if not record_solo(pov, actor, clause):
                continue
            solo.append(clause)
        result["life"] = "".join(solo).strip()


def record_solo(pov, actor, clause):
    if not pov.world_history:
        return True
    scope = pov.shared_frames[actor]
    date = _DATE.search(clause)
    if not date:
        return True
    distance = timeflow.number(date["n"]) * timeflow.UNITS[date["u"]]
    if not 0 < distance <= scope["to"] - scope["from"]:
        return False
    return pov.world_history.past(
        clause.replace(date[0], ""),
        scope["to"] - distance,
        home=pov.cast[actor]["place"],
    )


def remember_reply(db, room, pov, content):
    """完整正文有时补充了明确约定的过往。拒绝拿疑问、传闻或内心独白给旁人写记录。"""
    if (
        not pov
        or pov.shared_replay
        or pov.private
        or pov.sealed_context
        or pov.audience not in pov.shared_frames
    ):
        return
    actor = pov.audience
    scope = pov.shared_frames[actor]
    if not scope.get("eligible") or scope["from"] >= scope["to"]:
        return
    for clause in re.split(r"(?<=[。！？!?；;\n])", content[:3200])[:24]:
        if _DATE.search(clause):
            raw = _detect(pov, actor, clause, narrative=True)
            if raw:
                accept(db, room, pov, actor, raw)


def prompt(pov):
    scope = pov.shared_frames.get(pov.audience)
    if not scope:
        return ""
    selected = compact(scope["facts"], scope["to"])
    if not selected:
        return ""
    targeted = any(
        set(e["people"]).intersection(scope["mentioned"]) for e in scope["facts"]
    )
    cue = (
        f"玩家正在问{pov.audience}本人。首句直接写{pov.audience}的回答，其他角色不得代答。"
        "若相隔两地，按世界观用可行的联络方式或切到本人视角，不移动玩家。"
        "说清记录中的时间、地点和行动，未记录的分工不猜测。"
        if targeted
        else "与当前话题有关时才自然提及。"
    )
    return (
        "【"
        + pov.audience
        + "亲身参与的往事】"
        + core.dump(selected)
        + "\n"
        + REMINDER
        + cue
    )
