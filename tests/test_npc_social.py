"""用普通卡和游戏卡检验角色间的决策、感知差异和持久化。"""

import json
from pathlib import Path

import pytest

from tests import test_narrative as helpers
from tests.test_branch import fork
from tests.test_narrative import (
    CARDS,
    make_card,
    make_provider,
    make_session,
    parse_sse,
)
from tests.test_npc_life import full, game, npc_settings, panel
from tests.test_story_memory import Story

client = helpers.client
user = helpers.user
other_user = helpers.other_user
fake_llm = helpers.fake_llm
pytestmark = pytest.mark.integration

TRUE = "南门第三把锁"
LIE = "北岸废弃灯塔"
MOTIVE = "为了拿回自己的海图"
PEOPLE = [
    dict(
        name="弥音",
        role="译码人",
        place="港口",
        personality="老练多疑",
        interests="收回祖传海图",
        goal="找到弟弟",
        honesty=15,
        discretion=29,
        loyalty=22,
    ),
    dict(name="越川", role="潜水员", place="内河", goal="藏起凿沉旧船的证据"),
    dict(name="孟雨", role="船医", place="南郊"),
]
LINKS = [
    dict(actor="弥音", other="越川", label="昔日合伙人", affinity=35, trust=55),
    dict(actor="越川", other="弥音", label="竞争对手", affinity=-25, trust=-40),
]


def setup(s, **override):
    return npc_settings(
        s,
        **dict(
            dict(autonomy=True, life="ai", interval=1, profiles=PEOPLE, links=LINKS),
            **override,
        ),
    )


@pytest.fixture
def society(client, user, fake_llm):
    def create(*, game=False, config=None):
        ext = {}
        if game:
            ext["game"] = game if isinstance(game, dict) else {"open_world": True}
        if config:
            ext["npc_life"] = config
        card = make_card(client, user, name="风港往事", extensions={"hne": ext})
        provider = make_provider(client, user, context_window=16384)
        room = make_session(client, user, card["id"], provider["id"])
        return Story(client, user, fake_llm, room["id"])

    return create


def ledger(s, actor=""):
    r = s.client.get(s.url + "/npc/social", headers=s.h, params={"actor": actor})
    assert r.is_success, r.text[:200]
    return r.json()["data"]


def say(s, text, decision=None, reply="港口灯火亮起来。", path="/stream"):
    begin = len(s.fake["requests"])
    s.fake.update(
        stream=[reply],
        content=decision
        if isinstance(decision, str)
        else json.dumps(decision or {}, ensure_ascii=False),
    )
    r = s.client.post(
        s.url + path,
        headers=s.h,
        json={} if path == "/regenerate" else {"content": text},
    )
    data = dict(parse_sse(r.text))
    assert "done" in data, r.text[-420:]
    s.mid = data["done"]["message_id"]
    return s.fake["requests"][begin:]


def decide(action, other="越川", message=""):
    return dict(
        other=other, action=action, reason=MOTIVE, plan="盯住渡口", message=message
    )


@pytest.mark.parametrize("action", ["保密", "转告", "误导", "背叛"])
def test_secret_decision_belongs_to_informed_actor(society, action, other_user):
    s = society()
    setup(s, interval=2)
    say(s, "我只告诉弥音一个秘密：" + TRUE + "，不要告诉任何人。")
    requests = say(
        s, "我独自走进山里。", decide(action, message=LIE if action == "误导" else "")
    )
    assert len(requests) == 2
    planning = full(requests[0])
    assert all(
        x in planning
        for x in (TRUE, "老练多疑", "收回祖传海图", "找到弟弟", "昔日合伙人")
    )
    assert "凿沉旧船" not in planning and "竞争对手" not in planning
    assert not any(x in full(requests[-1]) for x in (TRUE, LIE, MOTIVE))
    assert not any(x in str(panel(s)["log"]) for x in (TRUE, LIE, MOTIVE))
    assert ledger(s, "弥音")["memories"][0]["action"] == action
    heard = ledger(s, "越川")
    if action == "保密":
        assert not heard["memories"]
    else:
        assert heard["memories"] and MOTIVE not in str(heard)
    seen = full(say(s, "我问越川，弥音最近给你捎过什么消息？")[-1])
    assert MOTIVE not in seen
    assert (TRUE in seen) == (action in ("背叛", "转告"))
    assert (LIE in seen) == (action == "误导")
    if action == "误导":
        assert "传闻" in seen and "存疑" in seen
        assert LIE in ledger(s, "弥音")["memories"][0]["experience"]
    outside = full(say(s, "我请孟雨说说她听到的消息。")[-1])
    assert not any(x in outside for x in (TRUE, LIE, MOTIVE))
    assert (
        s.client.get(s.url + "/npc/social", headers=other_user["headers"]).status_code
        == 404
    )


def test_player_request_can_be_refused_and_bad_decision_does_not_disclose(society):
    s = society()
    setup(s, interval=20)
    say(s, "我只告诉弥音一个秘密：" + TRUE)
    for decision in (
        decide("保密"),
        decide("转告", other="杨柳"),
        decide("误导", message=TRUE),
        {**decide("背叛"), "trust": 999},
    ):
        say(s, "我委托弥音写信把秘密转告给越川。", decision)
        assert not ledger(s, "越川")["memories"]
        assert ledger(s, "弥音")["memories"][0]["action"] == "保密"
    assert not [f for f in s.facts() if f["who"] == "越川"]


@pytest.mark.parametrize("case", ["说明", "重复字段", "多个决定", "不完整", "只含列表"])
def test_decision_has_one_unambiguous_final_object(society, case):
    s = society()
    setup(s, profiles=[{**PEOPLE[0], "secret": TRUE}, *PEOPLE[1:]])
    obj = json.dumps({**decide("转告"), "message": None}, ensure_ascii=False)
    content = {
        "说明": "模型附带前言，不应写入记忆。\n```json\n" + obj + "\n```",
        "重复字段": '{"action":"保密",' + obj[1:],
        "多个决定": obj + "\n" + obj,
        "不完整": obj[:-1],
        "只含列表": "[" + obj + "]",
    }[case]
    say(s, "我独自散步。", content)
    log = ledger(s)
    assert "附带前言" not in str(log)
    accepted = case == "说明"
    assert bool(ledger(s, "越川")["memories"]) == accepted
    assert log["memories"][0]["method"] == ("AI" if accepted else "规则回退")
    assert any(f["who"] == "越川" and f["text"] == TRUE for f in s.facts()) == accepted


def test_offstage_mail_does_not_interrupt_an_unrelated_promise(society, monkeypatch):
    s = society()
    s.mode("smart")
    setup(s, profiles=[{**PEOPLE[0], "secret": TRUE}, *PEOPLE[1:]])
    original = helpers.FakeAdapter.chat
    promise = {
        "who": "孟雨",
        "kind": "约定",
        "quote": "和我约好初一在北桥碰面",
        "text": "玩家和孟雨约定初一在北桥碰面",
        "status": "待履行",
    }
    results = iter([decide("转告"), {"facts": [promise]}])

    def scripted(self, request):
        s.fake["content"] = json.dumps(next(results), ensure_ascii=False)
        return original(self, request)

    monkeypatch.setattr(helpers.FakeAdapter, "chat", scripted)
    calls = say(s, "我和孟雨约定见面。", reply="孟雨和我约好初一在北桥碰面。")
    assert len(calls) == 3
    assert TRUE in full(calls[0]) and all(TRUE not in full(c) for c in calls[1:])
    assert {(f["who"], f["kind"]) for f in s.facts()} == {
        ("越川", "私密"),
        ("孟雨", "约定"),
    }


def test_private_agendas_exist_without_player_secret(society):
    s = society()
    setup(s, profiles=[{**PEOPLE[0], "secret": TRUE}, *PEOPLE[1:]])
    req = say(s, "我独自看海。", decide("背叛"))
    assert TRUE in full(req[0]) and TRUE not in full(req[-1])
    assert s.facts()[0]["who"] == "越川"
    assert ledger(s, "弥音")["memories"][0]["plan"] == "盯住渡口"


def test_asymmetric_changes_replay_save_and_branch(society):
    s = society(game=True)
    setup(s)
    s.cmd("save", "1")
    calls = say(s, "我独自看海。", decide("合作", message="一起来修灯塔。"))
    assert len(calls) == 2
    first = ledger(s)
    assert [(x["affinity"], x["trust"]) for x in first["links"]] == [
        (38, 57),
        (-23, -37),
    ]
    assert "一起来修灯塔" in str(ledger(s, "越川"))
    assert not game(s)["state"]["party"]
    s.cmd("save", "2")
    calls = say(s, "", path="/regenerate")
    assert len(calls) == 1 and ledger(s) == first
    say(s, "我继续往前走。")
    branch = fork(s.client, s.user, s.sid, after_message_id=s.mid)["session"]["id"]
    twin = Story(s.client, s.user, helpers.FakeAdapter, branch)
    assert ledger(twin) == first
    s.cmd("load", "1")
    assert not ledger(s)["memories"] and ledger(s)["links"][0]["affinity"] == 35
    assert ledger(twin) == first
    s.cmd("load", "2")
    assert ledger(s) == first


def test_relationships_unlock_actions_only_on_the_active_timeline(society):
    config = {
        "open_world": True,
        "start": "home",
        "places": {
            "home": {"name": "灯塔", "routes": {"port": {}}},
            "port": {"name": "码头", "routes": {"home": {}}},
        },
        "people": {
            "scribe": {"name": "弥音", "home": "port"},
            "diver": {"name": "越川", "home": "port"},
        },
        "actions": {
            "expedition": {
                "label": "参加联合打捞",
                "when": {
                    "trust.scribe.diver": {"gte": 56},
                    "affinity.diver.scribe": {"gte": -24},
                },
            }
        },
    }

    def visible(s):
        return any(a["id"] == "expedition" for a in game(s)["actions"])

    s = society(game=config)
    setup(s)
    s.cmd("save", "1")
    assert game(s)["facts"]["trust.scribe.diver"] == 55 and not visible(s)
    say(s, "我独自看海。", decide("合作", message="一起修好潜水钟。"))
    assert visible(s) and game(s)["facts"]["trust.diver.scribe"] == -37
    another = society(game=config)
    assert not visible(another) and "trust.scribe.diver" not in game(another)["facts"]
    s.cmd("load", "1")
    assert not visible(s) and game(s)["facts"]["trust.scribe.diver"] == 55


def test_mentions_recall_old_shared_experience_without_other_peoples_motives(society):
    s = society()
    setup(s)
    say(s, "我独自去划船。", decide("合作", message="说好了在北岸修好潜水钟。"))
    setup(s, interval=20)
    say(s, "我只告诉弥音一个秘密：" + TRUE)
    for _ in range(5):
        say(s, "我请弥音写信把秘密转告给孟雨。", decide("保密", "孟雨"))
    assert len(ledger(s, "弥音")["memories"]) == 6
    a = full(say(s, "我问弥音，越川当年找过你吗？")[-1])
    assert "北岸修好潜水钟" in a
    b = full(say(s, "我问越川，当年你与弥音做了什么？")[-1])
    assert "北岸修好潜水钟" in b and MOTIVE not in b and TRUE not in b


def test_solo_time_allows_offstage_decisions_in_the_same_town(society):
    config = {
        "open_world": True,
        "start": "home",
        "places": {"home": {"name": "港口"}},
        "people": {
            "scribe": {"name": "弥音", "home": "home"},
            "diver": {"name": "越川", "home": "home"},
        },
    }
    s = society(game=config)
    setup(s, interval=2, profiles=PEOPLE[:2])
    say(s, "我只告诉弥音一个秘密：" + TRUE)
    say(s, "我们分头行动，我去灯塔。", decide("背叛"))
    assert ledger(s, "弥音")["memories"][0]["action"] == "背叛"


def test_rumor_does_not_circle_back_to_its_owner(society):
    s = society()
    setup(s, profiles=[{**PEOPLE[0], "secret": TRUE}, *PEOPLE[1:]])
    say(s, "我独自看海。", decide("误导", message=LIE))
    calls = say(s, "我独自在山谷里露营。", decide("转告", other="孟雨"))
    assert TRUE not in full(calls[0]) and LIE in full(calls[0])
    assert any(
        f["kind"] == "传闻" and f["who"] == "孟雨" and f["text"] == LIE
        for f in s.facts()
    )
    calls = say(s, "我独自收起帐篷。", decide("转告", other="弥音"))
    assert all(f["who"] != "弥音" for f in s.facts())
    assert all(TRUE not in full(c) and LIE not in full(c) for c in calls)


def test_reusable_sample_roundtrip_and_network_only_validation(client, user):
    examples = Path(__file__).resolve().parents[1] / "examples"
    sample = json.loads((examples / "雾灯港·沉船账册.json").read_bytes())
    h = user["headers"]
    imported = client.post(CARDS + "/import", headers=h, json={"card": sample})
    assert imported.is_success
    card_id = imported.json()["data"]["id"]
    exported = client.get(f"{CARDS}/{card_id}/export", headers=h).json()["data"]
    card = exported.get("data", exported)
    assert (
        card["extensions"]["hne"]["npc_life"]
        == sample["data"]["extensions"]["hne"]["npc_life"]
    )
    config = json.loads((examples / "风邮志·人物设定.json").read_bytes())
    url = "/api/v1/narrative/npc"
    network = client.post(url + "/validate", headers=h, json=config)
    assert network.is_success and network.json()["data"] == config
    assert (
        client.post(
            url + "/validate", headers=h, json={**config, "life": "ai"}
        ).status_code
        == 422
    )
    assert (
        "autonomy"
        in client.get(url + "/schema", headers=h).json()["data"]["properties"]
    )
    actors = {row["name"] for row in config["profiles"]}
    assert all({r["actor"], r["other"]} <= actors for r in config["links"])


def test_import_opt_in_and_validation(society, client, user):
    cfg = dict(autonomy=True, life="ai", interval=1, profiles=PEOPLE, links=LINKS)
    s = society(config=cfg)
    assert panel(s)["settings"]["life"] == "rules"
    assert len(say(s, "我独自读书。")) == 1
    assert ledger(s)["memories"]
    for bad in [
        {"links": [LINKS[0], LINKS[0]]},
        {"links": [{**LINKS[0], "trust": 999}]},
        {"profiles": [PEOPLE[0], PEOPLE[0]]},
    ]:
        resp = client.post(
            CARDS,
            json={"name": "无效人物", "extensions": {"hne": {"npc_life": bad}}},
            headers=user["headers"],
        )
        assert resp.status_code in (400, 422)
    s2 = society()
    assert len(say(s2, "我去钓鱼。")) == 1 and not ledger(s2)["memories"]
