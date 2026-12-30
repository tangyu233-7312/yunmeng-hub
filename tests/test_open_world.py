"""检验普通卡的世界生成、连续游玩、状态隔离和拒绝路径。"""

import json

import pytest

from tests import test_narrative as helpers
from tests.test_branch import fork
from tests.test_narrative import BASE, make_card, make_provider, make_session, parse_sse

client = helpers.client
user = helpers.user
fake_llm = helpers.fake_llm
other_user = helpers.other_user
pytestmark = pytest.mark.integration

DISCOVERIES = [
    {"kind": "place", "name": "潮汐堡", "landscape": "harbor", "minutes": 18},
    {
        "kind": "item",
        "name": "柳叶糖",
        "at": "潮汐堡",
        "price": 3,
        "stock": 2,
        "heal": 2,
    },
    {"kind": "item", "name": "旧船票", "source": "find"},
    {"kind": "npc", "name": "阿荇", "role": "守灯人", "at": "潮汐堡", "hire": 4},
    {"kind": "quest", "name": "救援", "target": "岩蟹", "reward": 7},
    {"kind": "enemy", "name": "岩蟹", "at": "潮汐堡", "hp": 2, "damage": 1},
    {"kind": "lore", "name": "灯色", "description": "蓝色是归船信号"},
]


def reply(rows):
    return (
        "潮声渐近。<state>"
        + json.dumps({"world": rows, "行动建议": ["去看看。"]}, ensure_ascii=False)
        + "</state>"
    )


@pytest.fixture
def trip(client, user, fake_llm):
    headers = user["headers"]
    card = make_card(client, user, extensions={"hne": {"game": {"open_world": True}}})
    provider = make_provider(client, user, context_window=16384)

    def new():
        return make_session(client, user, card["id"], provider["id"])["id"]

    sid = new()
    url = f"{BASE}/{sid}"

    def view(session=sid):
        return client.get(f"{BASE}/{session}/game", headers=headers).json()["data"]

    def say(text, rows=None):
        fake_llm.script["stream"] = [reply(rows or [])]
        resp = client.post(url + "/stream", json={"content": text}, headers=headers)
        assert "done" in dict(parse_sse(resp.text)), resp.text[-300:]
        return client.get(url, headers=headers, params={"with_prompt": False}).json()[
            "data"
        ]

    def command(op, slot):
        resp = client.post(
            url + "/game",
            headers=headers,
            json={"op": op, "slot": slot, "rev": view()["rev"]},
        )
        assert resp.is_success, resp.text[:300]
        return resp.json()["data"]

    return new, sid, view, say, command


def seed_archive(sid, batches):
    """通过与正式结算相同的规则和存储写入合成长局。"""
    from app.db.models import NarrativeSession
    from app.narrative.game import archive, core, open_world

    with helpers.session_scope() as db:
        room = db.get(NarrativeSession, sid)
        for batch in batches:
            _, s, store = archive.load(room, db=db)
            open_world.add(store.base, s, batch, archive=store)
            room.game_json = core.dump(store.store(s))
        room.game_rev = core.token()


def test_paged_long_world_and_old_objects(trip, client, user, other_user, fake_llm):
    from app.db.models import NarrativeSession, Message
    from sqlalchemy import select

    _, sid, view, say, _ = trip
    say("阅读墙上的告示。", DISCOVERIES)
    seed_archive(
        sid,
        [
            [
                {
                    "kind": "npc",
                    "name": f"过客{i}_{j}",
                    "description": "在钟声敲响前回到渔船。" * 9,
                }
                for j in range(8)
            ]
            for i in range(42)
        ],
    )
    url = f"{BASE}/{sid}/game/discoveries"

    def page(**p):
        resp = client.get(url, headers=user["headers"], params=p)
        assert resp.is_success
        return resp.json()["data"]

    first = page(limit=7)
    assert first["total"] == 343
    assert len(first["items"]) == 7
    assert not set(x["name"] for x in first["items"]).intersection(
        x["name"] for x in page(before=first["next"])["items"]
    )
    assert page(q="阿 荇", kind="npc")["items"][0]["role"] == "守灯人"
    assert page(q="柳叶糖", kind="item")["items"][0]["remaining"] == 2
    assert page(q="%")["items"] == []
    assert client.get(url, headers=other_user["headers"]).status_code == 404
    assert (
        client.get(url, headers=user["headers"], params={"limit": 5000}).status_code
        == 422
    )
    original = view()["state"]
    assert original["discovery_count"] == 343 and len(original["discoveries"]) < 70
    assert "world_ref" not in original and not any(
        e["name"] == "潮汐堡" for e in original["discoveries"]
    )
    # 在窗口外重新提到旧对象，既不能重复创建，也不能改价。
    say("我又想起那些人。", [{**DISCOVERIES[1], "price": 1}])
    assert page()["total"] == 343
    calls = len(fake_llm.script["requests"])
    arrived = say("我前往潮汐堡。")
    assert arrived["state"]["地点"] == "潮汐堡"
    assert len(fake_llm.script["requests"]) == calls + 1
    prompt = fake_llm.script["requests"][-1].system_prompt
    assert "阿荇" in prompt and "柳叶糖" in prompt and "岩蟹" in prompt
    after = say("我买一粒柳叶糖")
    assert after["state"]["钱币"] == 27 and "柳叶糖" in after["state"]["行囊"]
    assert page(q="柳叶糖")["items"][0]["remaining"] == 1
    with helpers.session_scope() as db:
        room = db.get(NarrativeSession, sid)
        snap = json.loads(
            db.scalar(
                select(Message.checkpoint_json)
                .where(Message.session_id == sid, Message.role == "user")
                .order_by(Message.id.desc())
            )
        )
        for saved in [room.game_json, snap["game"], room.game_slots_json]:
            assert (
                "过客" not in saved
                and "discoveries" not in saved
                and "world_ref" in saved
            )


def test_rewound_line_and_fork_preserve_separate_worlds(trip, client, user):
    _, sid, view, say, command = trip
    say("看告示。", DISCOVERIES)
    say("我前往潮汐堡。")
    command("save", "1")
    trade = say("买入 柳叶糖", [{"kind": "lore", "name": "回潮之夜"}])
    command("save", "2")
    leaf = fork(client, user, sid, after_message_id=trade["messages"][-1]["id"])[
        "session"
    ]["id"]
    assert view(leaf)["state"]["discovery_count"] == 7
    assert not view(leaf)["state"]["bag"]
    command("load", "1")
    say("我再看看散落的纸片。", [{"kind": "lore", "name": "潮汐的另一面"}])
    assert any(e["name"] == "潮汐的另一面" for e in view()["state"]["discoveries"])
    assert not view()["state"]["bag"]
    changed = command("load", "2")["state"]
    assert changed["bag"] and any(
        e["name"] == "回潮之夜" for e in changed["discoveries"]
    )
    assert not any(e["name"] == "潮汐的另一面" for e in changed["discoveries"])
    assert view(leaf)["state"]["discovery_count"] == 7


def test_quest_target_and_rollback(trip, client, user):
    from app.db.models import NarrativeSession, WorldEntry
    from app.narrative.game import archive, open_world
    from sqlalchemy import select

    _, sid, view, say, _ = trip
    say(
        "我看看街边的字条。",
        [
            {"kind": "npc", "name": "长风"},
            {"kind": "quest", "name": "春信", "target": "长风"},
        ],
    )
    say("我看了看那件同名商品。", [{"kind": "item", "name": "长风"}])
    say("接受 春信")
    say("交谈 · 长风")
    assert "done" in view()["state"]["quests"].values()
    with helpers.session_scope() as db:
        _, s, store = archive.load(db.get(NarrativeSession, sid), db=db)
        open_world.add(
            store.base, s, [{"kind": "place", "name": "雾中城"}], archive=store
        )
        store.store(s)
        db.rollback()
        assert not db.scalar(
            select(WorldEntry.number).where(
                WorldEntry.session_id == sid, WorldEntry.norm == "雾中城"
            )
        )
    assert view()["state"]["discovery_count"] == 3


def test_legacy_inline_world_is_imported_without_losing_stock(trip, client, user):
    from app.db.models import NarrativeSession
    from app.narrative.game import core, open_world

    _, sid, view, say, command = trip
    with helpers.session_scope() as db:
        room = db.get(NarrativeSession, sid)
        s = json.loads(room.game_json)
        r, _ = open_world.add(core.base_rules(room), s, DISCOVERIES)
        core.perform(r, s, "go:ow0")
        core.perform(r, s, "buy:ow1")
        s.pop("_ids", None)
        room.game_json = core.dump(s)
    assert view()["state"]["stock"]["ow0"]["ow1"] == 1
    command("save", "quick")
    assert view()["state"]["discovery_count"] == 7
    say("买入 柳叶糖")
    assert view()["state"]["stock"]["ow0"]["ow1"] == 0
    command("load", "quick")
    assert view()["state"]["stock"]["ow0"]["ow1"] == 1


def test_open_save_restores_clues_without_rewriting_the_conversation(
    trip, client, user, fake_llm
):
    _, sid, view, say, command = trip

    def detail():
        return client.get(
            f"{BASE}/{sid}", headers=user["headers"], params={"with_prompt": False}
        ).json()["data"]

    command("save", "quick")
    fake_llm.script["stream"] = [
        '灯亮了。<state>{"线索":["黄灯"],"world":[{"kind":"lore","name":"灯谜"}]}</state>'
    ]
    res = client.post(
        f"{BASE}/{sid}/stream",
        json={"content": "我观察岸边。"},
        headers=user["headers"],
    )
    assert "done" in dict(parse_sse(res.text))
    story = detail()
    assert story["state"]["线索"] == ["黄灯"]
    for slot in ("auto", "quick"):
        command("load", slot)
        assert detail()["state"]["线索"] == [] and not view()["state"].get(
            "discoveries"
        )
        command("load", "auto")
        assert (
            detail()["state"]["线索"] == ["黄灯"]
            and len(view()["state"]["discoveries"]) == 1
        )
        assert detail()["message_count"] == story["message_count"]


def test_generated_world_has_usable_rules_and_reversible_saves(
    trip, client, user, fake_llm, monkeypatch
):
    from app.narrative import dice

    new, sid, view, say, command = trip
    assert view()["story"]["open_world"]
    command("save", "1")
    detail = say("我读一读墙上的航海日志。", DISCOVERIES)
    assert "world" in fake_llm.script["requests"][-1].system_prompt
    assert len(detail["messages"][-1]["game_result"]["discoveries"]) == 7
    assert detail["state"]["新路"] == ["潮汐堡"]
    assert view(new())["world"]["map"].keys() == {"origin"}
    page = view()
    assert len(page["world"]["codex"]) == 7
    assert any(q["name"] == "救援" for q in page["world"]["quests"].values())
    assert any(
        p.get("where") == "潮汐堡" and not p["hidden"] for p in page["story"]["people"]
    )
    assert not any("阿荇" in a["label"] for a in page["actions"] if not a["hidden"])
    say("接受 救援")
    say("拾取旧船票")
    at = say("我去潮汐堡")
    assert at["state"]["地点"] == "潮汐堡" and "旧船票" in at["state"]["行囊"]
    assert any(p["name"] == "阿荇" for p in view()["world"]["people"].values())
    say("交谈 · 阿荇")
    after = say("我买一粒柳叶糖", DISCOVERIES)
    assert after["state"]["钱币"] == 27 and "柳叶糖" in after["state"]["行囊"]
    assert len(view()["state"]["discoveries"]) == 7
    assert any(
        "库存 1" in a["description"]
        for a in view()["actions"]
        if a["label"] == "买入 柳叶糖"
    )
    say("招募 阿荇")
    assert len(view()["state"]["party"]) == 1
    monkeypatch.setattr(
        dice, "evaluate", lambda *a, **kw: dice.RollResult("1d20", total=20)
    )
    victory = say("我攻击岩蟹")
    assert victory["state"]["钱币"] == 30
    assert not view()["state"]["fight"] and "done" in view()["state"]["quests"].values()
    assert not any(a["label"] == "挑战岩蟹" for a in view()["actions"])
    command("save", "2")
    assert len(command("load", "1")["world"]["map"]) == 1
    assert not view()["world"]["people"]
    restored = command("load", "2")
    assert (
        len(restored["world"]["map"]) == 2
        and "done" in restored["state"]["quests"].values()
    )
    assert len(view()["state"]["discoveries"]) == 7
    leaf = fork(client, user, sid, after_message_id=detail["messages"][-1]["id"])[
        "session"
    ]["id"]
    assert "discoveries" not in view(leaf)["state"]
    assert len(view()["state"]["discoveries"]) == 7


@pytest.mark.parametrize(
    "row",
    [
        {"kind": "place", "name": "虚无谷", "at": "未解锁区域"},
        {"kind": "quest", "name": "断线", "target": "不存在的目标"},
        {"kind": "npc", "name": "阿青", "html": "<script>bad()</script>"},
        {"kind": "enemy", "name": "纸狼", "damage": 99999},
        {"kind": "item", "name": "假货", "price": -1},
        {"kind": "item", "name": "石头", "effect": {"add": {"currency": 1000}}},
    ],
)
def test_bad_batch_never_partially_changes_world(trip, row):
    _, _, view, say, _ = trip
    before = view()
    data = say("我在码头四处看看。", [DISCOVERIES[0], row])
    assert data["messages"][-1]["game_result"]["notice"]
    assert before["state"] == view()["state"]
    assert "world" not in data["state"]


def test_explore_named_destination_and_replay(trip, client, user, fake_llm):
    _, sid, view, say, _ = trip
    fake_llm.script["content"] = json.dumps(
        {"world": [DISCOVERIES[0]]}, ensure_ascii=False
    )
    moved = say("我前往潮汐堡。")
    assert moved["state"]["地点"] == "潮汐堡"
    assert len(fake_llm.script["requests"]) == 2
    snap = view()["state"]
    resp = client.post(f"{BASE}/{sid}/regenerate", json={}, headers=user["headers"])
    assert "done" in dict(parse_sse(resp.text))
    assert view()["state"] == snap and len(fake_llm.script["requests"]) == 3
    from sqlalchemy import select, func
    from app.db.models import WorldEntry

    with helpers.session_scope() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(WorldEntry)
                .where(WorldEntry.session_id == sid)
            )
            == 1
        )
    mid = moved["messages"][-2]["id"]
    client.post(
        f"{BASE}/{sid}/messages/{mid}/retract", headers=user["headers"]
    ).raise_for_status()
    assert "discoveries" not in view()["state"]


def test_off_and_interrupted_turns(client, user, trip, fake_llm):
    _, sid, view, _, _ = trip
    original = view()["state"]
    fake_llm.script.update(content=json.dumps({"world": DISCOVERIES}), stream=[])
    response = client.post(
        f"{BASE}/{sid}/stream",
        json={"content": "探索一处未知的地方"},
        headers=user["headers"],
    )
    assert "error" in dict(parse_sse(response.text))
    assert view()["state"] == original
    config = {
        "game": {"dialogue_entry": "回到故事"},
        "initial_state": {"行动建议": ["试试"]},
    }
    card = make_card(client, user, extensions={"hne": config})
    other = make_session(client, user, card["id"], make_provider(client, user)["id"])
    fake_llm.script.update(content=reply(DISCOVERIES))
    url = f"{BASE}/{other['id']}"
    client.post(
        url + "/messages", json={"content": "我沿岸走。"}, headers=user["headers"]
    ).raise_for_status()
    assert not view(other["id"])["world"]["map"]


def test_small_context_recalls_remote_people_and_active_quests():
    from app.narrative.context_manager import estimate_tokens
    from app.narrative.game import core, open_world

    base = core.parse({"open_world": True})
    s = core.initial(base)
    r, _ = open_world.add(
        base,
        s,
        [
            {"kind": "place", "name": "长堤"},
            {
                "kind": "npc",
                "name": "顾青",
                "role": "船夫",
                "at": "长堤",
                "hire": 0,
                "description": "蓝伞是接头的暗号",
            },
            {
                "kind": "lore",
                "name": "初一夜的约定",
                "description": "顾青说好和我在北桥相见",
            },
            {"kind": "quest", "name": "渡河", "target": "顾青"},
        ],
    )
    import random

    core.perform(r, s, "accept:" + next(iter(r.quests)), rng=random.Random(0))
    for i in range(16):
        r, _ = open_world.add(
            base,
            s,
            [
                {
                    "kind": "lore",
                    "name": f"游记{i}篇{j}",
                    "description": "途中的一些琐事" * 10,
                }
                for j in range(8)
            ],
        )
    assert len(s["discoveries"]) == 132
    before = core.dump(s)
    memory = open_world.context(r, s, "我还记得顾 青吗？", budget=210)
    brief = core.dump(memory)
    assert estimate_tokens(brief) <= 210
    assert all(
        term in brief for term in ("蓝伞", "北桥", "渡河", "active", "船夫", "长堤")
    )
    assert "游记0篇0" not in brief and core.dump(s) == before
    assert "蓝伞" in core.dump(open_world.context(r, s, "下一步该做什么？", budget=150))


def test_forgetful_model_cannot_erase_or_reprice(trip, fake_llm, client, user):
    _, sid, view, say, _ = trip
    rows = [
        {
            "kind": "npc",
            "name": "顾青",
            "role": "船夫",
            "hire": 0,
            "description": "蓝伞是接头暗号",
        },
        {"kind": "item", "name": "长篙", "stock": 2, "price": 4},
    ]
    say("我看码头的告示。", rows)
    after = say("我买一根长篙", [{**rows[1], "price": 1, "stock": 20}])
    assert after["state"]["钱币"] == 26 and len(view()["state"]["discoveries"]) == 2
    before = view()["state"]
    fake_llm.script["stream"] = ["船夫正从桥下经过。"]
    resp = client.post(
        f"{BASE}/{sid}/stream",
        json={"content": "问问顾青，长篙的价格是多少？"},
        headers=user["headers"],
    )
    assert "done" in dict(parse_sse(resp.text))
    prompt = fake_llm.script["requests"][-1].system_prompt
    assert all(t in prompt for t in ("蓝伞是接头暗号", "持有1", "库存1", "船夫"))
    assert view()["state"] == before
    assert not any(a["label"] == "招募 顾青" for a in view()["actions"])


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "place", "name": "白桥"},
        {"kind": "item", "name": "蓝桥"},
        {"kind": "place", "name": "蓝桥", "unexpected": 1},
    ],
)
def test_named_request_rejects_wrong_target(trip, fake_llm, bad):
    _, _, view, say, _ = trip
    before = view()["state"]
    fake_llm.script["content"] = json.dumps({"world": [bad]}, ensure_ascii=False)
    data = say("我前往蓝桥。")
    assert data["messages"][-1]["game_result"]["blocked"]
    assert view()["state"] == before
