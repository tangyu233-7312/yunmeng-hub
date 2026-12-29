"""两类对话协议通用的 HTTP 生命周期。请求内容、降级条件和响应含义由各适配器决定。"""

from __future__ import annotations

import json
import time
from abc import abstractmethod
from collections.abc import Iterator
from typing import Any

import httpx
from loguru import logger

from app.core.exceptions import LLMProviderError
from app.llm.base import BaseLLMProvider
from app.llm.errors import normalize_http_error
from app.llm.http_client import backoff_seconds, is_retryable_exception, post_with_retry
from app.llm.schema import ChatRequest, ChatResult, StreamChunk


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text[:1000]


def stream_events(
    response: httpx.Response, *, stop_at_done: bool = True
) -> Iterator[tuple[str | None, dict]]:
    """读取两种上游协议的单行 JSON 数据，忽略心跳。日志不记录模型内容。"""
    event = None
    for raw in response.iter_lines():
        line = raw.strip()
        if line.startswith("event:"):
            event = line[6:].strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            if stop_at_done:
                break
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            logger.debug("跳过无法解析的流式片段，长度 {}", len(data))
            continue
        if isinstance(payload, dict):
            yield event, payload


class HttpChatProvider(BaseLLMProvider):
    CHAT_PATH: str
    MODELS_PATH = "models"

    @abstractmethod
    def _headers(self) -> dict[str, str]: ...

    @abstractmethod
    def _build_payload(
        self, request: ChatRequest, *, stream: bool
    ) -> tuple[dict, list[str]]: ...

    @abstractmethod
    def _raise_for_status(
        self, status_code: int, body: Any, *, url: str, payload: dict
    ) -> None: ...

    @abstractmethod
    def _parse_chat_response(
        self, body: Any, latency_ms: int, *, notes: list[str]
    ) -> ChatResult: ...

    @abstractmethod
    def _iter_stream(self, response: httpx.Response) -> Iterator[StreamChunk]: ...

    def _adjust_rejected(self, status: int, error: Any, payload: dict) -> str | None:
        """仅在确认参数不兼容时就地调整本次请求，返回要告知用户的说明。"""
        return None

    def list_models(self) -> list[str]:
        url = self._endpoint(self.MODELS_PATH)
        try:
            response = self._client.get(url, headers=self._headers())
        except Exception as exc:
            raise self._normalize_exception(exc, endpoint=url) from exc
        body = _json(response)
        if response.status_code != 200:
            raise normalize_http_error(
                response.status_code, body, provider_label=self.label, endpoint=url
            )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            return []
        models = []
        for item in data:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
            elif isinstance(item, str):
                models.append(item)
        return sorted(models)

    def chat(self, request: ChatRequest) -> ChatResult:
        url = self._endpoint(self.CHAT_PATH)
        payload, notes = self._build_payload(request, stream=False)
        started = time.perf_counter()
        adjusted = False
        while True:
            try:
                response = post_with_retry(
                    self._client,
                    url,
                    headers=self._headers(),
                    payload=payload,
                    max_retries=self.max_retries,
                    provider_label=self.label,
                )
            except Exception as exc:
                raise self._normalize_exception(exc, endpoint=url) from exc
            latency_ms = int((time.perf_counter() - started) * 1000)
            body = _json(response)
            if response.status_code == 200:
                return self._parse_chat_response(body, latency_ms, notes=notes)
            note = (
                None
                if adjusted
                else self._adjust_rejected(response.status_code, body, payload)
            )
            if not note:
                self._raise_for_status(
                    response.status_code, body, url=url, payload=payload
                )
            adjusted = True
            notes.append(note)

    def stream_chat(self, request: ChatRequest) -> Iterator[StreamChunk]:
        url = self._endpoint(self.CHAT_PATH)
        payload, notes = self._build_payload(request, stream=True)
        if notes:
            yield StreamChunk(notes=list(notes))
        emitted = adjusted = False
        retries = 0
        while True:
            try:
                with self._client.stream(
                    "POST", url, headers=self._headers(), json=payload
                ) as response:
                    if response.status_code == 200:
                        for chunk in self._iter_stream(response):
                            emitted |= not chunk.is_empty
                            yield chunk
                        return
                    response.read()
                    body = _json(response)
                    note = (
                        None
                        if adjusted
                        else self._adjust_rejected(response.status_code, body, payload)
                    )
                    if not note:
                        self._raise_for_status(
                            response.status_code, body, url=url, payload=payload
                        )
                adjusted = True
                yield StreamChunk(notes=[note])
            except LLMProviderError:
                raise
            except Exception as exc:
                # GeneratorExit 和用户中断须原样穿透。输出正文或思考后绝不重放。
                if (
                    emitted
                    or retries >= self.max_retries
                    or not is_retryable_exception(exc)
                ):
                    raise self._normalize_exception(exc, endpoint=url) from exc
                retries += 1
                wait = backoff_seconds(retries)
                logger.warning(
                    "{} 流式连接中断，{:.1f} 秒后重试（第 {}/{} 次）",
                    self.label,
                    wait,
                    retries,
                    self.max_retries,
                )
                time.sleep(wait)
