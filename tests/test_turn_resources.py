"""请求从配置解析到断开时的资源和账号边界。模型均为本地记录器。"""

from collections import Counter

import pytest

from app.core.exceptions import BadRequestError
from app.db.models import Message, NarrativeSession
from app.db.mysql import session_scope
from app.narrative import engine, summary
from tests import test_narrative as fixtures
from tests.test_narrative import (
    BASE,
    FakeAdapter,
    make_card,
    make_provider,
    make_session,
)

client = fixtures.client
user = fixtures.user
other_user = fixtures.other_user
fake_llm = fixtures.fake_llm
pytestmark = pytest.mark.integration


@pytest.fixture
def lifetime(fake_llm, monkeypatch):
    created, closed = [], []

    class Recorder(FakeAdapter):
        def __init__(self, row):
            super().__init__(row)
            self.key = row.id
            created.append(row.id)

        def close(self):
            closed.append(self.key)

    monkeypatch.setattr(engine, "build_adapter", Recorder)
    return created, closed


def story(client, user):
    card = make_card(client, user)
    model = make_provider(client, user)
    sid = make_session(client, user, card["id"], model["id"])["id"]
    return sid, model["id"]


@pytest.mark.parametrize("stop", ["meta", "assemble", "inactive_summary"])
def test_clients_closed_without_a_reply(client, user, lifetime, monkeypatch, stop):
    sid, model = story(client, user)
    secondary = make_provider(client, user)["id"]
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        msg = Message(session_id=sid, role="user", content="靠岸")
        db.add(msg)
        db.flush()
        summary.save_settings(
            row, {"enabled": True, "auto": False, "provider_id": secondary}
        )
        if stop == "assemble":

            def fail(*args, **kwargs):
                raise ValueError("模拟组装失败")

            monkeypatch.setattr(engine, "prepare_context", fail)
            with pytest.raises(ValueError, match="模拟组装失败"):
                engine.prepare_turn(db, row, [msg])
        elif stop == "meta":
            generator = engine.stream_reply(db, row, msg)
            assert next(generator)[0] == "meta"
            generator.close()
        else:
            turn = engine.prepare_turn(db, row, [msg])
            turn.adapter.close()
    created, closed = lifetime
    assert Counter(closed) == Counter(created)
    assert created == [model]


def test_separate_summary_only_opens_necessary_client(client, user, lifetime):
    sid, _ = story(client, user)
    provider = make_provider(client, user)["id"]
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        summary.save_settings(row, {"enabled": True, "provider_id": provider})
        db.add_all(
            [
                Message(session_id=sid, role="user", content="海边"),
                Message(session_id=sid, role="assistant", content="到了"),
            ]
        )
    result = client.post(
        f"{BASE}/{sid}/memory-summary/run", headers=user["headers"], json={}
    )
    assert result.status_code == 200, result.text
    assert lifetime == ([provider], [provider])


def test_copy_mode_needs_no_config_and_no_client(client, user, lifetime):
    card = make_card(client, user)
    sid = make_session(client, user, card["id"], None)["id"]
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        summary.save_settings(row, {"enabled": True, "mode": "copy"})
        db.add_all(
            [
                Message(session_id=sid, role="user", content="潮汐"),
                Message(session_id=sid, role="assistant", content="还有三分钟"),
            ]
        )
    result = client.post(
        f"{BASE}/{sid}/memory-summary/run", headers=user["headers"], json={}
    )
    assert result.status_code == 200, result.text
    assert "还有三分钟" in result.json()["data"]["content"]
    assert lifetime == ([], [])


def test_automatic_summary_releases_only_its_own_client(client, user, lifetime):
    sid, model = story(client, user)
    secondary = make_provider(client, user)["id"]
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        summary.save_settings(
            row, {"enabled": True, "auto": True, "rounds": 2, "provider_id": secondary}
        )
        db.add_all(
            [
                Message(session_id=sid, role=role, content="出发")
                for role in ("user", "assistant") * 2
            ]
        )
        db.flush()
        turn = engine.prepare_turn(db, row, engine.load_history(db, sid))
        assert lifetime == ([model, secondary], [secondary])
        turn.adapter.close()
        assert lifetime[1] == [secondary, model]


def test_invalid_imported_references_do_not_disclose_or_call_foreign_model(
    client, user, other_user, lifetime
):
    sid, model = story(client, user)
    foreign = make_provider(client, other_user, name="他人配置", model_name="他人模型")[
        "id"
    ]
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        row.llm_provider_id = foreign
    listing = client.get(BASE, headers=user["headers"]).json()["data"]["items"]
    assert not next(r for r in listing if r["id"] == sid)["model_name"]
    detail = client.get(
        f"{BASE}/{sid}", params={"with_prompt": False}, headers=user["headers"]
    ).json()["data"]
    assert detail["provider"] is None
    with session_scope() as db:
        row = db.get(NarrativeSession, sid)
        with pytest.raises(BadRequestError):
            engine.require_provider(db, row)
        row.llm_provider_id = model
        adapter = engine._translate_adapter(db, row, foreign)
        assert adapter is not None
        adapter.close()
        summary.save_settings(row, {"enabled": True, "provider_id": foreign})
    client.post(f"{BASE}/{sid}/memory-summary/run", headers=user["headers"], json={})
    assert foreign not in lifetime[0]
    assert Counter(lifetime[0]) == Counter(lifetime[1])
