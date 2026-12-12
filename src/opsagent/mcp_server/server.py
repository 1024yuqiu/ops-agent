"""MCP 服务入口：按登记表注册 13 个工具并启动。

启动方式：
- `uv run ops-agent-mcp`            stdio（默认，由 Agent 进程拉起子进程通信）
- OPSAGENT_MCP_TRANSPORT=streamable-http 时监听 OPSAGENT_MCP_HOST:OPSAGENT_MCP_PORT（默认只绑 127.0.0.1）

stdio 模式下标准输出是协议通道，任何日志只能写标准错误。
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

import opsagent.mcp_server.tools  # noqa: F401  导入即完成工具登记
from opsagent import __version__
from opsagent.config import Settings, load_settings
from opsagent.mcp_server.registry import registered_tools

SERVER_NAME = "ops-agent"

INSTRUCTIONS = (
    "服务器运维 Agent 的工具服务。只作用于本机模拟节点，数据全部合成。"
    "处置顺序：观测与 SOP 检索 → plan_propose 提交带回滚命令的方案 → 等待人工审批 → "
    "snapshot_save → exec_step_run 逐步执行 → verify_check 验收 → 失败时 rollback_run；"
    "不可自动修的故障用 incident_note 落转人工记录。"
)


def build_server(settings: Settings | None = None) -> MCPServer:
    """构建 MCPServer 并注册全部工具。工具清单与任务书不一致时直接抛错。"""
    settings = settings or load_settings()
    server = MCPServer(
        name=SERVER_NAME,
        title="ops-agent MCP 工具服务",
        instructions=INSTRUCTIONS,
        version=__version__,
        log_level=settings.log_level,  # type: ignore[arg-type]
    )
    for tool in registered_tools():
        server.add_tool(
            tool.fn,
            name=tool.name,
            title=tool.title,
            annotations=ToolAnnotations(
                title=tool.title,
                readOnlyHint=tool.read_only,
                destructiveHint=tool.destructive,
                idempotentHint=tool.idempotent,
                openWorldHint=False,  # 只作用于本机模拟节点
            ),
            meta={
                "opsagent/requires_approval": tool.requires_approval,
                "opsagent/module": tool.module,
                "opsagent/phase": tool.phase,
            },
        )
    return server


def main() -> None:
    settings = load_settings()
    server = build_server(settings)
    if settings.mcp_transport == "streamable-http":
        server.run("streamable-http", host=settings.mcp_host, port=settings.mcp_port)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
