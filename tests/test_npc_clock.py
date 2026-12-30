"""世界按时间推进的端到端回归。使用公开的卡片、会话、游戏与存档接口。"""

import pytest

from app.narrative.context_manager import estimate_tokens
from tests import test_npc_social as base
from tests.test_branch import fork
from tests.test_narrative import FakeAdapter
from tests.test_npc_social import (
    LINKS,
    PEOPLE,
    TRUE,
    decide,
    full,
    game,
    ledger,
    panel,
    say,
    setup,
)
from tests.test_story_memory import Story

client = base.client
user = base.user
fake_llm = base.fake_llm
society = base.society
pytestmark = pytest.mark.integration
CAST = [
    {**PEOPLE[0], "project": {"hours": 2, "stages": ["整理潮汐记录", "交出航图"]}},
    {
        **PEOPLE[1],
        "project": {"hours": 2, "stages": ["检查潜水钟", "打捞沉船"], "after": "弥音"},
    },
    {**PEOPLE[2], "project": {"hours": 1, "stages": ["核实船员名单"], "after": "越川"}},
]
RULES = {
    "open_world": True,
    "start": "home",
    "places": {
        "home": {"name": "客栈", "routes": {"pier": {}}},
        "pier": {"name": "港口", "routes": {"home": {}}},
    },
    "people": {
        "a": {"name": "弥音", "home": "pier"},
        "b": {"name": "越川", "home": "pier"},
        "c": {"name": "孟雨", "home": "pier"},
    },
    "actions": {
        "watch": {"label": "值夜", "minutes": 120},
        "short": {"label": "喝茶", "minutes": 30},
        "inspect": {"label": "验收打捞品", "when": {"project.b": True}},
    },
}


def clock(s, **opts):
    # 以下用例覆盖全员并行；按需模式另见 test_npc_presence.py。
    return setup(
        s,
        **{
            "clock": True,
            "on_contact": False,
            "life": "rules",
            "profiles": CAST,
            "interval": 17,
            **opts,
        },
    )


def events(s):
    return [e for t in panel(s)["log"] for e in t["events"] if "time" in e]


def plan(s, name):
    return next(p for p in panel(s)["clock"]["plans"] if p["actor"] == name)


@pytest.mark.parametrize("as_game", [False, True])
def test_sleep_parallel_dependencies_and_replay(society, as_game):
    s = society(game=RULES if as_game else False)
    clock(s)
    if as_game:
        s.cmd("save", "1")
    calls = say(s, "我睡了一觉。")
    assert len(calls) == 1
    view = panel(s)["clock"]
    assert view["time"] == 960 and view["last"]["links"] == 2
    assert plan(s, "越川")["stage"] == 2 and plan(s, "孟雨")["stage"] == 0
    assert any(
        e["kind"] == "接力" and e["time"] == 720 and e["actor"] == "越川"
        for e in events(s)
    )
    assert "8小时" in full(calls[-1])
    assert not any("核实船员名单" in e["text"] for e in events(s))
    if as_game:
        assert game(s)["state"]["time"] == 960 and game(s)["facts"]["project.b"]
        assert any(a["id"] == "inspect" for a in game(s)["actions"])
        s.cmd("save", "2")
    say(s, "", path="/regenerate")
    assert panel(s)["clock"] == view
    say(s, "我等一个小时。")
    assert plan(s, "孟雨")["stage"] == 1
    other = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    # 分叉点是所选助手回复之前，额外那一小时只属于原来的时间线。
    assert panel(Story(s.client, s.user, FakeAdapter, other))["clock"] == view
    assert panel(s)["clock"]["time"] == 1020
    if as_game:
        s.cmd("load", "1")
        assert plan(s, "越川")["stage"] == 0
        s.cmd("load", "2")
        assert panel(s)["clock"] == view


@pytest.mark.parametrize("years", [1, 3, 10])
def test_long_jump_bounded_requests_and_public_context(society, years):
    s = society(game=RULES)
    clock(s, life="ai", profiles=[{**CAST[0], "secret": TRUE}, *CAST[1:]])
    calls = say(s, f"我闭关修炼了{years}年。", decide("保密"))
    assert len(calls) == 2 and TRUE in full(calls[0]) and TRUE not in full(calls[1])
    v = panel(s)["clock"]
    assert (
        v["time"] == 480 + years * 365 * 1440 and game(s)["state"]["time"] == v["time"]
    )
    assert v["last"]["cycles"] > years * 1000 and v["last"]["people"] == 3
    assert len(events(s)) < 16 and len(s.facts()) <= 4
    assert ledger(s, "弥音")["memories"][0]["method"] == "AI"
    assert estimate_tokens(full(calls[0])) < 1900
    assert len(say(s, "", path="/regenerate")) == 1
    assert panel(s)["clock"] == v


def test_accumulation_and_direct_commands(society):
    s = society(game=RULES)
    clock(s, decision_hours=2, life="ai")
    for _ in range(3):
        assert len(say(s, "喝茶")) == 1
    assert plan(s, "弥音")["progress"] == 37
    assert len(say(s, "喝茶", decide("合作"))) == 2
    assert plan(s, "弥音")["stage"] == 1
    before = len(s.fake["requests"])
    g = game(s)
    response = s.client.post(
        s.url + "/game",
        headers=s.h,
        json={"op": "act", "rev": g["rev"], "action": "watch"},
    )
    assert response.is_success and len(s.fake["requests"]) == before
    assert plan(s, "弥音")["stage"] == 2
    assert any(e["title"] == "接力 · 越川" for e in game(s)["state"]["news"])


def test_unplanned_interactions_change_actual_progress(society):
    for trust, delta in ((60, 60), (-60, -60)):
        s = society()
        cast = [CAST[0], {**PEOPLE[1], "project": {"hours": 5, "stages": ["核对货单"]}}]
        clock(s, profiles=cast, links=[{**LINKS[0], "affinity": 0, "trust": trust}])
        say(s, "我等四小时")
        assert plan(s, "越川")["progress"] == (240 + delta) * 100 // 300
        assert any(e["kind"] == ("协助" if trust > 0 else "竞争") for e in events(s))
        # 四小时同时触发一次日常社交，按时间先后叠加两项独立变化。
        for actor, expected in (
            ("弥音", [61, 63] if trust > 0 else [-61, -62]),
            ("越川", [3, 6] if trust > 0 else [-2, -4]),
        ):
            view = ledger(s, actor)
            assert [m["trust"] for m in reversed(view["memories"])] == expected
            assert view["links"][0]["trust"] == expected[-1]


def test_later_help_does_not_reschedule_an_earlier_stage(society):
    s = society()
    p = {**PEOPLE[1], "project": {"hours": 3, "stages": ["找来铜线", "修复电铃"]}}
    clock(s, profiles=[CAST[0], p], links=LINKS[:1], decision_hours=24)
    say(s, "我等了五个小时。")
    assert [(e["kind"], e["time"]) for e in events(s) if e["actor"] == "越川"] == [
        ("进展", 660),
        ("协助", 720),
        ("完成", 780),
    ]


def test_batch_covers_multiple_people_and_keeps_private_goals_out(society):
    s = society()
    clock(s, life="ai")
    data = {
        "actions": [
            {"actor": a, "choice": 0, "detail": t}
            for a, t in (("弥音", "整理好航道标线"), ("越川", "核对海底地形"))
        ]
    }
    data["actions"].append({"actor": "孟雨", "choice": 900, "detail": "胡乱选择"})
    for _ in range(2):
        calls = say(s, "我闭关了三年", data)
        assert (
            len(calls) == 2
            and "找到弟弟" not in full(calls[0])
            and "凿沉旧船" not in full(calls[0])
        )
        last = panel(s)["log"][0]
        assert len([e for e in last["events"] if e["method"] == "AI"]) == 2
        assert not any("胡乱选择" in str(e) for e in last["events"])
        assert len(say(s, "", path="/regenerate")) == 1
        assert panel(s)["log"][0] == last


def test_negative_hypothetical_questions_and_disabled(society):
    s = society(game=RULES)
    clock(s)
    for text in ("如果我闭关三年呢？", "我不睡觉。", "我告诉弥音，他闭关了两年。"):
        say(s, text)
        assert game(s)["state"]["time"] == 480
    setup(s, life="off", autonomy=False, clock=False)
    say(s, "我闭关了三年。")
    assert game(s)["state"]["time"] == 480 and not panel(s)["clock"]


def test_day_settlements_and_expiry(society):
    s = society(
        game={
            **RULES,
            "minute": 1320,
            "variables": {"雾": 0},
            "events": {
                "fog": {
                    "title": "大雾",
                    "when": {"day": {"gte": 2}},
                    "duration": 360,
                    "effect": {"set": {"雾": 1}},
                    "expire": {"set": {"雾": 0}},
                }
            },
        }
    )
    clock(s)
    say(s, "我睡到天亮。")
    state = game(s)["state"]
    assert (
        state["time"] == 1800
        and state["events"]["fog"]["stage"] == "done"
        and state["vars"]["雾"] == 0
    )


def test_project_deadlines_and_daily_business_settle_during_jump(society):
    rules = {
        **RULES,
        "people": {
            **RULES["people"],
            "keeper": {"name": "余伯", "home": "home", "hire": 1, "wage": 2},
        },
        "properties": {
            "hotel": {
                "name": "旅舍",
                "place": "home",
                "price": 3,
                "income": 5,
                "staff": 1,
            }
        },
        "events": {
            "signal": {
                "title": "灯塔信号",
                "when": {"project.a": True},
                "duration": 60,
                "effect": {"text": "灯塔开启"},
                "expire": {"text": "灯塔关闭"},
            }
        },
    }
    s = society(game=rules)
    clock(s)
    for key in ["hire:keeper", "own:hotel"]:
        result = s.client.post(
            s.url + "/game",
            headers=s.h,
            json={"op": "act", "rev": game(s)["rev"], "action": key},
        )
        assert result.is_success
    start = game(s)["state"]["stats"]["ow_currency"]
    say(s, "我闭关了六天。")
    state = game(s)["state"]
    assert state["stats"]["ow_currency"] == start + 6 * (5 - 2)
    assert state["events"]["signal"]["stage"] == "done"
    assert [
        (e["day"], e["text"])
        for e in state["news"]
        if e["title"].startswith("灯塔信号")
    ] == [(1, "灯塔开启"), (1, "灯塔关闭")]


def test_empty_reply_produces_no_clock_or_relationship_changes(society):
    s = society(game=RULES)
    clock(s)
    previous = panel(s)["clock"], ledger(s), game(s)["state"]
    s.fake.update(stream=[])
    r = s.client.post(s.url + "/stream", headers=s.h, json={"content": "我闭关五年。"})
    assert "error" in dict(base.parse_sse(r.text))
    assert previous == (panel(s)["clock"], ledger(s), game(s)["state"])


def test_invalid_dependency_does_not_replace_previous_setting(society):
    s = society()
    clock(s)
    cyclic = [
        {**CAST[0], "project": {**CAST[0]["project"], "after": "孟雨"}},
        *CAST[1:],
    ]
    resp = s.client.put(
        s.url + "/npc", headers=s.h, json={"profiles": cyclic, "clock": True}
    )
    assert resp.status_code == 422 and panel(s)["settings"]["clock"]
