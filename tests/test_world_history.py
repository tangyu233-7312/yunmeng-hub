"""同一件事的日期、当事人和公共结果在不同出场顺序下保持一致。"""

import json

import pytest

from app.narrative.context_manager import estimate_tokens
from tests import test_npc_social as base
from tests.test_branch import fork
from tests.test_narrative import FakeAdapter, parse_sse
from tests.test_npc_presence import KEEP, enable, perform, plan
from tests.test_npc_shared import episode
from tests.test_npc_social import full, game, ledger, panel, say
from tests.test_story_memory import Story

client = base.client
user = base.user
fake_llm = base.fake_llm
society = base.society
pytestmark = pytest.mark.integration

REPAIR = {"with": ["越川"], "days_ago": 730, "event": "两人合力修好了北湾栈桥"}
RULES = {
    "open_world": True,
    "start": "home",
    "places": {
        "home": {"name": "南镇", "routes": {"pier": {}}},
        "pier": {"name": "北湾", "routes": {"home": {}}},
    },
    "landmarks": {"pierbridge": {"place": "pier", "name": "栈桥", "initial": "损毁"}},
    "actions": {
        "cross": {
            "label": "过桥",
            "when": {"landmark.pierbridge": "完好", "location": "pier"},
        },
        "storm": {
            "label": "引来风暴",
            "minutes": 60,
            "success": {"landmarks": {"pierbridge": "损毁"}},
        },
    },
}


def history(s):
    return panel(s)["world_history"]


def patch(s):
    return ledger(s, "越川")["shared"]


def repair(s, item=REPAIR):
    return say(s, "我去找弥音，听她讲讲这些年。", episode(item))


@pytest.mark.parametrize("with_map", [False, True])
def test_retroactive_work_is_visible_on_arrival_without_authors(with_map, society):
    s = society(game=RULES if with_map else False)
    enable(s)
    say(s, "我闭关三年。")
    calls = repair(s)
    assert len(calls) == 2
    assert not plan(s, "越川")["seen"]
    rows = history(s)
    assert len(rows) == 1 and rows[0]["date"].startswith("第366日")
    assert (
        rows[0]["site"] == "北湾"
        and rows[0]["name"] == "栈桥"
        and rows[0]["state"] == "完好"
    )
    assert "弥音" not in str(rows) and "越川" not in str(rows)
    if with_map:
        assert not game(s)["world"]["local_history"]
        view = perform(s, "go:pier")
        assert view["world"]["local_history"] == rows
        assert view["facts"]["landmark.pierbridge"] == "完好"
        assert any(a["id"] == "cross" for a in view["actions"])
        calls = say(s, "我四下看看。")
    else:
        calls = say(s, "我来到北湾，环顾四周。")
    assert len(calls) == 1
    text = full(calls[0])
    assert "栈桥" in text and "完好" in text and "第366日" in text
    assert REPAIR["event"] not in text and not plan(s, "越川")["seen"]
    calls = say(s, "我问越川，当初你和弥音一起做了什么？", KEEP)
    assert len(calls) == 2 and all(REPAIR["event"] in full(c) for c in calls)
    assert estimate_tokens(full(calls[0])) < 1600


@pytest.mark.parametrize(
    "when,observed,accepted,current",
    [
        ("两年", "你看到北湾栈桥仍然残破。", False, "损毁"),
        ("两年", "洪水冲毁了北湾栈桥。", True, "损毁"),
        ("两年", "北湾栈桥完好无损。", True, "完好"),
        ("十天", "北湾栈桥还是坏的。", True, "完好"),
        ("两年", "北湾起了雾。", True, "完好"),
        ("两年", "南镇的栈桥破损。", True, "完好"),
    ],
)
def test_earlier_visits_constrain_both_participants(
    society, when, observed, accepted, current
):
    s = society()
    enable(s)
    say(s, "我等待" + when + "。")
    say(s, "我观察附近环境。", reply=observed)
    say(s, "我等待一年。" if when == "两年" else "我等待三年。")
    calls = say(s, "我问弥音，北湾有什么变化？", episode(REPAIR))
    assert bool(patch(s)) == accepted
    assert bool(ledger(s, "弥音")["shared"]) == accepted
    if not accepted:
        assert "损毁" in full(calls[0]) and "第731日" in full(calls[0])
        assert REPAIR["event"] not in full(calls[-1])
    rows = [r for r in history(s) if r["site"] == "北湾"]
    assert rows[0]["state"] == current
    if "洪水" in observed:
        assert [x["state"] for x in rows] == ["损毁", "完好"]
        text = full(say(s, "北湾栈桥现在怎样？")[0])
        assert "损毁" in text and "完好" not in text


@pytest.mark.parametrize(
    "text",
    [
        "传闻两人修好了北湾栈桥。",
        "北湾栈桥修好了吗？",
        "他们正准备修好北湾栈桥。",
        "北湾栈桥的修复失败了。",
        "两人合力抢修北湾栈桥。",
        "「我修好了北湾栈桥。」",
        "如果北湾栈桥修好就好了。",
        "这座栈桥两年前已经修好了。",
    ],
)
def test_story_is_not_automatically_an_observation(society, text):
    s = society()
    enable(s)
    say(s, "我修好了北湾栈桥。", reply=text)
    assert not history(s)


def test_solo_work_and_nonstandard_subject_are_independent_of_profile(society):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    item = {
        **REPAIR,
        "event": "两人在南镇修好了云气调节仪",
        "change": {"at": "南镇", "name": "云气调节仪", "state": "完好"},
    }
    calls = say(
        s, "我遇见弥音。", episode(item, life="一年前，弥音重新点亮了北湾灯塔。")
    )
    assert len(calls) == 2
    assert [(e["site"], e["name"], e["state"]) for e in history(s)] == [
        ("北湾", "灯塔", "点亮"),
        ("南镇", "云气调节仪", "完好"),
    ]
    assert len(patch(s)) == 1 and "灯塔" not in str(patch(s))
    assert "继承权" not in str(history(s))
    assert not plan(s, "越川")["seen"]


@pytest.mark.parametrize(
    "change",
    [
        {"at": "南镇", "name": "栈桥", "state": "完好"},
        {"at": "北湾", "name": "栈桥", "state": "无限金钱"},
        {"at": "北湾", "name": "栈桥", "state": "完好", "vars": {"money": 1000}},
        {"at": "北湾", "name": "栈桥", "state": "损毁"},
        False,
    ],
)
def test_disallow_unsubstantiated_updates(society, change):
    s = society(game=RULES)
    enable(s)
    say(s, "我闭关三年。")
    repair(s, {**REPAIR, "change": change})
    assert not history(s) and not patch(s)
    assert game(s)["facts"]["landmark.pierbridge"] == "损毁"


def test_persistence_atomicity_and_explicit_rule_transitions(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我闭关三年。")
    s.cmd("save", "1")
    s.fake.update(stream=[], content=json.dumps(episode(REPAIR), ensure_ascii=False))
    failure = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我见到弥音。"}
    )
    assert "error" in dict(parse_sse(failure.text)) and not history(s)
    repair(s)
    old = history(s)
    assert old and len(say(s, "", path="/regenerate")) == 1
    assert history(s) == old
    s.cmd("save", "2")
    view = perform(s, "storm")
    assert view["facts"]["landmark.pierbridge"] == "损毁"
    assert [e["state"] for e in history(s)] == ["损毁", "完好"]
    say(s, "天空怎么样？")
    twin = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    branch = Story(s.client, s.user, FakeAdapter, twin)
    assert history(branch) == history(s)
    s.cmd("load", "1")
    assert not history(s) and not patch(s)
    s.cmd("load", "2")
    assert history(s) == old
    fact = next(r for r in s.facts() if r["kind"] == "共同经历")
    assert s.client.delete(s.link + "/" + str(fact["id"]), headers=s.h).is_success
    assert not history(s) and game(s)["facts"]["landmark.pierbridge"] == "损毁"
    assert len(history(branch)) == 2


def test_arrival_locks_only_what_the_map_showed_without_a_prompt(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我等待两年。")
    assert not history(s) and not game(s)["world"]["local_history"]
    arrived = perform(s, "go:pier")
    assert arrived["world"]["local_history"][0]["state"] == "损毁"
    assert history(s)[0]["source"] == "到访"
    assert game(s)["world"]["local_history"] and len(history(s)) == 1
    perform(s, "go:home")
    say(s, "我等待一年。")
    calls = repair(s)
    data = json.loads(calls[0].messages[-1].content)
    assert any(x[1:] == ["北湾", "栈桥", "损毁", "到访"] for x in data["地点沿革"])
    assert not patch(s)
    assert game(s)["facts"]["landmark.pierbridge"] == "损毁"
    # 同一个地点从未在地图展示过的对象仍然允许补写。
    say(s, "我见到了孟雨。", episode({**REPAIR, "event": "两人修好了北湾风车"}))
    assert patch(s)[0]["text"] == "两人修好了北湾风车"
    assert {e["name"] for e in perform(s, "go:pier")["world"]["local_history"]} == {
        "栈桥",
        "风车",
    }


def test_private_claim_and_current_conditions_do_not_leak(society):
    s = society()
    enable(s)
    say(s, "我只告诉弥音一个秘密：北湾栈桥已修好。", reply="北湾栈桥已经修好。")
    assert history(s) == []
    say(s, "我等待两年。")
    say(s, "我观察北湾。", reply="眼前北湾的灯塔依旧亮着。")
    assert history(s)[0]["state"] == "点亮"
    say(s, "我等待一年。")
    say(
        s,
        "我问弥音，过去一年有什么变化？",
        {**KEEP, "life": "两年前，弥音熄灭了北湾灯塔。她学会了游泳。"},
    )
    assert all(r["state"] == "点亮" for r in history(s))
    assert all("熄灭" not in f["text"] for f in s.facts())


def test_long_history_does_not_grow_model_payload(society):
    from sqlalchemy import insert
    from app.db.models import NpcTurn, WorldChange

    s = society()
    enable(s)
    say(s, "我闭关三年。")
    with base.helpers.session_scope() as db:
        turn = db.get(NpcTurn, s.mid)
        db.execute(
            insert(WorldChange),
            [
                dict(
                    session_id=s.sid,
                    reply_id=s.mid,
                    stamp=turn.stamp,
                    minute=1000 + i,
                    site="北湾",
                    subject=f"第{i}号驿站" if i else "栈桥",
                    status="营业" if i else "完好",
                    source="目击",
                )
                for i in range(1201)
            ],
        )
    calls = say(s, "我问弥音，北湾栈桥现在怎么样？", KEEP)
    assert len(calls) == 2
    data = json.loads(calls[0].messages[-1].content)
    details = data["地点沿革"]
    assert len(details) <= 4 and details[0][2] == "栈桥"
    assert (
        estimate_tokens(json.dumps(details, ensure_ascii=False, separators=(",", ":")))
        <= 150
    )
    assert estimate_tokens(full(calls[0])) <= 1600
    rendered = full(calls[1])
    assert "栈桥" in rendered and rendered.count("号驿站") <= 4
    assert len(history(s)) == 20


def test_meeting_beside_a_bridge_is_not_a_change_to_the_bridge(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我闭关三年。")
    repair(
        s,
        {
            **REPAIR,
            "event": "在北湾栈桥旁遇见越川，越川替她包扎了伤口",
            "change": {"at": "北湾", "name": "栈桥", "state": "损毁"},
        },
    )
    assert not history(s)
    assert "包扎了伤口" in patch(s)[0]["text"]


def test_stale_background_cannot_override_player_observation(society):
    old = "两年前与越川合力修好了北湾栈桥。"
    profiles = [{**base.PEOPLE[0], "personality": "珍惜友情。" + old}, *base.PEOPLE[1:]]
    s = society(game=RULES)
    enable(s, profiles=profiles)
    say(s, "我等两年。")
    perform(s, "go:pier")
    perform(s, "go:home")
    say(s, "我等待一年。")
    calls = repair(s)
    assert all(old not in full(r) for r in calls)
    assert all("第731日" in full(r) and "损毁" in full(r) for r in calls)
    assert "珍惜友情" in full(calls[0])
    assert old in panel(s)["settings"]["profiles"][0]["personality"]
    assert not patch(s)


def test_finished_project_applies_only_once_at_its_actual_date(society):
    profiles = [
        {
            **base.PEOPLE[0],
            "project": {"hours": 4, "stages": ["测量风向", "修复北湾栈桥"]},
        },
        *base.PEOPLE[1:],
    ]
    s = society(game=RULES)
    enable(s, profiles=profiles, life="rules")
    say(s, "我等四个小时。")
    say(s, "我遇到弥音。")
    assert not history(s)
    say(s, "我等十二个小时。")
    say(s, "我遇到弥音。")
    assert game(s)["facts"]["landmark.pierbridge"] == "完好"
    assert history(s) == [
        {
            "site": "北湾",
            "name": "栈桥",
            "state": "完好",
            "date": "第1日 16:00",
            "source": "完工",
        }
    ]
