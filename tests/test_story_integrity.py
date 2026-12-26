"""用户能够观察到的回退、去重、翻页和记忆边界。"""

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from app.llm.errors import LLMQuotaError
from app.narrative import engine, memory
from tests.test_narrative import (
    BASE,
    FakeAdapter,
    _seed_turns,
    make_card,
    make_provider,
    make_session,
    parse_sse,
)
from tests import test_narrative as base

client, user, other_user = base.client, base.user, base.other_user

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def local_model(monkeypatch):
    FakeAdapter.script = {}
    monkeypatch.setattr(engine, "build_adapter", lambda row: FakeAdapter(row))
    yield
    FakeAdapter.script = {}


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(memory, "remember_turn", lambda **kw: None)
    monkeypatch.setattr(memory, "recall", lambda **kw: memory.RecallResult())


@pytest.mark.parametrize("middle", [True, False])
@pytest.mark.parametrize("content", [[], ["半句"]])
def test_regenerate_does_not_destroy_original(client, user, offline, middle, content):
    before = _seed_turns(client, user, turns=3)["detail"]
    url = f"{BASE}/{before['id']}"
    FakeAdapter.script.update(stream=content, stream_error=LLMQuotaError("模拟限流"))
    params = {"message_id": before["messages"][2]["id"]} if middle else {}
    response = client.post(url + "/regenerate", params=params, headers=user["headers"])
    assert "error" in dict(parse_sse(response.text))
    after = client.get(url, headers=user["headers"]).json()["data"]
    assert after["messages"] == before["messages"]
    assert not after["generating"]


def test_send_reserves_before_writing_and_retries_are_deduplicated(
    client, user, offline, monkeypatch
):
    sid = _seed_turns(client, user, turns=0)["detail"]["id"]
    url = f"{BASE}/{sid}"
    entered, finish = threading.Event(), threading.Event()
    real = engine.save_user_message

    def wait_before_insert(*args, **kw):
        entered.set()
        assert finish.wait(5)
        return real(*args, **kw)

    monkeypatch.setattr(engine, "save_user_message", wait_before_insert)
    headers = {**user["headers"], "Idempotency-Key": "one-turn"}
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(
            client.post, url + "/stream", headers=headers, json={"content": "前往港口"}
        )
        try:
            assert entered.wait(5)
            rejected = client.post(
                url + "/messages", headers=user["headers"], json={"content": "另一次"}
            )
            assert rejected.status_code == 409
        finally:
            finish.set()
        assert "done" in dict(parse_sse(pending.result().text))
    retry = client.post(url + "/stream", headers=headers, json={"content": "前往港口"})
    assert retry.status_code == 409
    data = client.get(url, headers=user["headers"]).json()["data"]
    assert [m["content"] for m in data["messages"] if m["role"] == "user"] == [
        "前往港口"
    ]
    assert data["reported_tokens"] == 49
    rewritten = client.post(url + "/regenerate", headers=user["headers"])
    assert "done" in dict(parse_sse(rewritten.text))
    data = client.get(url, headers=user["headers"]).json()["data"]
    assert data["reported_tokens"] == 98
    assert data["history_tokens"] == sum(m["token_count"] for m in data["messages"])


def test_history_paging_preview_and_summary_use_correct_scope(
    client, user, other_user, offline
):
    before = _seed_turns(client, user, turns=6)["detail"]
    url = f"{BASE}/{before['id']}"
    h = user["headers"]
    client.patch(
        url + "/memory-summary",
        headers=h,
        json={"enabled": True, "rounds": 2, "auto": False},
    )
    detail = client.get(
        url, headers=h, params={"with_prompt": False, "message_limit": 4}
    ).json()["data"]
    assert not detail.get("prompt")
    summary = detail["memory_summary"]
    assert summary["pending"] == summary["to_round"] == 6
    assert client.get(url + "/prompt", headers=h).json()["data"]["system_prompt"]
    messages = detail["messages"]
    more = detail["messages_truncated"]
    while more:
        params = {"before_id": messages[0]["id"], "limit": 4}
        page = client.get(url + "/messages", headers=h, params=params).json()["data"]
        messages = page["items"] + messages
        more = page["has_more"]
    assert messages == before["messages"]
    for route in ["/messages?before_id=100", "/prompt"]:
        assert client.get(url + route, headers=other_user["headers"]).status_code == 404


def test_restore_also_restores_history_cutoff(client, user, offline):
    sid = _seed_turns(client, user, turns=1)["detail"]["id"]
    url = f"{BASE}/{sid}"
    h = user["headers"]
    client.patch(
        url + "/memory-summary", headers=h, json={"mode": "copy", "enabled": True}
    )
    client.post(url + "/memory-summary/run", headers=h)
    client.post(url + "/messages", headers=h, json={"content": "中间的蓝色火焰"})
    client.post(url + "/memory-summary/run", headers=h)
    result = client.post(url + "/memory-summary/restore", headers=h).json()["data"]
    assert result["coverage"]["to_round"] == 1
    client.post(url + "/messages", headers=h, json={"content": "到达城门"})
    assert "中间的蓝色火焰" in str(FakeAdapter.script["requests"][-1].messages)


def test_timeline_clip_preserves_only_the_past(client, user):
    card = make_card(
        client,
        user,
        extensions={
            "hne": {
                "state_schema": {
                    "fields": [{"name": "hp", "type": "number", "label": "HP"}]
                }
            }
        },
    )
    sid = make_session(client, user, card["id"], make_provider(client, user)["id"])[
        "id"
    ]
    url = f"{BASE}/{sid}"
    h = user["headers"]
    marker = "银钥匙藏在北塔钟楼"
    try:
        client.patch(
            url + "/memory-summary", headers=h, json={"mode": "copy", "enabled": True}
        )
        for i in range(3):
            text = marker if i == 2 else ["看见河流", "穿过峡谷"][i]
            FakeAdapter.script["content"] = (
                text + '\n<state>{"hp":' + str(70 - i * 10) + "}</state>"
            )
            assert client.post(
                url + "/messages", headers=h, json={"content": f"前进{i}"}
            ).is_success
        client.post(url + "/memories", headers=h, json={"text": "手写规则保留"})
        client.post(url + "/memory-summary/run", headers=h)
        before = client.get(url, headers=h).json()["data"]
        assert marker in before["rolling_summary"]
        assert before["state"]["hp"] == 50
        twin = client.post(
            url + "/branch/fork",
            headers=h,
            json={"after_message_id": before["messages"][4]["id"]},
        ).json()["data"]["session"]
        turl = f"{BASE}/{twin['id']}"
        assert client.post(turl + "/regenerate", headers=h).is_success
        assert marker not in str(FakeAdapter.script["requests"][-1].messages)
        assert client.get(url, headers=h).json()["data"]["state"]["hp"] == 50
        client.post(
            url + "/messages/" + str(before["messages"][3]["id"]) + "/retract",
            headers=h,
        )
        for route in (url, turl):
            after = client.get(route, headers=h).json()["data"]
            assert after["state"]["hp"] == 70
            assert marker not in str(after.get("rolling_summary"))
            facts = str(client.get(route + "/memories", headers=h).json()["data"])
            assert (
                marker not in facts and "手写规则保留" in facts and "看见河流" in facts
            )
    finally:
        memory.forget_all(user["id"])


@pytest.mark.parametrize("ok", [True, False])
def test_rewrite_is_atomic(client, user, offline, ok):
    before = _seed_turns(client, user, turns=3)["detail"]
    url = f"{BASE}/{before['id']}"
    first = before["messages"][1]["id"]
    if not ok:
        FakeAdapter.script.update(stream_error=LLMQuotaError("模拟中断"))
    res = client.post(
        f"{url}/messages/{first}/rewrite",
        json={"content": "新的选择"},
        headers=user["headers"],
    )
    events = dict(parse_sse(res.text))
    after = client.get(url, headers=user["headers"]).json()["data"]
    sent = FakeAdapter.script["requests"][-1].messages
    assert any(m.role == "user" and m.content == "新的选择" for m in sent)
    assert all(m.content != before["messages"][1]["content"] for m in sent)
    if ok:
        assert "done" in events
        assert [m["content"] for m in after["messages"][1:]] == ["新的选择", "你好呀"]
    else:
        assert "error" in events
        assert after["messages"] == before["messages"]


def test_chinese_memory_can_recover_a_missing_fact_without_crossing_sessions(
    user, monkeypatch
):
    from app.db import chroma

    uid = user["id"]
    try:
        collection = chroma.get_user_collection(uid)
        embedding = chroma.get_embedding()
        vec = list(embedding.embed_query("海边散步"))
        # 令前两条与查询向量相同；目标仅靠词面通道能回到前二。
        other = [float(n) for n in vec]
        other[0] += 0.3
        collection.upsert(
            ids=["walk", "tide", "target", "elsewhere"],
            documents=["海边有脚印", "潮水退去", "灯塔藏着一把钥匙", "灯塔亮着吗"],
            embeddings=[vec, vec, other, vec],
            metadatas=[{"session_id": sid, "kind": "fact"} for sid in (12, 12, 12, 13)],
        )
        monkeypatch.setattr(embedding, "embed_query", lambda text: vec)
        result = memory.recall(user_id=uid, session_id=12, query="灯塔亮着吗", top_k=2)
        assert len(result.hits) == 2
        assert result.hits[0].memory_id == "target"
        assert all(hit.metadata["session_id"] == 12 for hit in result.hits)
    finally:
        memory.forget_all(uid)


@pytest.mark.parametrize("reason", [None, "length", "content_filter"])
def test_partial_completion_does_not_replace_later_turns(
    client, user, offline, monkeypatch, reason
):
    from app.llm.schema import StreamChunk

    def truncated(self, request):
        yield StreamChunk(delta="只写了半句")
        if reason:
            yield StreamChunk(finish_reason=reason)

    before = _seed_turns(client, user, turns=2)["detail"]
    url = f"{BASE}/{before['id']}"
    monkeypatch.setattr(FakeAdapter, "stream_chat", truncated)
    result = client.post(
        url + "/regenerate",
        headers=user["headers"],
        params={"message_id": before["messages"][2]["id"]},
    )
    events = dict(parse_sse(result.text))
    assert events["error"]["code"] == "LLM_INCOMPLETE_REPLY"
    assert (
        client.get(url, headers=user["headers"]).json()["data"]["messages"]
        == before["messages"]
    )


def test_message_search_is_scoped_literal_and_paged(client, user, other_user, offline):
    from app.db.models import Message
    from app.db.mysql import session_scope

    sid = _seed_turns(client, user, turns=0)["detail"]["id"]
    other = _seed_turns(client, user, turns=0)["detail"]["id"]
    url = f"{BASE}/{sid}/messages/search"
    headers = user["headers"]
    term = "听潮_%"
    with session_scope() as db:
        db.add_all([
            Message(session_id=sid, role="assistant", content="雨" * 150 + term + str(i))
            for i in range(21)
        ])
        db.add_all([
            Message(session_id=sid, role="assistant", content="听潮声", reasoning=term),
            Message(session_id=sid, role="system", content=term),
            Message(session_id=other, role="user", content=term),
        ])
    first = client.post(url, headers=headers, json={"query": term}).json()["data"]
    assert len(first["items"]) == 20 and first["has_more"]
    hit = first["items"][0]
    assert hit["match"] == term and hit["right"] == "20"
    assert hit["left"].startswith("…") and len(hit["left"]) <= 57
    second = client.post(
        url, headers=headers, json={"query": term, "before_id": first["items"][-1]["id"]}
    ).json()["data"]
    assert not second["has_more"] and len(second["items"]) == 1
    assert second["items"][0]["right"] == "0"
    assert client.post(url, headers=headers, json={"query": "   "}).status_code == 422
    assert client.post(url, headers=other_user["headers"], json={"query": term}).status_code == 404
