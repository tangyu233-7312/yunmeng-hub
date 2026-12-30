"""在消息接口验证剧情与游戏规则的一致性。模型适配器替身不替代规则引擎。"""

import json
from pathlib import Path

import pytest

from tests import test_narrative as helpers
from tests.test_narrative import BASE, CARDS, make_provider, make_session, parse_sse

client = helpers.client
user = helpers.user
fake_llm = helpers.fake_llm
pytestmark = pytest.mark.integration


@pytest.fixture
def game(client, user, fake_llm):
    card = json.loads(
        (Path(__file__).parents[1] / "examples/风邮志·第十三州-AI.json").read_bytes()
    )
    # 去掉图片和配乐数据缩短本组测试，完整原卡在浏览器测试中导入。
    hne = card["data"]["extensions"]["hne"]
    for k in hne["game"]["assets"]:
        hne["game"]["assets"][k] = "data:image/png;base64,iVBORw0KGgo="
    headers = user["headers"]
    created = client.post(CARDS + "/import", json={"card": card}, headers=headers)
    assert created.is_success, created.text[:320]
    provider = make_provider(client, user, context_window=16384)
    room = make_session(client, user, created.json()["data"]["id"], provider["id"])
    url = f"{BASE}/{room['id']}"
    text = '檀七点了点头。<state>{"风铢":999,"地点":"不存在的城","体魄":2,"行囊":["伪造物品"],"线索":["灯已熄灭"],"行动建议":["我抬头。"]}</state>'
    fake_llm.script.update(content=text, stream=[text])

    def read(path=""):
        return client.get(
            url + path, params={"with_prompt": False}, headers=headers
        ).json()["data"]

    def post(content="", *, action="/stream", **extra):
        data = {"content": content} if content else {}
        return client.post(url + action, headers={**headers, **extra}, json=data)

    return read, post


def test_message_trade_and_undo(game, fake_llm):
    read, post = game
    before = read("/game")
    result = post(
        "我买两张桐油纸", action="/messages", **{"Idempotency-Key": "buy-paper-329104"}
    )
    assert result.is_success, result.text[:400]
    assert (
        post(
            "我买两张桐油纸",
            action="/messages",
            **{"Idempotency-Key": "buy-paper-329104"},
        ).status_code
        == 409
    )
    row = read()
    live = read("/game")
    assert live["state"]["turn"] == 2
    assert (
        live["state"]["stock"]["鸣沙"]["油纸"]
        == before["state"]["stock"]["鸣沙"]["油纸"] - 2
    )
    assert live["state"]["bag"]["油纸"] == 4 and live["state"]["stats"]["铢"] == 28
    assert row["state"]["地点"] == "鸣沙城" and row["state"]["风铢"] == 28
    assert "桐油纸 ×4" in row["state"]["行囊"]
    assert row["state"]["线索"] == ["灯已熄灭"]
    assert "风铢 -8" in row["messages"][-1]["game_result"]["changes"]
    assert "风铢 -8" in fake_llm.script["requests"][-1].system_prompt
    assert post(action=f"/messages/{row['messages'][-2]['id']}/retract").is_success
    assert read("/game")["state"] == before["state"] and read()["state"]["风铢"] == 36


def test_route_fight_and_replay(game):
    read, post = game
    assert "done" in dict(parse_sse(post("我去烬雪关").text))
    now = read("/game")
    assert now["state"]["visited"][-2:] == ["断弦", "雪关"]
    assert read()["state"]["地点"] == "烬雪关"
    assert "done" in dict(parse_sse(post("我攻击霜狼").text))
    played = read("/game")["state"]
    roll = played["log"][-1]["roll"]
    assert 1 <= roll["face"] <= 20 and played["fight"]["round"] == 1
    assert read()["messages"][-1]["game_result"]["roll"] == roll
    assert "done" in dict(parse_sse(post(action="/regenerate").text))
    assert read("/game")["state"] == played


def test_guard_ambiguous_and_blocked_commands(game, fake_llm):
    read, post = game
    original = read("/game")
    for text in [
        "我不买桐油纸",
        "我问桐油纸多少钱？",
        "如果我去烬雪关会怎么样",
        "她说「去断弦峡」",
    ]:
        assert "done" in dict(parse_sse(post(text).text))
        assert read()["messages"][-1]["game_result"] is None
    assert len(fake_llm.script["requests"]) == 4
    for text in ["我买九张桐油纸", "买桐油纸然后买五把无刃陌刀", "去洄州"]:
        assert "done" in dict(parse_sse(post(text).text))
        assert read()["messages"][-1]["game_result"]["blocked"]
    assert read("/game")["state"] == original["state"]
    assert read()["state"]["风铢"] == 36


def test_ai_restricted_choice_and_no_partial_spend(game, fake_llm):
    read, post = game
    fake_llm.script["content"] = '{"action":"buy:油纸","price":0}'
    post("我从商人手中购置桐油纸。")
    assert read("/game")["state"]["turn"] == 0
    fake_llm.script["content"] = '{"action":"buy:油纸"}'
    post("我从商人手中购置桐油纸。")
    reply = read()["messages"][-1]["game_result"]
    assert reply["selected"] and "风铢 -4" in reply["changes"]
    assert read("/game")["state"]["bag"]["油纸"] == 3
    fake_llm.script["stream"] = []
    assert "error" in dict(parse_sse(post("买入 老姜茶").text))
    assert read("/game")["state"]["bag"]["姜茶"] == 1
    fake_llm.script["stream"] = ["成交。"]
    assert "done" in dict(parse_sse(post(action="/regenerate").text))
    assert read("/game")["state"]["bag"]["姜茶"] == 2
