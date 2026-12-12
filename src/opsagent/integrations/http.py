"""适配器共用的最小 HTTP JSON 客户端（标准库 urllib）：超时、状态码与 JSON 校验、令牌不进异常文本。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class IntegrationError(RuntimeError):
    """对端不可达、HTTP 错误、返回体不合契约。"""


def request_json(method: str, url: str, *, headers: dict[str, str] | None = None, body: Any = None, timeout: float = 5.0,
                 secrets: tuple[str, ...] = ()) -> Any:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)

    def scrub(text: str) -> str:
        for s in secrets:
            if s:
                text = text.replace(s, "***")
        return text

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  地址来自配置，只允许 http(s)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise IntegrationError(scrub(f"{method} {url} 返回 HTTP {exc.code}")) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise IntegrationError(scrub(f"{method} {url} 不可达：{exc}")) from None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise IntegrationError(scrub(f"{method} {url} 返回的不是 JSON")) from None
