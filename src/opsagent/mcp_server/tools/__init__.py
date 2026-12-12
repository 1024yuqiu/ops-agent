"""MCP 工具实现，按职责分模块：

- observe    node_list、metrics_query、logs_query、config_get
- knowledge  sop_search、sop_get_doc
- plan       plan_propose、approval_status
- execution  snapshot_save、exec_step_run、rollback_run、verify_check
- incident   incident_note

导入本包即完成全部工具登记（见 registry.mcp_tool）。
"""

from opsagent.mcp_server.tools import execution, incident, knowledge, observe, plan

__all__ = ["execution", "incident", "knowledge", "observe", "plan"]
