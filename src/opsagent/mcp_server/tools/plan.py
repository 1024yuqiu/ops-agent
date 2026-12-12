"""方案与审批类工具：提交修复方案、查询审批状态（三期接实）。

审批动作本身只发生在演示台审批页（人点批准/驳回），这里没有、也不许有「批准」工具，
Agent 只能提交方案和查询结果。方案与审批结果写入事故记录与审计日志（opsagent.store.remediation），
校验与安全过滤在执行安全层（opsagent.safety.executor）。
"""

from typing import Annotated

from pydantic import Field

from opsagent.mcp_server.models import (
    ApprovalData,
    NonBlank,
    PlanProposeData,
    PlanStepIn,
    ProbeSpec,
    ToolResult,
)
from opsagent.mcp_server.registry import mcp_tool

IncidentId = Annotated[str, Field(pattern=r"^INC-[0-9A-Za-z-]+$", description="事故 id，如 INC-20261211-0001")]
PlanId = Annotated[str, Field(pattern=r"^PLAN-[0-9A-Za-z-]+$", description="方案 id，如 PLAN-20261211-0001")]


def _gate():
    from opsagent.safety.executor import ExecutionGate  # noqa: PLC0415  延迟导入：工具登记不依赖执行层

    return ExecutionGate.from_settings()


@mcp_tool(title="提交修复方案", phase="三期", read_only=False, idempotent=False)
def plan_propose(
    incident_id: IncidentId,
    steps: Annotated[list[PlanStepIn], Field(min_length=1, description="方案步骤，按执行顺序排列")],
    verify_probes: Annotated[list[ProbeSpec] | None, Field(description="验收探针集（执行完由 verify_check 逐项判定）；必填至少一项")] = None,
    summary: Annotated[str, Field(description="方案说明（给审批人看）")] = "",
    sop_refs: Annotated[list[NonBlank] | None, Field(description="方案依据的 SOP 篇目与章节，如 [\"SOP-01 处置命令\"]")] = None,
    preconditions: Annotated[list[str] | None, Field(description="审批前须人工核验的前提（来自诊断结论）")] = None,
    diagnosis_id: Annotated[str | None, Field(description="方案依据的诊断号")] = None,
    rollback_order: Annotated[str, Field(pattern=r"^(reverse|forward)$", description="回滚顺序：reverse 按步骤逆序（默认）/ forward 按步骤顺序（以 SOP 回滚方法为准）")] = "reverse",
    residual_symptoms: Annotated[dict[str, str] | None, Field(description="SOP 写明处置后允许暂留的症状（告警规则 → 依据），审批人可见，不进复跑探针")] = None,
) -> ToolResult[PlanProposeData]:
    """为某事故提交修复方案，进入待审批状态。只生成方案，不执行任何命令。

    输入：incident_id 事故 id；steps 步骤数组，每步含 command（命令）、expected_effect（预期效果）、
    rollback_command（回滚命令，必填且非空——没有回滚命令的方案不许提交审批）、
    snapshot_keys（可选，执行该步前须快照的配置项；执行控制器据此先调 snapshot_save）；
    verify_probes 验收探针（至少一项）；summary / sop_refs / preconditions / diagnosis_id 供审批人参考。
    每条命令与回滚命令在提交时先过命令安全过滤，命中即拒（status=rejected）并记审计 filter_blocked。
    只有诊断结论为「可自动修」的事故能提交。
    输出：data.plan_id 新方案 id。方案提交后推送到演示台审批区，状态为 pending。
    """
    return _gate().propose(incident_id, [s.model_dump() for s in steps],
                           [p.model_dump() for p in verify_probes] if verify_probes else None,
                           summary, list(sop_refs or []), list(preconditions or []), diagnosis_id, rollback_order=rollback_order,
                           residual_symptoms=dict(residual_symptoms or {}))


@mcp_tool(title="查询审批状态", phase="三期")
def approval_status(plan_id: PlanId) -> ToolResult[ApprovalData]:
    """查询方案的审批状态。待批超过 OPSAGENT_APPROVAL_TIMEOUT_S 时在此自动作废并留痕。

    输入：plan_id 方案 id。
    输出：data 含 plan_id、state（pending 待批 / approved 批准 / rejected 拒绝 / expired 超时作废）、
    approver（审批人）、reason（拒绝或作废理由，拒绝时必有）、decided_at（审批完成时间）。
    """
    return _gate().approval(plan_id)
