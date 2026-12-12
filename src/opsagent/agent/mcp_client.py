"""Agent 侧的 MCP 客户端：以子进程 + stdio 拉起本仓库的 MCP 服务，按工具名调用并取回结构化结果。

诊断 Agent 只经这里取数（node_list、metrics_query、logs_query、config_get、sop_search、sop_get_doc），
不直接读节点状态文件。服务进程的数据目录、事故库、SOP 目录由 Settings 决定，经环境变量传给子进程。

返回约定：call() 返回工具的 ToolResult 信封（dict：status / tool / data / message）。
- 协议层参数校验失败（is_error=true）也包装成 status=error 的信封返回，message 带原文，调用方按 status 分支；
- 传输层异常（子进程退出、超时）抛 ToolTransportError，由调用方决定是否重试。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Protocol

from mcp import Client, StdioServerParameters

from opsagent.config import Settings


class ToolTransportError(RuntimeError):
    """MCP 传输层失败：服务进程没起来、中途退出或调用超时。"""


class ToolClient(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def server_env(settings: Settings) -> dict[str, str]:
    """子进程环境：去掉调用方的 OPSAGENT_*，只传数据目录、事故库与执行通道相关的几项。
    不传模型密钥、Webhook 令牌与通知凭据；事故库密码（MySQL / PostgreSQL 时）是服务进程落库必需的，只进子进程环境。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPSAGENT_")}
    env.update({
        "PYTHONUTF8": "1",
        "OPSAGENT_HOME": str(settings.home),
        "OPSAGENT_DATA_DIR": str(settings.data_dir),
        "OPSAGENT_DB_PATH": str(settings.db_path),
        "OPSAGENT_SOP_DIR": str(settings.sop_dir),
        "OPSAGENT_NODE_COUNT": str(settings.node_count),
        # 指标数据源开关要带进服务进程，诊断才能无感切到 Prometheus（不含任何凭据）
        "OPSAGENT_METRICS_SOURCE": settings.metrics_source,
        "OPSAGENT_PROMETHEUS_URL": settings.prometheus_url,
        "OPSAGENT_PROMETHEUS_TIMEOUT_S": str(settings.prometheus_timeout_s),
        "OPSAGENT_LOG_LEVEL": "WARNING",
        "OPSAGENT_MCP_TRANSPORT": "stdio",
        # 三期：方案/执行类工具在服务进程里落库与执行，事故库引擎、审批时限与执行通道要与调用方一致
        "OPSAGENT_APPROVAL_TIMEOUT_S": str(settings.approval_timeout_s),
        "OPSAGENT_DB_ENGINE": settings.db_engine,
        "OPSAGENT_DB_HOST": settings.db_host,
        "OPSAGENT_DB_PORT": str(settings.db_port),
        "OPSAGENT_DB_NAME": settings.db_name,
        "OPSAGENT_DB_USER": settings.db_user,
        "OPSAGENT_DB_PASSWORD": settings.db_password,  # 只进子进程环境，不进日志
        "OPSAGENT_EXEC_CHANNEL": settings.exec_channel,
        "OPSAGENT_SSH_HOST": settings.ssh_host,
        "OPSAGENT_SSH_PORT": str(settings.ssh_port),
        "OPSAGENT_SSH_USER": settings.ssh_user,
        "OPSAGENT_SSH_KEY_PATH": settings.ssh_key_path,
        "OPSAGENT_SSH_KNOWN_HOSTS": settings.ssh_known_hosts,
        "OPSAGENT_SSH_TIMEOUT_S": str(settings.ssh_timeout_s),
        "OPSAGENT_SSH_NODECTL": settings.ssh_nodectl,
    })
    return env


class McpToolClient:
    """async with McpToolClient(settings) as client: await client.call("node_list", {})"""

    def __init__(self, settings: Settings, timeout_s: float = 30.0) -> None:
        self.settings = settings
        self.timeout_s = timeout_s
        self._client: Client | None = None

    async def __aenter__(self) -> McpToolClient:
        params = StdioServerParameters(command=sys.executable, args=["-m", "opsagent.mcp_server"],
                                       env=server_env(self.settings), cwd=str(self.settings.home))
        client = Client(params, read_timeout_seconds=self.timeout_s)
        try:
            await client.__aenter__()
        except Exception as exc:  # noqa: BLE001  子进程起不来：统一成传输错误
            raise ToolTransportError(f"MCP 服务启动失败：{type(exc).__name__}: {exc}") from exc
        self._client = client
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.__aexit__(*exc_info)

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._client is None:
            raise ToolTransportError("MCP 客户端未连接")
        try:
            res = await self._client.call_tool(name, arguments)
        except Exception as exc:  # noqa: BLE001
            raise ToolTransportError(f"{type(exc).__name__}: {exc}") from exc
        if res.is_error:
            text = " ".join(getattr(c, "text", "") for c in res.content or [])
            return {"status": "error", "tool": name, "data": None, "message": f"协议层拒绝：{text}".strip()}
        sc = res.structured_content
        if not isinstance(sc, dict) or "status" not in sc:
            return {"status": "error", "tool": name, "data": None, "message": "工具没有返回结构化结果"}
        return sc
