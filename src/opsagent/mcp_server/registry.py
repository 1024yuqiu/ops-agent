"""MCP 工具登记表。

各工具模块用 @mcp_tool 声明工具及其治理属性（是否需审批、是否只读等），
server.build_server() 按登记表统一注册到 MCPServer，并核对与 EXPECTED_TOOLS 一致，
多一个、少一个都在启动时直接报错，防止工具清单与任务书第 4 章悄悄走样。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

# 任务书第 4 章 MCP 工具清单，顺序与表格一致。
EXPECTED_TOOLS: tuple[str, ...] = (
    "node_list",
    "metrics_query",
    "logs_query",
    "config_get",
    "sop_search",
    "sop_get_doc",
    "plan_propose",
    "approval_status",
    "snapshot_save",
    "exec_step_run",
    "rollback_run",
    "verify_check",
    "incident_note",
)


@dataclass(frozen=True)
class ToolDef:
    """一个工具的登记信息。"""

    fn: Callable[..., Any]
    name: str
    title: str
    module: str
    requires_approval: bool
    read_only: bool
    destructive: bool
    idempotent: bool
    phase: str  # 计划在哪一期填实现


_REGISTRY: dict[str, ToolDef] = {}


def mcp_tool(
    *,
    title: str,
    phase: str,
    requires_approval: bool = False,
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
) -> Callable[[F], F]:
    """把函数登记为 MCP 工具；函数名即工具名，docstring 即工具说明。"""

    def decorator(fn: F) -> F:
        name = fn.__name__
        if name in _REGISTRY:
            raise RuntimeError(f"MCP 工具重复登记：{name}")
        _REGISTRY[name] = ToolDef(
            fn=fn,
            name=name,
            title=title,
            module=fn.__module__,
            requires_approval=requires_approval,
            read_only=read_only,
            destructive=destructive,
            idempotent=idempotent,
            phase=phase,
        )
        return fn

    return decorator


def registered_tools() -> list[ToolDef]:
    """按 EXPECTED_TOOLS 顺序返回已登记的工具；清单不一致时抛错。"""
    names = set(_REGISTRY)
    expected = set(EXPECTED_TOOLS)
    if names != expected:
        missing = sorted(expected - names)
        extra = sorted(names - expected)
        raise RuntimeError(f"MCP 工具登记与清单不一致：缺 {missing}，多 {extra}")
    return [_REGISTRY[n] for n in EXPECTED_TOOLS]
