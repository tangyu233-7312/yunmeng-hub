"""工作台只解析登录者本人的引用，按类别限量，保留归档状态。"""

import pytest

from tests import test_narrative as fixtures
from tests.test_narrative import BASE, make_card, make_provider, make_session

client = fixtures.client
user = fixtures.user
other_user = fixtures.other_user
pytestmark = pytest.mark.integration
FIND = "/api/v1/workspace/find"


def lookup(client, user, **payload):
    response = client.post(FIND, json=payload, headers=user["headers"])
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_cross_page_search(client, user, other_user):
    card = make_card(client, user, name="晨岛_%", is_public=True)
    llm = make_provider(client, user, name="本地模型", model_name="晨岛_%_model")
    row = make_session(client, user, card["id"], llm["id"], title="晨岛_%航线")
    client.patch(
        f"{BASE}/{row['id']}", json={"status": "archived"}, headers=user["headers"]
    )
    make_card(client, user, name="晨岛C")
    make_card(client, other_user, name="晨岛_%", is_public=True)
    result = lookup(client, user, q=" 晨岛_% ")
    assert result[0]["id"] == card["id"] and result[0]["area"] == "cards"
    assert {r["area"] for r in result} == {"chat", "cards", "providers"}
    assert len(result) == 3
    assert next(r["archived"] for r in result if r["area"] == "chat")
    assert all(
        set(r) == {"area", "id", "title", "subtitle", "archived"} for r in result
    )
    assert lookup(client, user, q="MoDeL", area="providers")[0]["id"] == llm["id"]
    pins = [{"area": r["area"], "id": r["id"]} for r in reversed(result)]
    assert lookup(client, user, pins=pins) == result[::-1]
    assert lookup(client, other_user, pins=pins) == []
    assert lookup(client, user, q="sk-test") == []


def test_workspace_limits_and_auth(client, user):
    assert client.post(FIND, json={}).status_code == 401
    assert lookup(client, user) == []
    for i in range(6):
        make_card(client, user, name=f"浮桥{i}")
    assert len(lookup(client, user, q="浮桥")) == 4
    assert len(lookup(client, user, area="cards")) == 6
    for bad in (
        {"area": "auth"},
        {"pins": [{"area": "cards", "id": 1}] * 13},
        {"q": "a" * 101},
    ):
        response = client.post(FIND, json=bad, headers=user["headers"])
        assert response.status_code == 422


def test_compact_choices_preserve_selection_and_scope(client, user, other_user):
    chosen = make_card(client, user, name="门外", greeting="只有详情需要的内容")
    public = make_card(client, other_user, name="旧道", is_public=True)
    private = make_card(client, other_user, name="不公开")
    make_provider(client, user, name="小窗")
    make_provider(client, other_user, name="隔壁")
    url = "/api/v1/workspace/options/"

    def options(area, **params):
        response = client.get(url + area, params=params, headers=user["headers"])
        assert response.status_code == 200, response.text
        return response.json()["data"]

    cards = options("cards", selected=chosen["id"])
    assert cards[0] == {
        "name": "门外",
        "id": chosen["id"],
        "is_owner": True,
        "has_greeting": True,
    }
    assert cards[1]["id"] == public["id"] and not cards[1]["is_owner"]
    assert len(options("cards", selected=private["id"])) == 2
    assert options("cards", q="门") == cards[:1]
    providers = options("providers")
    assert len(providers) == 1
    assert set(providers[0]) == {
        "id",
        "name",
        "model_name",
        "provider_type",
        "is_default",
    }
    assert set(options("presets")[0]) == {"id", "name", "is_active"}
    response = client.post(
        "/api/v1/world-books",
        headers=user["headers"],
        json={"name": "北风", "entries": [{"keys": ["风"], "content": "下雪"}]},
    )
    assert response.status_code == 201, response.text
    assert options("books", q="北") == [
        {"id": response.json()["data"]["id"], "name": "北风（1 条）"}
    ]
