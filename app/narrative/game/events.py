"""世界时钟只在行动结算时前进。定时器、消息与局内变量一起存档。"""

from . import core


def advance(r, s):
    now = s["time"]
    updates = []
    values = core.facts(s, r)
    for k, e in r.events.items():
        state = s["events"].get(k, {})
        stage = state.get("stage", "idle")
        if stage == "done" or state.get("due", 0) > now:
            continue
        if stage == "active":
            effect = e.expire
            title = e.title + " · 结束"
        else:
            if stage != "waiting":
                if not core.matches(values, e.when):
                    continue
                if e.delay:
                    s["events"][k] = {"stage": "waiting", "due": now + e.delay}
                    values["event." + k] = "waiting"
                    continue
            effect = e.effect
            title = e.title
        core.apply_effect(r, s, effect)
        if stage != "active" and e.duration:
            s["events"][k] = {"stage": "active", "due": now + e.duration}
        elif e.cooldown:
            s["events"][k] = {"stage": "cooldown", "due": now + e.cooldown}
        else:
            s["events"][k] = {"stage": "done"}
        values = core.facts(s, r)
        updates.append({"day": now // 1440 + 1, "title": title, "text": effect.text})
    s["news"] = (s["news"] + updates)[-40:]
    return ["见闻 · " + x["title"] for x in updates], values
