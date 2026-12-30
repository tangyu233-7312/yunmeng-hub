"""人物信息边界、离场行为与回滚的接口验收。"""

import json

import pytest
from tests import test_narrative as helpers
from tests.test_narrative import make_card, make_provider, make_session, parse_sse
from tests.test_story_memory import Story
from tests.test_branch import fork

client = helpers.client
user = helpers.user
other_user = helpers.other_user
fake_llm = helpers.fake_llm
pytestmark = pytest.mark.integration

SECRET = "玄鸟冬眠四七二"
CONFIDE = "我只告诉檀七一个秘密：门锁暗号是" + SECRET + "，不要告诉白蓑。"
QUERY = "我问白蓑，檀七有没有告诉你那个秘密？"


def full(req):
    return "\n".join(m.content for m in req.messages)


def npc_settings(s, **data):
    result = s.client.put(s.url + "/npc", headers=s.h, json=data)
    assert result.is_success, result.text[:300]
    return result.json()["data"]


def panel(s):
    return s.client.get(s.url + "/npc", headers=s.h).json()["data"]


def game(s):
    return s.client.get(s.url + "/game", headers=s.h).json()["data"]


@pytest.fixture
def trip(client, user, fake_llm):
    def new(*, game=True, life="off", interval=1):
        cfg = {"isolate": True, "life": life, "interval": interval}
        if game:
            config = {
                "open_world": True,
                "start": "home",
                "places": {
                    "home": {"name": "鸣沙城", "routes": {"river": {}}},
                    "river": {
                        "name": "雨织寨",
                        "routes": {"home": {}, "port": {}},
                        "shop": {"candy": 3},
                    },
                    "port": {"name": "鲸落港", "routes": {"river": {}}},
                },
                "items": {"candy": {"name": "红糖", "price": 2}},
                "people": {
                    "tan": {"name": "檀七", "home": "home", "role": "试飞员"},
                    "bai": {"name": "白蓑", "home": "river", "role": "医者"},
                    "lu": {"name": "陆衡", "home": "river", "role": "司历"},
                },
            }
            ext = {"game": config}
        else:
            ext = {}
            cfg["cast"] = ["檀七|试飞员|鸣沙城", "白蓑|医者|鸣沙城", "陆衡|司历|鸣沙城"]
        card = make_card(client, user, extensions={"hne": {**ext, "npc_life": cfg}})
        sid = make_session(
            client,
            user,
            card["id"],
            make_provider(client, user, context_window=16384)["id"],
        )["id"]
        return Story(client, user, fake_llm, sid)

    return new


@pytest.mark.parametrize("as_game", [True, False])
def test_actual_messages_and_transfers(trip, as_game, other_user):
    from app.db.models import NarrativeSession

    s = trip(game=as_game)
    s.mode("smart")
    if as_game:
        s.cmd("save", "1")
    s.say(
        CONFIDE,
        "檀七低声重复"
        + SECRET
        + "。<state>"
        + json.dumps(
            {"线索": [SECRET], "world": [{"kind": "lore", "name": SECRET}]},
            ensure_ascii=False,
        )
        + "</state>",
    )
    assert s.facts()[0]["who"] == "檀七"
    if as_game:
        assert SECRET not in json.dumps(game(s), ensure_ascii=False)
    with helpers.session_scope() as db:
        room = db.get(NarrativeSession, s.sid)
        room.rolling_summary = "这段总结含有" + SECRET
        room.memory_anchors_json = json.dumps([SECRET])
    s.say(QUERY, "白蓑摇摇头。")
    assert all(SECRET not in full(req) for req in s.requests)
    assert panel(s)["focus"] == "白蓑"
    assert len(s.facts()) == 1
    s.say("檀七，请重复一下那个暗号。")
    assert SECRET in full(s.requests[0])
    s.say("我让陆衡把这个秘密转告白蓑。")
    assert len(s.facts()) == 1
    if as_game:
        s.say("我请檀七把秘密转告白蓑。")
        assert len(s.facts()) == 1
        s.cmd("save", "2")
    s.say("我请檀七写信把那个秘密转告给白蓑。")
    transferred = s.mid
    assert {f["who"] for f in s.facts(q=SECRET)} == {"白蓑", "檀七"}
    assert s.facts(q=SECRET)[0]["learned_from"] == "檀七"
    s.say("白蓑，你知道那个暗号吗？")
    assert SECRET in full(s.requests[0])
    s.say("陆衡，请你告诉我那个暗号。")
    assert all(SECRET not in full(req) for req in s.requests)
    assert SECRET not in json.dumps(panel(s)["log"], ensure_ascii=False)
    assert (
        s.client.get(s.url + "/npc", headers=other_user["headers"]).status_code == 404
    )
    leaf = fork(s.client, s.user, s.sid, after_message_id=transferred)["session"]["id"]
    forked = Story(s.client, s.user, helpers.FakeAdapter, leaf)
    assert panel(forked)["settings"]["isolate"]
    assert len(forked.facts(q=SECRET)) == 1
    if as_game:
        s.cmd("load", "2")
        assert {e["who"] for e in s.facts(q=SECRET)} == {"檀七"}
        s.say(QUERY)
        assert all(SECRET not in full(req) for req in s.requests)
        s.cmd("load", "1")
        assert not s.facts() and not panel(s)["log"]


def test_simulated_meeting_replay_and_rollback(trip):
    s = trip(life="rules")
    s.cmd("save", "1")
    s.say(CONFIDE, "檀七点头。")
    latest = panel(s)["log"][0]["events"][0]
    assert latest["kind"] == "会面" and {latest["actor"], latest["other"]} == {
        "白蓑",
        "陆衡",
    }
    assert {f["who"] for f in s.facts() if f["kind"] == "经历"} == {"陆衡", "白蓑"}
    assert SECRET not in str(game(s)["state"]["news"])
    s.say("", path="/regenerate")
    assert len(panel(s)["log"]) == 1 and panel(s)["log"][0]["events"][0] == latest
    s.cmd("load", "1")
    assert not panel(s)["log"] and not game(s)["state"]["news"] and not s.facts()


def test_background_ai_uses_public_data_only_and_actions_change_world(trip):
    s = trip()
    s.say(CONFIDE, "檀七收起纸条。")
    npc_settings(s, life="ai", isolate=True, interval=1)
    reply = json.dumps({"choice": 1, "detail": "去港口收集药材。"}, ensure_ascii=False)
    s.fake.update(stream=["有脚步声。"], content=reply)
    resp = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我和檀七聊天。"}
    )
    assert "done" in dict(parse_sse(resp.text))
    req = s.fake["requests"][-2]
    assert "不在场" in full(req) and SECRET not in full(req)
    person = panel(s)["log"][0]["events"][0]["actor"]
    key = {"白蓑": "bai", "陆衡": "lu"}[person]
    assert game(s)["world"]["people"][key]["where"] == "鲸落港"
    assert game(s)["facts"]["npc." + key] == "port"
    assert panel(s)["log"][0]["events"][0]["kind"] == "外出"
    s.say("我继续等候。")
    assert panel(s)["log"][0]["events"][0]["method"] == "规则回退"
    npc_settings(s, life="off", isolate=True)
    count = len(panel(s)["log"])
    s.say("我在城里走走。")
    assert len(panel(s)["log"]) == count


def test_exact_choice_is_required_before_communicating_one_of_two_secrets(trip):
    s = trip(game=False)
    s.say(CONFIDE)
    first = s.facts()[0]
    assert "不要告诉白蓑" not in first["text"]
    s.say("我只告诉檀七一个秘密：第二把钥匙在船底。")
    for phrase in (
        "我不允许檀七把这个秘密转告给白蓑。",
        "如果檀七把秘密告诉了白蓑会怎样？",
        "我请檀七把秘密转告给白蓑。",
    ):
        s.say(phrase)
        assert not [f for f in s.facts() if f["who"] == "白蓑"]
    s.say(f"我委托檀七写信，把秘密 #{first['id']} 单独转告给白蓑。")
    s.say("白蓑，信里说了什么暗号？")
    assert SECRET in full(s.requests[0]) and "第二把钥匙" not in full(s.requests[0])


def test_absent_npc_can_restock_and_offer_a_playable_quest(trip):
    s = trip()
    s.say("我去雨织寨。")
    s.say("买入 红糖")
    s.say("我回到鸣沙城。")
    assert game(s)["state"]["stock"]["river"]["candy"] == 2
    npc_settings(s, isolate=True, life="rules", interval=1)
    s.say("我等一下。")
    assert panel(s)["log"][0]["events"][0]["kind"] == "补货"
    assert game(s)["state"]["stock"]["river"]["candy"] == 3
    npc_settings(s, isolate=True, life="ai", interval=1)
    s.fake.update(
        stream=["天色尚早。"],
        content=json.dumps(
            {"choice": 2, "detail": "请人带一份回信。"}, ensure_ascii=False
        ),
    )
    resp = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我和檀七聊两句。"}
    )
    assert "done" in dict(parse_sse(resp.text))
    task = panel(s)["log"][0]["events"][0]
    assert task["kind"] == "委托"
    assert any(q["name"] == task["quest"] for q in game(s)["world"]["quests"].values())
    npc_settings(s, isolate=True, life="off")
    s.say("我去雨织寨。")
    s.say("接受 " + task["quest"])
    s.say("交谈 · " + task["actor"])
    assert "done" in game(s)["state"]["quests"].values()


def test_nonstream_secrets_and_public_moves(trip):
    s = trip()
    s.fake.update(content="檀七听清了。")
    s.client.post(
        s.url + "/messages", headers=s.h, json={"content": CONFIDE}
    ).raise_for_status()
    s.fake.update(content="白蓑摇头。")
    s.client.post(
        s.url + "/messages", headers=s.h, json={"content": QUERY}
    ).raise_for_status()
    assert SECRET not in full(s.fake["requests"][-1])
    s.fake.update(
        content=json.dumps(
            {"world": [{"kind": "place", "name": "秘密港"}]}, ensure_ascii=False
        )
    )
    s.fake["stream"] = ["船靠岸了。"]
    resp = s.client.post(
        s.url + "/stream", headers=s.h, json={"content": "我前往秘密港。"}
    )
    assert "done" in dict(parse_sse(resp.text))
    assert SECRET not in full(s.fake["requests"][-2])
    g = game(s)
    assert g["world"]["map"][g["state"]["location"]]["name"] == "秘密港"


def test_no_activity_on_interrupted_reply(trip):
    s = trip(life="rules")
    s.fake.update(stream=[])
    resp = s.client.post(s.url + "/stream", headers=s.h, json={"content": CONFIDE})
    assert "error" in dict(parse_sse(resp.text))
    assert not panel(s)["log"] and not s.facts() and not game(s)["state"]["news"]
