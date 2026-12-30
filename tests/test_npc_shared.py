"""共同亲历必须在另一人出场前落账，但不得让另一人的生活提前运行。"""

import json

import pytest

from app.narrative.context_manager import estimate_tokens
from tests import test_npc_social as base
from tests.test_branch import fork
from tests.test_narrative import FakeAdapter, parse_sse
from tests.test_npc_presence import KEEP, LIFE, YEAR, enable, plan
from tests.test_npc_social import TRUE, full, ledger, say
from tests.test_story_memory import Story

client = base.client
user = base.user
fake_llm = base.fake_llm
society = base.society
pytestmark = pytest.mark.integration

WHAT = "在松湾一起救起搁浅的渔船"
WHY = "我想独占家族的继承权"
EVENT = {"with": ["越川"], "days_ago": 730, "event": WHAT}


def episode(*items, life=LIFE):
    return {**KEEP, "life": life, "why": WHY, "shared": list(items)}


def joint(s):
    return [r for r in s.facts() if r["kind"] == "共同经历"]


@pytest.mark.parametrize("has_map", [True, False])
def test_actors_share_only_the_actual_event(society, has_map):
    s = society(game=has_map)
    enable(s)
    say(s, "我只告诉弥音一个秘密：" + TRUE)
    assert len(say(s, "我闭关三年。")) == 1
    initial = plan(s, "越川")
    calls = say(s, "我问弥音，三年间过得怎样？", episode(EVENT))
    assert len(calls) == 2 and WHAT in full(calls[-1])
    assert plan(s, "越川") == initial and not ledger(s, "越川")["memories"]
    facts = joint(s)
    assert {f["who"] for f in facts} == {"弥音", "越川"}
    assert len(facts) == 2 and len({f["event_id"] for f in facts}) == 1
    assert all(f["minute"] == 480 + YEAR and f["text"] == WHAT for f in facts)
    assert all(set(f["participants"]) == {"弥音", "越川"} for f in facts)
    assert WHY not in str(facts) and LIFE not in str(facts) and TRUE not in str(facts)
    timeline = ledger(s, "越川")["shared"]
    assert len(timeline) == 1 and timeline == ledger(s, "弥音")["shared"]
    assert not ledger(s, "孟雨")["shared"]
    assert "第366日" in timeline[0]["date"]
    say(s, "我等待十天。")
    calls = say(
        s,
        "我问越川，还有过去的事吗？",
        {**KEEP, "life": "他从未见过弥音。如今他练会了潜水。"},
    )
    assert len(calls) == 2 and all(
        WHAT in full(c) and "第366日" in full(c) for c in calls
    )
    assert "2年10天前" in full(calls[0]) and "3年10天" in full(calls[0])
    assert all(
        WHY not in full(c) and TRUE not in full(c) and LIFE not in full(c)
        for c in calls
    )
    assert "他从未见过弥音" not in full(calls[-1])
    assert not any("他从未见过弥音" in r["text"] for r in s.facts())
    assert WHAT in full(say(s, "我继续问他。")[-1])
    outsider = say(
        s,
        "我问孟雨，你还记得有关他们的事吗？",
        {**KEEP, "life": "她在港口学会了系缆。"},
    )
    assert all(WHAT not in full(c) and WHY not in full(c) for c in outsider)
    assert len(joint(s)) == 2


@pytest.mark.parametrize("source", ["life", "正文"])
def test_clear_joint_sentence_is_also_observed_without_extra_call(society, source):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    sentence = "两年前，弥音和越川在松湾一起救起搁浅的渔船。"
    calls = say(
        s,
        "我见到弥音。",
        episode(life=sentence + LIFE if source == "life" else LIFE),
        reply=sentence if source == "正文" else "弥音跑下石阶。",
    )
    assert len(calls) == 2
    assert len(joint(s)) == 2
    assert all(WHAT in f["text"] and LIFE not in f["text"] for f in joint(s))
    assert not plan(s, "越川")["seen"]
    assert WHAT in full(say(s, "我问越川有关弥音的事。", KEEP)[0])


@pytest.mark.parametrize(
    "bad",
    [
        dict(EVENT, days_ago=1200),
        dict(EVENT, days_ago=-1),
        dict(EVENT, days_ago=True),
        dict(EVENT, event="据说他们曾一起修水车"),
        dict(EVENT, event="弥音心想要和越川一起去码头"),
        dict(EVENT, event="把暗号告诉越川"),
        dict(EVENT, event="孟雨也一起去了"),
        dict(EVENT, wrong=1),
        {"with": ["陌生人"], "days_ago": 90, "event": WHAT},
    ],
)
def test_invalid_sharing_keeps_valid_personal_life(society, bad):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    calls = say(
        s, "我见到弥音。", episode(bad), reply="听说两年前弥音和越川一起修水车。"
    )
    assert LIFE in full(calls[-1]) and not joint(s)
    assert not plan(s, "越川")["seen"]


@pytest.mark.parametrize("after", ["至今还留着一枚木楔", "弥音至今留着一枚木楔"])
def test_present_day_epilogue_is_not_a_shared_historical_fact(society, after):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    say(s, "我见到弥音。", episode(dict(EVENT, event=f"{WHAT}，{after}。")))
    assert ledger(s, "越川")["shared"][0]["text"] == WHAT
    assert ledger(s, "弥音")["shared"] == ledger(s, "越川")["shared"]


def test_only_joint_actions_are_recorded(society):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    say(
        s,
        "我见到弥音。",
        episode(life="两年前，越川和孟雨一起造了小船。"),
        reply="两年前，弥音和越川一起修桥？一年前，弥音看见越川和孟雨一起摆渡。",
    )
    assert not joint(s)


def test_past_seen_and_canonical_collision(society):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    say(s, "我见到越川。", KEEP)
    say(s, "我等十天。")
    say(s, "我去找弥音。", episode(EVENT, dict(EVENT, days_ago=2)))
    assert len(joint(s)) == 2 and joint(s)[0]["minute"] == 480 + 3 * YEAR + 8 * 1440
    say(s, "我去找孟雨。", episode(dict(EVENT, days_ago=2, event="一起在另一地露营")))
    assert len(joint(s)) == 2 and not ledger(s, "孟雨")["shared"]


def test_replay_save_branch_and_failed_reply(society):
    s = society(game=True)
    enable(s)
    say(s, "我闭关三年。")
    s.cmd("save", "1")
    s.fake.update(stream=[], content=json.dumps(episode(EVENT), ensure_ascii=False))
    failure = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我见到弥音。"}
    )
    assert "error" in dict(parse_sse(failure.text)) and not joint(s)
    say(s, "我见到弥音。", episode(EVENT, EVENT))
    old = ledger(s, "越川")["shared"]
    assert len(old) == 1
    s.cmd("save", "2")
    assert len(say(s, "", path="/regenerate")) == 1
    assert ledger(s, "越川")["shared"] == old and len(joint(s)) == 2
    say(s, "我问越川，好久不见。", KEEP)
    twin = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    branch = Story(s.client, s.user, FakeAdapter, twin)
    assert ledger(branch, "越川")["shared"] == old
    s.cmd("load", "1")
    assert not joint(s) and not ledger(s, "越川")["shared"]
    assert ledger(branch, "越川")["shared"] == old
    s.cmd("load", "2")
    assert ledger(s, "越川")["shared"] == old
    assert s.client.delete(
        s.link + "/" + str(joint(s)[0]["id"]), headers=s.h
    ).is_success
    assert not joint(s) and ledger(branch, "越川")["shared"] == old


def test_two_contacts_same_response_share_before_commit(society, monkeypatch):
    s = society()
    enable(s)
    say(s, "我闭关三年。")
    original = FakeAdapter.chat
    replies = iter([episode(EVENT), KEEP])

    def scripted(self, req):
        s.fake["content"] = json.dumps(next(replies), ensure_ascii=False)
        return original(self, req)

    monkeypatch.setattr(FakeAdapter, "chat", scripted)
    calls = say(s, "我约弥音和越川见面。")
    assert len(calls) == 3 and WHAT in full(calls[1])
    assert estimate_tokens(full(calls[1])) <= 1600
    assert len(joint(s)) == 2 and len(ledger(s, "越川")["shared"]) == 1
    assert plan(s, "孟雨")["seen"] is None


def test_naming_another_person_does_not_wake_them_and_retrieval_is_bounded(society):
    from sqlalchemy import insert

    from app.db.models import NpcTurn, StoryFact

    s = society()
    enable(s)
    say(s, "我闭关三年。")
    say(s, "我问弥音，三年过得如何？", episode(EVENT))
    first = plan(s, "弥音")["seen"]
    with base.helpers.session_scope() as db:
        turn = db.get(NpcTurn, s.mid)
        people = json.dumps(["弥音", "越川"], ensure_ascii=False)
        rows = [
            dict(
                session_id=s.sid,
                reply_id=s.mid,
                player_id=turn.player_id,
                stamp=turn.stamp,
                kind="共同经历",
                status="已确认",
                origin=f"event{i}",
                topic=f"topic{i}{actor}",
                actor=actor,
                participants_json=people,
                occurred_minute=first - 1200 + i,
                detail=f"一起核对第{i}张船单",
                speaker="共同亲历",
                evidence="一张船单",
            )
            for i in range(1000)
            for actor in ["越川", "弥音"]
        ]
        db.execute(insert(StoryFact), rows)
    say(s, "我等待十天。")
    calls = say(s, "我问越川，你和弥音在松湾一起做过什么？", KEEP)
    assert len(calls) == 2 and all(WHAT in full(req) for req in calls)
    assert len(json.loads(calls[0].messages[-1].content)["已确认共同经历"]) <= 3
    assert all(full(req).count(WHAT) == 1 for req in calls)
    assert estimate_tokens(full(calls[0])) <= 1600
    dated = say(s, "我问越川，两年前你和弥音干了什么？")
    assert len(dated) == 1 and full(dated[0]).count(WHAT) == 1
    assert plan(s, "弥音")["seen"] == first
    assert plan(s, "孟雨")["seen"] is None


def test_multi_party_time_index_and_forget_then_regenerate(society):
    s = society()
    enable(s)
    say(s, "我闭关了三年。")
    say(s, "我遇到弥音。", episode({**EVENT, "with": ["越川", "孟雨"]}))
    assert len(joint(s)) == 3 and len({f["event_id"] for f in joint(s)}) == 1
    assert all(plan(s, a)["seen"] is None for a in ("越川", "孟雨"))
    assert s.client.delete(
        s.link + "/" + str(joint(s)[0]["id"]), headers=s.h
    ).is_success
    assert not joint(s)
    assert len(say(s, "", path="/regenerate")) == 1
    assert not joint(s)
