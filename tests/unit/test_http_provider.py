"""两个协议都必须在中断、重试、关闭和切换网关时维持相同的用户语义。"""

import json

import httpx
import pytest

from app.llm import ChatMessage, ChatRequest
from app.llm.errors import LLMConnectionError, LLMUpstreamError
from tests.unit.mock_provider import mock_provider

pytestmark = pytest.mark.unit
BOTH = ("openai_compatible", "anthropic")
QUERY = ChatRequest(messages=[ChatMessage.user("灯塔在哪里？")])


def adapter(protocol, handle, *, endpoint="https://local.invalid/v1", **options):
    return mock_provider(
        handle,
        provider_type=protocol,
        base_url=endpoint,
        model_name="同名模型",
        api_key="",
        max_retries=1,
        extra_params=options,
    )


def chunk(protocol):
    data = (
        {"choices": [{"delta": {"content": "东"}}]}
        if protocol == BOTH[0]
        else {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "东"},
        }
    )
    return ("data: " + json.dumps(data) + "\n\n").encode()


@pytest.mark.parametrize("protocol", BOTH)
@pytest.mark.parametrize("mode", ["close", "lost", "retry"])
def test_stream_lifecycle(protocol, mode, monkeypatch):
    # MockTransport 只替换网络层；通过 HTTP 字节流观察上游的释放和重放次数。
    calls = []
    closed = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield chunk(protocol)
            if mode == "lost":
                raise httpx.RemoteProtocolError("中断")

        def close(self):
            closed.append(True)

    def send(request):
        calls.append(request.url.path)
        if mode == "retry" and len(calls) == 1:
            raise httpx.ConnectError("尚未连接")
        return httpx.Response(200, stream=Body())

    monkeypatch.setattr("app.llm.http_provider.backoff_seconds", lambda _: 0)
    provider = adapter(protocol, send)
    try:
        stream = provider.stream_chat(QUERY)
        assert next(stream).delta == "东"
        if mode == "close":
            stream.close()
        elif mode == "retry":
            assert list(stream) == []
        else:
            with pytest.raises((LLMConnectionError, LLMUpstreamError)):
                list(stream)
        assert len(calls) == (2 if mode == "retry" else 1)
        assert closed == [True]
    finally:
        provider.close()


@pytest.mark.parametrize("protocol", BOTH)
def test_models_from_full_or_base_path(protocol):
    paths = []

    def send(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"data": [{"id": "z"}, "a", {}, None]})

    endpoint = "https://a.invalid/v1" + ("/messages" if protocol == "anthropic" else "")
    provider = adapter(protocol, send, endpoint=endpoint)
    try:
        assert provider.list_models() == ["a", "z"]
        assert paths == ["/v1/models"]
    finally:
        provider.close()


def test_rejected_setting_scoped_to_gateway_and_both_chat_modes():
    seen = []

    def send(request):
        payload = json.loads(request.content)
        effort = payload.get("reasoning_effort")
        seen.append((request.url.host, effort))
        if effort and request.url.host == "first.invalid":
            return httpx.Response(
                400, json={"error": {"message": "unsupported reasoning_effort"}}
            )
        if payload["stream"]:
            return httpx.Response(200, content=chunk(BOTH[0]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "东"}}]})

    for host in ("first", "second"):
        provider = adapter(
            BOTH[0],
            send,
            endpoint=f"https://{host}.invalid/v1",
            reasoning_effort="high",
        )
        try:
            assert "".join(c.delta for c in provider.stream_chat(QUERY)) == "东"
            assert provider.chat(QUERY).content == "东"
        finally:
            provider.close()
    assert seen == [
        ("first.invalid", "high"),
        ("first.invalid", None),
        ("first.invalid", None),
        ("second.invalid", "high"),
        ("second.invalid", "high"),
    ]
