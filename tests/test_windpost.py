"""对可直接导入的《风邮志》实卡验证路线、分歧、检定和资源保底。"""

import json
import random
from itertools import permutations
from pathlib import Path

import pytest

from app.narrative.game import core, director, planner, rules

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def atlas():
    path = Path(__file__).resolve().parents[1] / "examples" / "风邮志·第十三州.json"
    card = json.loads(path.read_text(encoding="utf-8"))
    return rules.parse(card["data"]["extensions"]["hne"]["game"])


def play(atlas, state, *actions):
    for action in actions:
        core.perform(atlas, state, action)


def go(atlas, state, destination):
    route = planner.plan_route(atlas, state, destination, "cheap")
    play(atlas, state, *(step["id"] for step in route["steps"]))
    assert state["location"] == destination


def available(atlas, state):
    return {key for key, _, info in core.options(atlas, state) if not info["disabled"]}


@pytest.mark.parametrize("order", list(permutations(["星台", "雨寨", "鲸港"])))
def test_all_seal_orders_without_hiring_or_combat(atlas, order):
    state = core.initial(atlas)
    for n, stop in enumerate(order, 1):
        go(atlas, state, stop)
        if stop == "星台":
            play(atlas, state, "buy:镜砂", "校星")
        elif stop == "雨寨":
            play(atlas, state, "修渠")
        else:
            play(atlas, state, "听潮", "go:钟寺", "拓钟", "go:鲸港", "敲钟")
        assert state["stats"]["邮印"] == n
        assert ("字库" in state["known"]) == (n >= 2)
        assert "洄州" not in state["known"]
    go(atlas, state, "字库")
    play(atlas, state, "开门", "跨门", "开议")
    assert "分灯" not in available(atlas, state)
    assert state["party"] == [] and "无刀" in state["learned"]
    for ending in ("归册", "散印", "封海"):
        branch = director.staged_copy(state)
        play(atlas, branch, ending)
        assert branch["quests"]["开门"] == "done"
        assert branch["vars"]["归处"] == atlas.codex[ending].name
        assert not available(atlas, branch).intersection({"归册", "散印", "封海", "分灯"})
        play(atlas, branch, "go:鸣沙", "拆回")
        assert branch["quests"]["回执"] == "done"
        stop = {"归册": "雪关", "散印": "飞鸢", "封海": "钟寺"}[ending]
        go(atlas, branch, stop)
        assert "go:洄州" not in available(atlas, branch)
        play(atlas, branch, "续" + ending, "go:洄州")
        assert branch["quests"]["后日"] == "done"


def test_fourth_ending_requires_all_three_communities(atlas):
    state = core.initial(atlas)
    play(atlas, state, "hire:七", "去峡", "人渡", "go:雨寨", "送方", "修车", "织名")
    assert state["quests"]["急送"] == "done"
    play(atlas, state, "go:鲸港", "听潮", "go:钟寺", "拓钟", "go:鲸港", "敲钟", "破网", "船户")
    play(atlas, state, "go:星台", "buy:镜砂", "校星", "go:字库", "开门", "跨门", "旧人", "开议")
    assert "分灯" not in available(atlas, state)
    assert "姊妹" in state["learned"]
    go(atlas, state, "雪关")
    play(atlas, state, "buy:灯花", "哨火", "点名")
    go(atlas, state, "洄州")
    play(atlas, state, "分灯")
    assert state["vars"]["归处"] == "万家各有舟"
    assert state["media"]["illustration"] in atlas.assets
    go(atlas, state, "百灯")
    play(atlas, state, "续分灯", "go:洄州")
    assert state["quests"]["后日"] == "done"


@pytest.mark.parametrize(
    ("words", "location", "result"),
    [
        ("信鸢捎方", "鸣沙", "未通"),
        ("合成过峡滑轮，然后前往断弦峡，然后装滑轮", "断弦", "索车"),
        ("招募檀七，然后前往断弦峡，然后请同伴帮忙", "断弦", "人桥"),
        ("赶往断弦峡，然后徒手救车，然后跟驿夫重接索桥", "断弦", "旧桥"),
    ],
)
def test_opening_plans(atlas, words, location, result):
    state = core.initial(atlas)
    plan = director.local(atlas, state, words, "")
    assert state == core.initial(atlas)
    director.sequence(atlas, state, [step["id"] for step in plan])
    assert state["location"] == location
    assert state["vars"]["过峡"] == result
    assert "飞鸢" in state["known"]
    if location == "鸣沙":
        assert state["vars"]["急件"] == "鸢送"
    else:
        assert "go:雨寨" in available(atlas, state)


def test_missed_deadline_is_recoverable_and_income_is_real(atlas):
    state = core.initial(atlas)
    play(atlas, state, "分信")
    core.perform(atlas, state, "build:邮局", name="远山")
    play(atlas, state, "wait:day", "wait:day")
    assert state["quests"]["急送"] == "failed"
    assert state["business"]["邮局"]["name"] == "远山"
    assert state["bag"]["旧笺"] == 3
    assert state["stats"]["铢"] == 23
    play(atlas, state, "go:百灯", "接百灯")
    assert "接百灯" not in available(atlas, state)
    go(atlas, state, "雨寨")
    assert "接雨寨" not in available(atlas, state)
    play(atlas, state, "递雨寨")
    assert "接雨寨" in available(atlas, state)
    play(atlas, state, "还账", "修渠")
    assert state["vars"]["急件"] == "补送"
    assert "还账" not in available(atlas, state)
    assert state["stats"]["邮印"] == 1


def test_secret_mailbox_and_nonlethal_failure(atlas):
    state = core.initial(atlas)
    play(atlas, state, "go:百灯", "逆光", "go:鲸港", "斗蟹")
    while state["fight"] and state["fight"]["round"] < 10:
        core.perform(atlas, state, "折翼", rng=random.Random(31))
        if state["fight"]:
            play(atlas, state, "fight:attack")
    assert not state["fight"] and state["stats"]["体魄"] > 0
    assert state["vars"]["潮印"] == "待取"
    play(atlas, state, "歇脚", "斗蟹")
    blow = core.perform(atlas, state, "折翼", rng=random.Random(5))
    assert blow["roll"]["rank"] == "大成功"
    play(atlas, state, "fight:attack", "go:雨寨", "修渠", "go:字库")
    assert director.local(atlas, state, "一只蓝色的鸟", "")[0]["id"] == "试想"
    answer = director.local(atlas, state, "水风鸟", "")[0]["id"]
    play(atlas, state, answer)
    assert "纸门" in state["learned"] and answer not in available(atlas, state)
    assert "开门" not in available(atlas, state)


def test_broke_courier_can_recover_and_walk(atlas):
    state = core.initial(atlas)
    play(atlas, state, "buy:陌刀", "buy:姜茶")
    assert state["stats"]["铢"] < 3
    play(atlas, state, "工钱")
    assert state["stats"]["铢"] >= 12
    assert "工钱" not in available(atlas, state)
    play(atlas, state, "wait:day", "go:百灯")
    assert "go:鲸港" not in available(atlas, state)
    go(atlas, state, "鲸港")
    assert "船坞" in state["visited"]


def test_ship_route_and_night_watch_need_no_dice(atlas):
    state = core.initial(atlas)
    play(atlas, state, "go:百灯", "go:船坞", "补船", "go:鲸港", "换网", "破网", "go:星台")
    for _ in range(3):
        if "等暮" in available(atlas, state):
            play(atlas, state, "等暮")
    play(atlas, state, "守星")
    assert state["vars"]["潮印"] == "船契"
    assert state["vars"]["星印"] == "守钟"
    assert state["stats"]["邮印"] == 2
    assert all(entry["roll"] is None for entry in state["log"])
