"""会话展示服务的批量、翻页、可见性边界与纯聊天行为。"""

import pytest
from sqlalchemy import event

from app.db.models import Message, NarrativeSession, PromptPreset
from app.db.mysql import get_engine, session_scope
from tests import test_narrative as fixtures
from tests.test_narrative import BASE, make_card, make_session

client = fixtures.client
user = fixtures.user
other_user = fixtures.other_user
pytestmark = pytest.mark.integration


def make_story(client, user):
    sid = make_session(
        client, user, make_card(client, user, greeting="原句")["id"], None
    )["id"]
    with session_scope() as db:
        rows = [
            Message(session_id=sid, role=role, content="原句", reasoning="保留思考")
            for role in ["user", "assistant", "system", "user", "assistant", "system"]
        ]
        db.add_all(rows)
        db.flush()
        ids = [m.id for m in rows]
        db.get(NarrativeSession, sid).message_count += len(rows)
    return sid, ids


def install(user, *, depth=None):
    rule = dict(
        placement=[2],
        findRegex="/原句/g",
        replaceString="<b>港口</b>",
        markdownOnly=True,
    )
    if depth is not None:
        rule.update(minDepth=depth, maxDepth=depth)
    with session_scope() as db:
        preset = PromptPreset(
            user_id=user["id"],
            name="航图",
            is_active=True,
            config={"raw_extensions": {"regex_scripts": [rule]}},
        )
        db.add(preset)
        db.flush()
        return preset.id


def test_depth_excludes_system_and_survives_pagination(client, user, other_user):
    sid, ids = make_story(client, user)
    install(user, depth=2)
    url = f"{BASE}/{sid}"
    headers = user["headers"]
    full = client.get(url + "/regex-view", headers=headers).json()["data"]
    assert [x["message_id"] for x in full["items"]] == [ids[1]]
    item = full["items"][0]
    single = client.get(f"{url}/messages/{ids[1]}/regex-view", headers=headers).json()[
        "data"
    ]
    assert item["raw"] == single["raw"] == "原句"
    assert item["html"] == single["html"] == "<b>港口</b>"
    old = client.get(
        url + "/regex-view", headers=headers, params={"before_id": ids[3], "limit": 2}
    ).json()["data"]
    assert old["items"] == full["items"] and old["scanned"] == 2
    assert old["truncated"] and old["total"] == 7
    for path in (
        "/regex-view",
        f"/messages/{ids[1]}/regex-view",
        f"/messages/{ids[1]}/context",
    ):
        assert client.get(url + path, headers=other_user["headers"]).status_code == 404
    for invalid in ({"limit": 201}, {"before_id": 0}):
        assert (
            client.get(url + "/regex-view", headers=headers, params=invalid).status_code
            == 422
        )


def test_batch_query_count_does_not_scale_with_messages(client, user):
    sid, _ = make_story(client, user)
    install(user)
    with session_scope() as db:
        db.add_all(
            Message(session_id=sid, role="assistant", content="原句")
            for _ in range(210)
        )
    calls = []

    def record(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith("SELECT"):
            calls.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        for n in (3, 200):
            calls.clear()
            page = client.get(
                f"{BASE}/{sid}/regex-view", headers=user["headers"], params={"limit": n}
            ).json()["data"]
            assert len(page["items"]) == n
            assert len(calls) <= 6
            assert not any("checkpoint_json" in sql for sql in calls)
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_context_has_neighbours_but_no_internal_fields(client, user):
    sid, ids = make_story(client, user)
    other, _ = make_story(client, user)
    headers = user["headers"]
    url = f"{BASE}/{sid}/messages"
    page = client.get(f"{url}/{ids[1]}/context", headers=headers).json()["data"]
    assert [m["id"] for m in page["items"][1:]] == [ids[0], ids[1], ids[3], ids[4]]
    assert all(set(row) == {"id", "role", "content"} for row in page["items"])
    assert client.get(f"{url}/{ids[2]}/context", headers=headers).status_code == 404
    assert (
        client.get(
            f"{BASE}/{other}/messages/{ids[1]}/context", headers=headers
        ).status_code
        == 404
    )


def test_preset_owner_and_pure_chat(client, user, other_user):
    sid, ids = make_story(client, user)
    foreign = install(other_user)
    with session_scope() as db:
        db.get(NarrativeSession, sid).prompt_preset_id = foreign
    headers = user["headers"]
    url = f"{BASE}/{sid}"
    assert (
        client.get(url + "/regex-view", headers=headers).json()["data"]["state"] is None
    )
    install(user)
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        row.kind = "chat"
        row.prompt_preset_id = None
    assert (
        client.get(url + "/regex-view", headers=headers).json()["data"]["state"] is None
    )
    assert not client.get(
        f"{url}/messages/{ids[1]}/regex-view", headers=headers
    ).json()["data"]["html"]
