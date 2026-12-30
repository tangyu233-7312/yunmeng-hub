"""见面再补算的角色人生。未出现者不能产生进度、经历、关系变化或推理费用。"""

import pytest

from tests import test_npc_social as base
from tests.test_branch import fork
from tests.test_narrative import FakeAdapter, parse_sse
from tests.test_npc_clock import CAST, RULES, plan
from tests.test_npc_goals import NEW, choice
from tests.test_npc_social import PEOPLE, TRUE, full, game, ledger, panel, say, setup
from tests.test_open_world import reply
from tests.test_story_memory import Story

client = base.client
user = base.user
fake_llm = base.fake_llm
society = base.society
pytestmark = pytest.mark.integration
YEAR = 365 * 1440
LIFE = "她靠修船攒下了第一套测绘工具。"
KEEP = {"action": "坚持", "why": "按原定打算办事", "life": LIFE}


def enable(s, **opts):
    return setup(
        s,
        **{
            "adaptive": True,
            "profiles": PEOPLE,
            "scene_minutes": 0,
            "long_reviews": 2,
            **opts,
        },
    )


def perform(s, key):
    res = s.client.post(
        s.url + "/game",
        headers=s.h,
        json={"rev": game(s)["rev"], "op": "act", "action": key},
    )
    assert res.is_success, res.text[:200]
    return res.json()["data"]


@pytest.mark.parametrize("use_game", [False, True])
def test_only_met_character_gets_their_own_interval(society, use_game):
    s = society(game=RULES if use_game else False)
    assert enable(s)["settings"]["on_contact"]
    say(s, "我问弥音，最近好吗？")
    first = plan(s, "弥音")["seen"]
    assert first == 480 and plan(s, "越川")["seen"] is None
    assert len(say(s, "我闭关三年。")) == 1
    assert not panel(s)["log"] and not s.facts() and not ledger(s)["memories"]
    assert panel(s)["clock"]["time"] == first + YEAR * 3
    assert plan(s, "弥音")["seen"] == first and not plan(s, "越川")["progress"]
    if use_game:
        assert set(game(s)["state"]["npc_clock"]["people"]) == {"弥音"}
    calls = say(s, "我再次见到弥音，问她这几年过得如何？", KEEP)
    assert len(calls) == 2 and "3年" in full(calls[0]) and "重逢" in full(calls[0])
    assert LIFE in full(calls[1]) and "老练多疑" in full(calls[0])
    assert not any("凿沉旧船" in full(c) for c in calls)
    assert panel(s)["clock"]["time"] == first + YEAR * 3 == plan(s, "弥音")["seen"]
    assert plan(s, "越川")["seen"] is None
    assert {e["who"] for e in s.facts()} == {"弥音"}
    assert len(say(s, "我继续问她。")) == 1
    assert len(panel(s)["clock"]["reviews"]) == 1
    say(s, "我等了两天。")
    later = say(s, "我问越川，你还好吗？", KEEP)
    assert len(later) == 2 and "3年2天" in full(later[0])
    assert "老练多疑" not in full(later[0]) and plan(s, "弥音")["absent"] == "2天"
    assert plan(s, "孟雨")["seen"] is None


def test_location_alone_does_not_wake_anyone_and_direct_talk_singles_out_one(society):
    s = society(game=RULES)
    enable(s)
    before = len(s.fake["requests"])
    for act in ("go:pier", "wait:day", "wait:day"):
        g = perform(s, act)
        assert not g["state"].get("npc_clock", {}).get("people")
    t = perform(s, "talk:a")
    assert plan(s, "弥音")["progress"] == 100
    assert set(t["state"]["npc_clock"]["people"]) == {"弥音"}
    assert not s.facts() and not ledger(s)["memories"]
    assert len(s.fake["requests"]) == before


def test_no_contact_no_offscreen_secret_or_accidental_wake(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我只告诉弥音一个秘密：" + TRUE + "。不要告诉越川。")
    assert plan(s, "越川")["seen"] is None
    for text in (
        "我闭关三年。",
        "如果我去找越川会怎样？",
        "我不去找孟雨。",
        "我独自看海。",
    ):
        assert len(say(s, text)) == 1
    assert plan(s, "越川")["seen"] is None
    assert plan(s, "孟雨")["seen"] is None
    assert all(x["who"] == "弥音" for x in s.facts())
    assert not ledger(s)["memories"]
    calls = say(s, "我问越川最近发生了什么？", KEEP)
    assert not any(TRUE in full(c) for c in calls)
    assert plan(s, "弥音")["progress"] == 0


def test_delayed_reunion_replay_save_restore_and_branch(society):
    s = society(game=RULES)
    enable(s, profiles=CAST)
    say(s, "我等了十天。")
    s.cmd("save", "1")
    calls = say(s, "我拜访弥音。", choice("调整", NEW, life=LIFE))
    assert len(calls) == 2 and NEW["goal"] in full(calls[-1])
    snapshot = panel(s)["clock"]
    assert plan(s, "弥音")["legacy"] == [NEW["goal"]]
    assert plan(s, "越川")["seen"] is None and plan(s, "越川")["stage"] == 0
    assert any(p["name"] == NEW["place"] for p in game(s)["world"]["map"].values())
    s.cmd("save", "2")
    assert len(say(s, "", path="/regenerate")) == 1
    assert panel(s)["clock"] == snapshot
    say(s, "我去拜访孟雨。", KEEP)
    twin = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    assert panel(Story(s.client, s.user, FakeAdapter, twin))["clock"] == snapshot
    s.cmd("load", "1")
    assert plan(s, "弥音")["seen"] is None and not s.facts()
    s.cmd("load", "2")
    assert panel(s)["clock"] == snapshot


def test_new_discovery_is_not_older_than_its_first_appearance(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我闭关三年。")
    say(
        s,
        "我在这里观察街道。",
        reply=reply([{"kind": "npc", "name": "阿荇", "role": "守灯人", "at": "客栈"}]),
    )
    assert any(x["name"] == "阿荇" for x in game(s)["state"]["discoveries"])
    assert len(say(s, "我问阿荇，你是谁？")) == 1
    say(s, "我等待两天。")
    calls = say(s, "我问阿荇，这几天过得怎样？", KEEP)
    assert "2天" in full(calls[0]) and "3年" not in full(calls[0])
    assert plan(s, "孟雨")["seen"] is None


def test_ordinary_life_is_kept_when_goal_is_invalid(society):
    s = society(game=RULES)
    enable(s, profiles=CAST)
    say(s, "我闭关三年。")
    bad = choice("调整", {**NEW, "hours": -1}, life=LIFE + "航线图始终未送到驿站。")
    calls = say(s, "我去找弥音。", bad)
    assert LIFE in full(calls[-1]) and "始终未送到" not in full(calls[-1])
    assert plan(s, "弥音")["source"] == "作者" and game(s)["facts"]["project.a"]
    assert panel(s)["clock"]["reviews"][0]["method"] == "经历有效 · 计划回退"
    assert not any(LIFE in e["text"] for e in game(s)["state"]["news"])
    assert LIFE not in full(
        say(s, "我问越川最近好吗？", {"action": "坚持", "why": "继续工作"})[0]
    )


def test_presence_does_not_disable_interactions_between_two_people_actually_met(
    society,
):
    s = society()
    enable(s)
    say(s, "我只告诉弥音一个秘密：" + TRUE + "。")
    say(s, "我等待三天。")
    calls = say(s, "我约弥音和越川见面。", base.decide("转告"))
    assert len(calls) == 2 and TRUE in full(calls[0]) and "孟雨" not in full(calls[0])
    assert any(e["who"] == "越川" and TRUE in e["text"] for e in s.facts())
    assert plan(s, "孟雨")["seen"] is None
    assert not ledger(s, "孟雨")["memories"]
    assert len(say(s, "", path="/regenerate")) == 1


def test_quiet_jump_does_not_ask_for_or_accept_invented_npcs(society):
    s = society(game=RULES)
    enable(s)
    calls = say(s, "我独自看书。")
    calls = say(
        s,
        "我闭关三年。",
        reply=reply(
            [{"kind": "npc", "name": "无关者", "role": "守灯人", "at": "客栈"}]
        ),
    )
    assert len(calls) == 1 and not game(s)["state"].get("discoveries")
    assert not game(s)["state"]["npc_clock"].get("people")
    assert all(p["seen"] is None for p in panel(s)["clock"]["plans"])


def test_rejected_reply_does_not_consume_personal_time(society):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    before = panel(s)["clock"]
    s.fake.update(stream=[])
    r = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我去拜访弥音。"}
    )
    assert "error" in dict(parse_sse(r.text))
    assert panel(s)["clock"] == before
    assert len(say(s, "我去拜访弥音。", KEEP)) == 2
