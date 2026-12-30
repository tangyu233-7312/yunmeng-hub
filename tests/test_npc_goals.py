"""自主目标只消费本人的资料，改变时间线而不替作者履约。"""

import json

import pytest

from tests import test_npc_social as base
from tests.test_branch import fork
from tests.test_narrative import FakeAdapter
from tests.test_npc_clock import CAST, RULES, events, plan
from tests.test_npc_social import PEOPLE, TRUE, full, game, panel, say, setup
from tests.test_story_memory import Story

client = base.client
user = base.user
fake_llm = base.fake_llm
society = base.society
pytestmark = pytest.mark.integration

WHY = "怕船主借债要挟我"
NEW = {
    "goal": "修建信号塔",
    "hours": 2,
    "stages": ["烧制塔砖", "点亮塔灯"],
    "place": "雾湾信号塔",
}
LATER = {
    "goal": "培养领航员",
    "hours": 10,
    "stages": ["开设海图学堂", "招收第一批学生"],
}


def enable(s, **opts):
    # 本组特意检验未见面时也会执行的并行模式。
    setup(s, **{"adaptive": True, "on_contact": False, "profiles": CAST, **opts})


def choice(action="调整", plan=NEW, **extra):
    return {"action": action, "why": WHY, "plan": plan, **extra}


def review(s):
    return panel(s)["clock"]["reviews"][0]


@pytest.mark.parametrize("with_map", [True, False])
def test_abandonment_does_not_fulfil_original_and_can_change_mind_later(
    society, with_map
):
    s = society(game=RULES if with_map else False)
    enable(s, profiles=[{**CAST[0], "secret": TRUE}, *CAST[1:]])
    if with_map:
        s.cmd("save", "1")
    calls = say(s, "我睡了一觉。", choice("放弃"))
    assert len(calls) == 2
    assert all(
        t in full(calls[0])
        for t in ("老练多疑", "收回祖传海图", "交出航图", "昔日合伙人")
    )
    assert all(
        t not in full(calls[0]) for t in (TRUE, "凿沉旧船", "藏起凿沉旧船的证据")
    )
    assert WHY not in full(calls[-1]) and TRUE not in full(calls[-1])
    first = panel(s)["clock"]
    assert review(s)["action"] == "放弃" and review(s)["method"] == "AI"
    assert plan(s, "弥音")["legacy"] == [NEW["goal"]]
    assert plan(s, "越川")["stage"] == 0 and "改道" in plan(s, "越川")["status"]
    if with_map:
        g = game(s)
        assert not g["facts"]["project.a"] and g["facts"]["abandoned.a"] == 1
        assert g["facts"]["achievements.a"] == 1
        assert any(d["name"] == "雾湾信号塔" for d in g["state"]["discoveries"])
        s.cmd("save", "2")
    assert len(say(s, "", path="/regenerate")) == 1
    assert panel(s)["clock"] == first
    other = say(s, "我闭关一年。", choice("调整", LATER))
    assert (
        "前置情况" in full(other[0])
        and "无法接力" in full(other[0])
        and WHY not in full(other[0])
    )
    assert review(s)["actor"] == "越川" and plan(s, "越川")["goal"] == LATER["goal"]
    twin = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    assert panel(Story(s.client, s.user, FakeAdapter, twin))["clock"] == first
    if with_map:
        s.cmd("load", "1")
        assert not panel(s)["clock"]["reviews"] and not game(s)["state"].get(
            "discoveries"
        )
        s.cmd("load", "2")
        assert panel(s)["clock"] == first
        assert any(d["name"] == "雾湾信号塔" for d in game(s)["state"]["discoveries"])


def test_finish_original_then_launch_two_new_goals_at_correct_times(society):
    s = society(game=RULES)
    enable(s)
    say(s, "我闭关三年。", choice("接续", next=LATER))
    assert review(s)["action"] == "接续"
    history = [e for e in events(s) if e["actor"] == "弥音"]
    assert [e["time"] for e in history if e["kind"] == "接续"] == [720, 960]
    assert plan(s, "弥音")["legacy"] == [NEW["goal"], LATER["goal"]]
    assert game(s)["facts"]["project.a"] and game(s)["facts"]["project.b"]
    assert (
        game(s)["facts"]["stage.a"] == 2 and game(s)["facts"]["goal.a"] == LATER["goal"]
    )
    assert game(s)["facts"]["achievements.a"] == 3
    prompt = full(say(s, "我问弥音，这些年过得怎样？")[-1])
    assert LATER["goal"] in prompt and NEW["goal"] in prompt
    assert WHY in prompt
    assert WHY not in full(say(s, "我问越川，弥音以前做了什么？")[-1])


def test_unassigned_actor_can_make_a_new_goal_using_own_memory(society):
    s = society()
    enable(s, profiles=PEOPLE)
    s.mode("smart")
    promise = {
        "who": "弥音",
        "kind": "约定",
        "quote": "和我约好初一在北桥碰面",
        "text": "玩家和弥音约定初一在北桥碰面",
        "status": "待履行",
    }
    s.say("我和弥音约定见面。", "弥音和我约好初一在北桥碰面。", [promise])
    s.mode("off")
    calls = say(s, "我等候四小时。", choice("制定"))
    assert "北桥" in full(calls[0])
    assert plan(s, "弥音")["source"] == "AI"
    assert plan(s, "弥音")["stage"] == 2


def test_abandon_without_replacement_pauses_and_can_restart(society):
    s = society()
    enable(s, profiles=[CAST[0]], links=[])
    say(s, "我等待一天。", choice("放弃", None))
    assert plan(s, "弥音")["source"] == "暂停"
    assert plan(s, "弥音")["stage"] == 0
    say(s, "我等待一天。", choice("制定"))
    assert plan(s, "弥音")["goal"] == NEW["goal"]


@pytest.mark.parametrize(
    "bad",
    [
        choice("放弃", None),
        choice("接续", dict(NEW, hours=-1)),
        choice("接续", dict(NEW, goal="秘密口令")),
        {**choice("接续"), "money": 1000},
        "{}{}",
    ],
)
def test_policy_and_invalid_response_fall_back(society, bad):
    s = society()
    enable(
        s,
        profiles=[
            {**CAST[0], "goal_policy": "finish"},
            {**CAST[1], "goal_policy": "fixed"},
        ],
        links=[],
    )
    say(s, "我等四小时", bad)
    assert review(s)["method"] == "规则回退"
    assert plan(s, "弥音")["stage"] == 2 and not plan(s, "弥音")["queued"]


def test_project_works_for_years_before_its_landmark_opens(society):
    s = society(game=RULES)
    enable(s, profiles=[{**PEOPLE[0], "goal_policy": "finish"}], links=[])
    new = {
        "goal": "创办飞行学校",
        "landmark": "沙隼飞行学堂",
        "total_days": 1095,
        "stages": ["打地基", "竖校舍", "迎来首届学员"],
    }
    say(s, "我闭关一年", choice("制定", new, why="有心办学，" * 35))
    assert plan(s, "弥音")["stage"] == 1
    early = game(s)
    assert all(
        item["kind"] != "place" for item in early["state"].get("discoveries", [])
    )
    assert new["landmark"] not in {p["name"] for p in early["world"]["map"].values()}
    assert len(review(s)["why"]) <= 100
    say(s, "我闭关两年", choice("坚持", None))
    g = game(s)
    tower = next(
        k for k, v in g["world"]["map"].items() if v["name"] == new["landmark"]
    )
    assert "pier" in g["world"]["map"][tower]["routes"]
    for key in ("pier", tower, "pier"):
        g = s.client.post(
            s.url + "/game",
            json={"op": "act", "rev": g["rev"], "action": "go:" + key},
            headers=s.h,
        ).json()["data"]
        assert g["state"]["location"] == key
    assert "飞行学校" in g["world"]["people"]["a"]["goal"]


def test_mid_jump_reviews_see_events_but_do_not_predict_the_future(society):
    s = society(
        game={
            **RULES,
            "events": {
                "bridge": {
                    "title": "北桥重开",
                    "when": {"day": {"gte": 10}},
                    "effect": {"text": "北桥开通商路"},
                },
                "fire": {
                    "title": "南街失火",
                    "when": {"day": {"gte": 29}},
                    "effect": {"text": "南街突发火灾"},
                },
            },
        }
    )
    enable(s, long_reviews=2)
    calls = say(s, "我等待三十天。", choice("坚持", None))
    assert len(calls) == 3
    assert "北桥重开" not in full(calls[0]) and "北桥重开" in full(calls[1])
    assert all("南街失火" not in full(r) for r in calls[:2])
    assert game(s)["state"]["time"] == 480 + 30 * 1440 and game(s)["state"]["turn"] == 1
    assert any(e["title"] == "南街失火" for e in game(s)["state"]["news"])


def test_import_has_no_extra_cost_and_repeated_agenda_is_ignored(society):
    s = society(
        config={"adaptive": True, "life": "ai", "long_reviews": 3, "profiles": CAST}
    )
    settings = panel(s)["settings"]
    assert settings["life"] == "rules" and settings["long_reviews"] == 1
    assert len(say(s, "我闭关三年")) == 1
    t = society()
    enable(t)
    duplicate = {
        "goal": "整理潮汐记录，交出航图",
        "total_days": 3,
        "stages": ["重新查阅旧航图"],
    }
    say(t, "我等待一天。", choice("接续", duplicate))
    assert review(t)["method"] == "规则回退" and not plan(t, "弥音")["queued"]


@pytest.mark.parametrize("echo,method", [(True, "AI"), (False, "规则回退")])
def test_keeping_a_goal_can_echo_but_never_replace_steps(society, echo, method):
    s = society()
    enable(s)
    stages = CAST[0]["project"]["stages"] if echo else ["另造一座水塔"]
    say(
        s,
        "我睡一觉",
        choice("坚持", {"goal": "继续查验航图", "total_days": 30, "stages": stages}),
    )
    kept = review(s)
    assert kept["method"] == method and kept["action"] == "坚持" and "plan" not in kept
    assert plan(s, "弥音")["stage"] == 2 and plan(s, "越川")["stage"] == 2


def test_restatement_cannot_change_authored_schedule(society):
    s = society()
    p = {
        **PEOPLE[0],
        "project": {"hours": 2, "stages": ["抄出风向", "把航线图交到驿站"]},
    }
    enable(s, profiles=[p], links=[])
    say(
        s,
        "我等四小时",
        choice(
            "坚持",
            {
                "goal": "继续交图",
                "total_days": 30,
                "stages": ["抄出风向。", "将航线图交到驿站"],
            },
        ),
    )
    assert review(s)["method"] == "AI" and "plan" not in review(s)
    assert plan(s, "弥音")["stage"] == 2


def test_budget_rotation_and_rollback(society, monkeypatch):
    s = society(game=RULES)
    enable(
        s,
        long_reviews=3,
        profiles=[CAST[0], CAST[1], {**CAST[2], "goal_policy": "fixed"}],
    )
    original = FakeAdapter.chat

    def run(self, request):
        s.fake["content"] = json.dumps(
            choice("调整", NEW if "老练多疑" in full(request) else LATER),
            ensure_ascii=False,
        )
        return original(self, request)

    monkeypatch.setattr(FakeAdapter, "chat", run)
    before = game(s)["state"]
    s.fake.update(stream=[])
    s.client.post(s.url + "/stream", headers=s.h, json={"content": "我闭关三年。"})
    assert not panel(s)["clock"]["reviews"] and game(s)["state"] == before
    calls = say(s, "我闭关三年。")
    assert len(calls) == 3
    assert {r["actor"] for r in panel(s)["clock"]["reviews"]} == {"弥音", "越川"}
    assert "雾湾信号塔" in full(calls[1]) or "修建信号塔" in full(calls[1])
    assert len(say(s, "", path="/regenerate")) == 1
