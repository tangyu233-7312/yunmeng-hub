"""协议测试共用的本地 HTTP 传输，保留真实适配器和请求解析。"""

from unittest.mock import patch

import httpx

from app.llm import create_provider
from app.llm.base import BaseLLMProvider


def mock_provider(handler, **options) -> BaseLLMProvider:
    # 在构造期注入，避免先初始化真实连接池再丢弃，也不会额外读取系统代理。
    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=30)
    with patch("app.llm.base.build_client", return_value=client):
        return create_provider(**options)
