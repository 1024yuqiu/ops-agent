"""事故记录类工具：写转人工记录或备注。只记录，不流转、不催办（工单系统不属于本作品）。"""

from typing import Annotated

from pydantic import Field

from opsagent.mcp_server.models import (
    EvidencePack,
    IncidentNoteData,
    NoteType,
    ToolResult,
)
from opsagent.mcp_server.registry import mcp_tool
from opsagent.mcp_server.tools._placeholder import not_implemented
from opsagent.mcp_server.tools.plan import IncidentId


@mcp_tool(title="事故记录", phase="四期", read_only=False, idempotent=False)
def incident_note(
    incident_id: IncidentId,
    note_type: Annotated[NoteType, Field(description="handoff 转人工 / note 备注")],
    evidence: Annotated[EvidencePack, Field(description="证据包")],
) -> ToolResult[IncidentNoteData]:
    """为事故落一条转人工记录或备注。

    输入：incident_id 事故 id；note_type 类型（handoff 转人工 / note 备注）；
    evidence 证据包：summary 概述、root_cause 根因判断、evidence 已查证据（[{kind, ref, summary}]）、
    excluded 已排除项、suggested_actions 建议人工动作。转人工记录应带齐后四项。
    输出：data 含 note_id、incident_id、recorded_at。
    """
    return not_implemented(IncidentNoteData, "incident_note", "四期")
