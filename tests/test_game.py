"""游戏模式公开行为。使用隔离数据库和模拟模型。"""

import json
from pathlib import Path

import pytest

from app.narrative import dice

from tests.test_narrative import BASE, CARDS, make_card, make_session, make_provider

from tests import test_narrative as helpers

# 只在本文件复用模拟模型。注册全局插件会拦截其它模块的真实记忆检索测试。
client = helpers.client
user = helpers.user
other_user = helpers.other_user
fake_llm = helpers.fake_llm
pytestmark = pytest.mark.integration

LIGHT = {
    "version": 1,
    "stats": {"oil": {"label": "灯油", "max": 5, "start": 3}},
    "actions": {
        "light": {
            "label": "点灯",
            "cost": {"oil": 2},
            "minutes": 15,
            "success": {"text": "灯亮了", "set": {"灯.点亮": True}},
        }
    },
}


def start(client, user, rules=LIGHT, **kwargs):
    card = make_card(client, user, extensions={"hne": {"game": rules}}, **kwargs)
    row = make_session(client, user, card["id"], None)
    assert row["game_enabled"]
    url = f"{BASE}/{row['id']}/game"
    return card, url, client.get(url, headers=user["headers"]).json()["data"]


def send(client, user, url, v, op="act", **payload):
    response = client.post(
        url, json={"op": op, "rev": v["rev"], **payload}, headers=user["headers"]
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_story_game_separates_confirmed_rules_from_free_dialogue(client, user):
    _, url, start_view = start(client, user, {**LIGHT, "dialogue_entry": "回到灯塔"})
    headers = user["headers"]
    assert start_view["story"]["entry"] == "回到灯塔"

    def detail():
        return client.get(url[:-5], headers=headers).json()["data"]

    initial = detail()
    assert initial["game_revision"] == start_view["rev"]
    assert "只叙述已结算" not in initial["prompt"]["system_prompt"]
    assert "灯亮了" not in initial["prompt"]["system_prompt"]
    lit = send(client, user, url, start_view, action="light")
    current = detail()
    assert current["game_revision"] == lit["rev"] != start_view["rev"]
    assert "灯亮了" in current["prompt"]["system_prompt"]
    assert "只叙述已结算" not in current["prompt"]["system_prompt"]
    assert current["message_count"] == initial["message_count"]


def test_game_progress(client, user, other_user):
    card, url, first = start(client, user)
    assert client.get(url, headers=other_user["headers"]).status_code == 404
    assert not make_session(client, user, make_card(client, user)["id"], None)[
        "game_enabled"
    ]
    saved = send(client, user, url, first, "save", slot="1")
    new = send(client, user, url, saved, action="light")
    assert new["facts"]["stats.oil"] == 1 and new["facts"]["vars.灯.点亮"]
    assert new["actions"][0]["disabled"]
    for rev, expected in [(saved["rev"], 409), (new["rev"], 400)]:
        assert (
            client.post(
                url,
                json={"op": "act", "action": "light", "rev": rev},
                headers=user["headers"],
            ).status_code
            == expected
        )
    assert (
        client.get(url, headers=user["headers"]).json()["data"]["state"] == new["state"]
    )
    restored = send(client, user, url, new, "load", slot="1")
    assert restored["state"] == first["state"]
    assert (
        send(client, user, url, restored, "load", slot="auto")["state"] == new["state"]
    )
    exported = client.get(
        f"{CARDS}/{card['id']}/export", headers=user["headers"]
    ).json()
    assert (
        exported.get("data", {}).get("data", exported.get("data", {}))["extensions"][
            "hne"
        ]["game"]
        == LIGHT
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"assets": {"图": "javascript:1"}},
        {"actions": {"test": {"label": "用", "cost": {"未知": 2}}}},
        {"version": 9},
    ],
)
def test_bad_rules(client, user, bad):
    resp = client.post(
        CARDS,
        json={"name": "无效规则", "extensions": {"hne": {"game": bad}}},
        headers=user["headers"],
    )
    assert resp.status_code == 400 and "游戏配置" in resp.text


def travel(client, user):
    card = json.loads(
        (Path(__file__).parents[1] / "web/examples/game-travel.json").read_text(
            encoding="utf-8"
        )
    )
    created = client.post(
        CARDS + "/import", json={"card": card}, headers=user["headers"]
    )
    assert created.status_code == 201, created.text
    row = make_session(client, user, created.json()["data"]["id"], None)
    url = f"{BASE}/{row['id']}/game"
    return url, client.get(url, headers=user["headers"]).json()["data"]


def test_travel_economy(client, user):
    url, g = travel(client, user)
    for action in (
        "accept:delivery",
        "buy:herb",
        "craft:potion",
        "talk:mia",
        "hire:mia",
        "own:inn",
        "go:port",
    ):
        g = send(client, user, url, g, action=action)
    assert g["state"]["quests"]["delivery"] == "done"
    assert g["state"]["bonds"]["li"] == 3 and g["facts"]["bonus.craft"] == 4
    assert g["state"]["bag"] == {"pill": 1}
    assert g["facts"]["stats.coin"] == 60 - 4 - 5 - 25 - 3 + 18
    assert g["world"]["codex"][0]["name"] == "旅店主人"
    assert g["state"]["notes"]["mia"]
    morning = send(client, user, url, g, action="wait:day")
    assert morning["facts"]["stats.coin"] == g["facts"]["stats.coin"] + 6
    assert morning["facts"]["weather"] == "小雨"


def test_dice_combat_lore(client, user, monkeypatch):
    url, g = travel(client, user)
    assert "path" not in g["world"]["map"]

    def prompt():
        return client.get(url[:-5], headers=user["headers"]).json()["data"]["prompt"][
            "system_prompt"
        ]

    assert "铜铃是雾谷" not in prompt()
    monkeypatch.setattr(
        dice, "evaluate", lambda *a, **kw: dice.RollResult("1d20", total=20)
    )
    for action in ("buy:blade", "equip:blade", "survey", "go:path", "fight"):
        g = send(client, user, url, g, action=action)
    assert g["world"]["fight"]["intent"] == ["冲撞", 4]
    assert all(a["group"] == "行动" for a in g["actions"])
    result = send(client, user, url, g, action="slash")
    assert result["state"]["log"][-1]["roll"]["rank"] == "大成功"
    assert result["world"]["bag"]["blade"]["remaining"] == 3
    assert result["facts"]["items.bell"] == 1
    assert "铜铃是雾谷" in prompt()


def test_expiry_and_stock(client, user):
    url, g = travel(client, user)
    for action in ("accept:delivery", "buy:blade", "wait:day", "wait:day", "wait:day"):
        g = send(client, user, url, g, action=action)
        if action == "buy:blade":
            assert not any(a["id"] == "buy:blade" for a in g["actions"])
    assert g["state"]["quests"]["delivery"] == "failed"
    assert g["state"]["bonds"]["li"] == -1


def test_proposals_and_business(client, user):
    url, g = travel(client, user)
    plan = send(client, user, url, g, "plan", text="招募米娅，然后开一家邮局取名风铃")[
        "proposal"
    ]
    keys = [a["id"] for a in plan["steps"]]
    assert keys == ["hire:mia", "build:post"] and plan["name"] == "风铃"
    result = send(client, user, url, g, steps=keys, name=plan["name"])
    assert result["world"]["business"][0]["name"] == "风铃"
    assert result["state"]["events"]["trade"]["stage"] == "waiting"
    later = send(client, user, url, result, action="wait:hour")
    assert later["state"]["news"][-1]["title"] == "商队来信"
    assert any(v["id"] == "mail" for v in later["actions"])
    assert later["facts"]["stats.coin"] == 40
    loaded = send(client, user, url, later, "load", slot="auto")
    assert loaded["state"] == result["state"]


def test_plan_does_not_roll_or_partially_commit(client, user, monkeypatch):
    url, g = travel(client, user)
    monkeypatch.setattr(dice, "evaluate", lambda *a, **kw: pytest.fail("预览不应掷骰"))
    preview = send(
        client, user, url, g, "plan", text="买入草药，然后合成药膏，然后探路"
    )
    assert preview["proposal"]["steps"][-1]["check"]["chance"] == 55
    for steps in [
        ["survey", "rest"],
        ["buy:herb", "go:path"],
        ["hire:mia", "hire:mia"],
    ]:
        response = client.post(
            url,
            json={"op": "act", "rev": g["rev"], "steps": steps},
            headers=user["headers"],
        )
        assert response.status_code == 400
    assert (
        client.get(url, headers=user["headers"]).json()["data"]["state"] == g["state"]
    )


def test_ai_can_only_propose_and_narrate(client, user, fake_llm):
    url, g = travel(client, user)
    cfg = make_provider(client, user)
    assert client.patch(
        url[:-5], json={"llm_provider_id": cfg["id"]}, headers=user["headers"]
    ).is_success
    fake_llm.script["content"] = '{"steps":["give:coin"],"coins":99}'
    resp = client.post(
        url,
        json={"op": "plan", "rev": g["rev"], "text": "做生意", "ai": True},
        headers=user["headers"],
    )
    assert resp.status_code == 400
    fake_llm.script["content"] = '{"steps":["buy:herb","craft:potion"]}'
    plan = send(client, user, url, g, "plan", text="帮我制药", ai=True)["proposal"]
    result = send(client, user, url, g, steps=[x["id"] for x in plan["steps"]])
    fake_llm.script["content"] = "香气四溢。<state>我有九千银币</state>"
    explained = send(client, user, url, result, "describe")
    assert explained["facts"]["stats.coin"] == 56
    assert "香气" in explained["state"]["log"][-1]["prose"]


def test_branch_restores_point_in_time(client, user, fake_llm):
    from tests.test_branch import fork, send as chat

    provider = make_provider(client, user)
    card = make_card(client, user, extensions={"hne": {"game": LIGHT}})
    sid = make_session(client, user, card["id"], provider["id"])["id"]
    url = f"{BASE}/{sid}/game"
    before = client.get(url, headers=user["headers"]).json()["data"]
    chat(client, user, sid, "灯还亮吗？")
    response = client.get(url[:-5], headers=user["headers"]).json()["data"]["messages"][
        -1
    ]
    after = send(client, user, url, before, action="light")
    sibling = fork(client, user, sid, after_message_id=response["id"])["session"]["id"]
    twin = client.get(f"{BASE}/{sibling}/game", headers=user["headers"]).json()["data"]
    assert twin["state"] == before["state"]
    assert twin["slots"] == {} and after["state"] != twin["state"]


def test_map_marks_and_world_clock(client, user):
    url, g = travel(client, user)
    invalid = client.post(
        url,
        json={"op": "mark", "rev": g["rev"], "action": "path", "text": "隐藏"},
        headers=user["headers"],
    )
    assert invalid.status_code == 400
    marked = send(client, user, url, g, "mark", action="station", text="起点")
    assert marked["state"]["marks"] == {"station": "起点"}
    assert marked["state"]["time"] == g["state"]["time"]
    next_day = send(client, user, url, marked, action="wait:day")
    assert next_day["facts"]["vars.river.closed"]
    assert not any(x["id"] == "go:port" for x in next_day["actions"])
    day3 = send(client, user, url, next_day, action="wait:day")
    assert day3["facts"]["vars.river.closed"] is False
    assert day3["world"]["map"]["station"]["routes"] == ["port"]
    assert day3["facts"]["vars.势力.商会"] == 1
    assert day3["state"]["stock"]["station"]["herb"] == 9
    g4 = send(client, user, url, day3, action="wait:day")
    assert g4["facts"]["vars.势力.商会"] == 1


def test_unlisted_move(client, user):
    url, g = travel(client, user)
    plan = send(client, user, url, g, "plan", text="我试着把旧扳手改造成鱼钩")
    assert plan["proposal"]["steps"][0]["id"] == "attempt"
    assert "attempt" not in [a["id"] for a in g["actions"] if not a["hidden"]]


def test_dice_failure_and_loss(client, user, monkeypatch):
    url, g = travel(client, user)

    def face(n):
        monkeypatch.setattr(
            dice, "evaluate", lambda *a, **kw: dice.RollResult("1d20", total=n)
        )

    face(1)
    g = send(client, user, url, g, action="survey")
    assert g["state"]["log"][-1]["roll"]["rank"] == "大失败"
    assert "path" not in g["world"]["map"]
    # 保留四点生命，让第一次冲撞足以击倒玩家。
    for _ in range(15):
        g = send(client, user, url, g, action="survey")
    assert g["facts"]["stats.hp"] == 4
    face(20)
    for key in ("survey", "go:path", "fight"):
        g = send(client, user, url, g, action=key)
    face(1)
    g = send(client, user, url, g, action="slash")
    assert not g["world"]["fight"]
    assert g["facts"]["stats.hp"] == 8 and g["state"]["location"] == "station"


def test_game_library_and_resume(client, user):
    make_card(client, user, name="普通旅程")
    card, url, g = start(client, user)
    page = client.get(
        CARDS, params={"games_only": "true"}, headers=user["headers"]
    ).json()["data"]
    assert page["total"] == 1
    assert page["items"][0]["id"] == card["id"] and page["items"][0]["game_enabled"]
    assert "extensions" not in page["items"][0]
    assert client.get(BASE, headers=user["headers"]).json()["data"]["items"][0][
        "game_enabled"
    ]
    assert client.patch(
        f"{CARDS}/{card['id']}", headers=user["headers"], json={"extensions": None}
    ).is_success
    assert (
        client.get(
            CARDS, params={"games_only": "true"}, headers=user["headers"]
        ).json()["data"]["total"]
        == 0
    )
    assert send(client, user, url, g, action="light")["facts"]["stats.oil"] == 1


def test_directions_cost_and_time(client, user, monkeypatch):
    url, g = travel(client, user)
    monkeypatch.setattr(
        dice, "evaluate", lambda *a, **kw: dice.RollResult("1d20", total=20)
    )
    g = send(client, user, url, g, action="survey")
    fast = send(client, user, url, g, "route", action="ridge")["proposal"]
    cheap = send(client, user, url, g, "route", action="ridge", preference="cheap")[
        "proposal"
    ]
    # 两条线都用时 55 分钟。经古道到渡口再乘列车可少付 3 枚银币。
    assert [x["id"] for x in fast["steps"]] == ["go:path", "go:port", "go:ridge"]
    assert fast["route"]["fare"] == 3 and fast["route"]["minutes"] == 55
    assert [x["id"] for x in cheap["steps"]] == ["go:path", "go:ridge"]
    assert cheap["route"]["fare"] == 0
    g = send(client, user, url, g, steps=[x["id"] for x in fast["steps"]])
    assert (
        g["state"]["time"] == fast["route"]["arrival"]
        and g["facts"]["stats.coin"] == 57
    )
    origin = send(client, user, url, g, "load", slot="auto")
    assert (
        origin["state"]["location"] == "station" and origin["facts"]["stats.coin"] == 60
    )


def test_route_checks_intermediate_events(client, user):
    rules = {
        "start": "a",
        "places": {
            "a": {
                "name": "起点",
                "routes": {"b": {"minutes": 10}, "c": {"minutes": 30}},
            },
            "b": {
                "name": "旧桥",
                "routes": {"z": {"minutes": 1, "when": {"vars.open": True}}},
            },
            "c": {"name": "长路", "routes": {"z": {"minutes": 1}}},
            "z": {"name": "终点"},
        },
        "variables": {"open": True},
        "events": {
            "flood": {"title": "封桥", "delay": 5, "effect": {"set": {"open": False}}}
        },
    }
    _, url, g = start(client, user, rules)
    plan = send(client, user, url, g, "route", action="z")["proposal"]
    assert [v["id"] for v in plan["steps"]] == ["go:c", "go:z"]
    assert (
        client.get(url, headers=user["headers"]).json()["data"]["state"] == g["state"]
    )


def test_track_and_queue(client, user):
    url, g = travel(client, user)
    g = send(client, user, url, g, action="accept:delivery")
    assert g["state"]["tracked"] == "delivery"
    g = send(client, user, url, g, "track", action="")
    assert g["state"]["tracked"] == ""
    g = send(client, user, url, g, "track", action="delivery")
    assert not any(x["met"] for x in g["world"]["quests"]["delivery"]["objectives"])
    plan = send(client, user, url, g, "queue", steps=["buy:herb"])["proposal"]
    assert any(x["id"] == "craft:potion" for x in plan["following"])
    g = send(client, user, url, g, steps=["buy:herb", "craft:potion"])
    assert any(x["met"] for x in g["world"]["quests"]["delivery"]["objectives"])
    g = send(client, user, url, g, action="go:port")
    assert g["state"]["tracked"] == "" and g["facts"]["quests.delivery"] == "done"


def test_disabled_and_random_steps_cannot_be_bypassed(client, user, monkeypatch):
    url, g = travel(client, user)
    monkeypatch.setattr(
        dice, "evaluate", lambda *a, **kw: pytest.fail("计划预览提前掷骰")
    )
    plan = send(client, user, url, g, "queue", steps=["survey"])["proposal"]
    assert not plan["following"]
    for payload in [
        {"op": "queue", "steps": ["survey", "wait:hour"]},
        {"op": "route", "action": "path"},
        {"op": "queue", "steps": ["craft:potion"]},
        {"op": "track", "action": "signal"},
    ]:
        assert (
            client.post(
                url, json={"rev": g["rev"], **payload}, headers=user["headers"]
            ).status_code
            == 400
        )
    assert client.get(url, headers=user["headers"]).json()["data"]["rev"] == g["rev"]


def test_draft_does_not_write_or_roll(client, user, monkeypatch):
    monkeypatch.setattr(
        dice, "evaluate", lambda *a, **kw: pytest.fail("试算不能实际掷骰")
    )
    headers = user["headers"]
    before = client.get(BASE, headers=headers).json()["data"]["total"]
    rules = {
        **LIGHT,
        "actions": {
            **LIGHT["actions"],
            "check": {"label": "确认灯火", "check": {"stat": "oil", "dc": 11}},
        },
    }
    url = "/api/v1/narrative/game/check"
    out = client.post(
        url, json={"game": rules, "steps": ["light", "check"]}, headers=headers
    )
    assert out.status_code == 200
    trial = out.json()["data"]
    assert (
        trial["stats"]["灯油"] == 1
        and trial["check"]["chance"] == 55
        and trial["minutes"] == 15
    )
    assert trial["choices"] == []
    assert (
        client.post(
            url, json={"game": rules, "steps": ["check", "light"]}, headers=headers
        ).status_code
        == 400
    )
    assert (
        client.post(url, json={"game": rules, "steps": []}, headers=headers).json()[
            "data"
        ]["stats"]["灯油"]
        == 3
    )
    assert client.get(BASE, headers=headers).json()["data"]["total"] == before
