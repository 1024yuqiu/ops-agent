"""骨架期的占位返回。"""

from typing import TypeVar

from pydantic import BaseModel

from opsagent.mcp_server.models import ToolResult

D = TypeVar("D", bound=BaseModel)


def not_implemented(data_model: type[D], tool: str, phase: str) -> ToolResult[D]:
    """返回结构化占位结果：status=not_implemented，data=null，不触碰任何节点或数据。"""
    return ToolResult[data_model](
        status="not_implemented",
        tool=tool,
        data=None,
        message=f"一期骨架占位：{tool} 的实现计划在{phase}填入。",
    )
