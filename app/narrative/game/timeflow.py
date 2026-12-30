"""玩家明确跳时。按午夜和到期时间结算世界，不逐分钟调用叙事或 NPC。"""

from __future__ import annotations

import re
from collections import deque

from app.core.exceptions import BadRequestError

from . import events, intent, world

DAY = 1440
YEAR = 365 * DAY
MAX_SPAN = 100 * YEAR
UNITS = {
    "分钟": 1,
    "刻钟": 15,
    "小时": 60,
    "时辰": 120,
    "天": DAY,
    "日": DAY,
    "周": 7 * DAY,
    "星期": 7 * DAY,
    "月": 30 * DAY,
    "年": YEAR,
}
VERB = r"(?:闭关(?:修炼|修行)?|修炼|静修|休养|休息|休整|睡觉|沉睡|睡|等待|等候|等|度过|停留|赶工|潜修|让时间过去|时间(?:过去|流逝|快进|跳过)|快进|跳过)"
SPAN = re.compile(
    VERB
    + r"(?:了|整整|了整整)?(\d{1,8}|[零一二两三四五六七八九十百]{1,5}|半|几|数)(?:个)?("
    + "|".join(UNITS)
    + r")(半)?(?:后出关|后醒来|后)?"
)
DIGITS = {n: i for i, n in enumerate("零一二三四五六七八九")} | {
    "两": 2,
    "几": 3,
    "数": 3,
}


def number(raw):
    if raw.isdecimal():
        return int(raw)
    if raw in DIGITS:
        return DIGITS[raw]
    if raw == "一百":
        return 100
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", raw):
        tens, units = raw.split("十")
        return DIGITS.get(tens, 1) * 10 + DIGITS.get(units, 0)
    return 0


def duration(text, now):
    """仅完整、肯定的本人行动可以动时钟。普通对白不猜数字，避免把回忆或询问当指令。"""
    if len(text) > 80 or intent.passive(text):
        return 0
    line = re.sub(
        r"^(?:我(?:们)?(?:要)?|现在|直接|决定|就地|原地|先|在这里|回房|回屋|在客栈|开始|去)+",
        "",
        intent.compact(text),
    )
    if re.fullmatch(
        r"(?:睡(?:了)?(?:一觉|一晚|一夜|个好觉)|休息一晚|歇息一夜|过夜|歇一晚|睡觉)",
        line,
    ):
        return 480
    if re.fullmatch(
        r"(?:睡|一觉睡|一直睡|等|休息|歇)(?:至|到)(?:明天|明日|次日|第二天)?(?:天亮|清晨|早上|早晨|黎明|日出)",
        line,
    ):
        delta = 360 - now % DAY
        return (
            delta + DAY
            if delta <= 0 or re.search("明天|明日|次日|第二天", line)
            else delta
        )
    m = SPAN.fullmatch(line)
    if not m:
        return 0
    n, unit, half = m.groups()
    scale = UNITS[unit]
    value = (scale // 2 if n == "半" else number(n) * scale) + (
        scale // 2 if half else 0
    )
    if not 0 < value <= MAX_SPAN or (half and (n == "半" or not number(n))):
        raise BadRequestError("请明确本次经过的时间，单次最多一百年")
    return value


def span(minutes):
    parts = []
    for size, word in ((YEAR, "年"), (DAY, "天"), (60, "小时"), (1, "分钟")):
        count, minutes = divmod(minutes, size)
        if count:
            parts.append(str(count) + word)
    return "".join(parts) or "0分钟"


def at(now):
    return f"第{now // DAY + 1}日 {now // 60 % 24:02d}:{now % 60:02d}"


class Jump:
    """同一次行动可在中途停下评估新目标。各时间段共用账本和节点预算。"""

    def __init__(self, r, s, minutes):
        if s["fight"]:
            raise BadRequestError("战斗中无法跳过时间，请先结束战斗")
        if type(minutes) is not int or not 1 <= minutes <= MAX_SPAN:
            raise BadRequestError("时长无效")
        self.stop = s["time"] + minutes
        self.minutes = minutes
        self.s, self.r = s, r
        s["turn"] += 1
        self.summary = {}
        self.checks = 0
        self.processed = 0

        # 有定时器就停在确切的到期时刻，否则只跨午夜。无每日规则的世界直接到终点。
        self.daily = bool(
            s["party"] or s["business"] or s["owns"] or any(s["stock"].values())
        )
        self.timeline = bool(r.events or r.quests or r.codex)
        if r.events:
            log, values = events.advance(r, s)
            self.record(log)
            self.record(world.resolve(r, s, values)[0])

    def record(self, messages):
        for msg in messages:
            if msg in self.summary or len(self.summary) < 24:
                self.summary[msg] = self.summary.get(msg, 0) + 1

    def news(self):
        # 优先给出当前时间以前实际发生的外部事件，人物自己的进度另行提供。
        titles = {event.title for event in self.r.events.values()}
        rows = [
            e for e in self.s["news"] if e["title"].removesuffix(" · 结束") in titles
        ]
        return [e["title"] + " " + e["text"] for e in (rows or self.s["news"])[-2:]]

    def until(self, stop, changes):
        r, s = self.r, self.s
        daily, timeline = self.daily, self.timeline
        pending = deque(changes[self.processed :])
        self.processed = len(changes)
        while s["time"] < stop:
            now = s["time"]
            midnight = (now // DAY + 1) * DAY
            end = min(stop, midnight) if daily or timeline else stop
            if pending:
                end = min(end, max(now, pending[0]["time"]))
            for event in s["events"].values():
                due = event.get("due", 0)
                if now < due < end:
                    end = due
            self.checks += 1
            if self.checks > 40000:
                raise BadRequestError("这段时间内定时事件过密，请分段推进")
            s["time"] = end
            if daily and end == midnight:
                self.record(world.daily(r, s))
            while pending and pending[0]["time"] <= end:
                change = pending.popleft()
                plan = s["npc_clock"]["people"].setdefault(
                    change["actor"], {"stage": 0, "cycles": 0}
                )
                if "progress" in change:
                    revision = change["progress"]
                    if revision.get("version", 0) != plan.get("version", 0):
                        plan.pop("done", None)
                    plan.update(revision)
                if "stage" in change:
                    plan["stage"] = change["stage"]
                if change["kind"] == "完成":
                    plan["done"] = end
                if "cycles" in change:
                    plan["cycles"] += change["cycles"]
                s["news"] = (
                    s["news"]
                    + [
                        {
                            "day": end // DAY + 1,
                            "title": change["kind"] + " · " + change["actor"],
                            "text": change["text"],
                        }
                    ]
                )[-40:]
            if timeline:
                log, values = events.advance(r, s)
                self.record(log)
                self.record(world.resolve(r, s, values)[0])

    def finish(self, changes):
        self.until(self.stop, changes or [])
        s, stop, minutes, summary = self.s, self.stop, self.minutes, self.summary
        label = "经过" + span(minutes)
        s["text"] = (
            label
            + "，现在是"
            + at(stop)
            + "。"
            + "　".join(a + (f" ×{n}" if n > 1 else "") for a, n in summary.items())[
                :480
            ]
        )
        event = dict(
            turn=s["turn"], time=stop, label=label, text=s["text"], delta={}, roll=None
        )
        s["log"] = (s["log"] + [event])[-80:]
        return event
