"""执行与验收类工具：快照、逐步执行、回滚、验收探针（三期接实）。

这里的工具只做参数校验与结果封装，真正的动作全部转交执行安全层（opsagent.safety.executor：审批门禁 + 命令安全过滤
+ 快照/回滚），再经执行通道（opsagent.safety.channel：模拟节点或 SSH）作用到节点。工具层不直接碰节点，也不提供绕过安全层的路径。
"""

from typing import Annotated

from pydantic import Field

from opsagent.mcp_server.models import (
    ExecStepData,
    ProbeSpec,
    RollbackData,
    SnapshotData,
    ToolResult,
    VerifyData,
)
from opsagent.mcp_server.registry import mcp_tool
from opsagent.mcp_server.tools.observe import NodeId
from opsagent.mcp_server.tools.plan import PlanId


def _gate():
    from opsagent.safety.executor import ExecutionGate  # noqa: PLC0415

    return ExecutionGate.from_settings()


@mcp_tool(title="保存执行前快照", phase="三期", read_only=False, idempotent=False)
def snapshot_save(
    node_id: NodeId,
    config_keys: Annotated[list[str], Field(min_length=1, description="要保存原值的配置项集合，如 [\"server.port\"]")],
    plan_id: Annotated[PlanId | None, Field(description="所属方案；给了就把快照挂到该方案（执行前强制），并自动并入方案各步的 snapshot_keys")] = None,
) -> ToolResult[SnapshotData]:
    """动手前保存节点配置原值快照（另含节点状态指纹），回滚以此为准。方案执行前强制调用。

    输入：node_id 节点 id；config_keys 要保存原值的配置项集合（至少一项）；plan_id 所属方案（方案执行前必须带）。
    带 plan_id 时：方案必须已批准、尚未开始执行，且属于该节点。
    输出：data 含 snapshot_id、node_id、config_keys（实际保存的配置项）、taken_at（快照时间）。
    """
    return _gate().snapshot(node_id, list(config_keys), plan_id)


@mcp_tool(
    title="执行方案步骤",
    phase="三期",
    requires_approval=True,
    read_only=False,
    destructive=True,
    idempotent=False,
)
def exec_step_run(
    plan_id: PlanId,
    step_no: Annotated[int, Field(ge=1, description="步骤序号，从 1 开始")],
) -> ToolResult[ExecStepData]:
    """执行已批准方案中的一步。需审批：服务端校验方案状态为 approved，否则直接拒绝（审计 exec_denied）。

    执行前强制经过命令安全过滤（黑名单与危险模式命中即拦截并记审计 filter_blocked）；同一方案同一步只许执行一次；
    须按顺序执行、须先保存执行前快照。命令经执行通道（模拟节点或 SSH，OPSAGENT_EXEC_CHANNEL）作用到节点。
    输入：plan_id 方案 id；step_no 步骤序号（从 1 开始）。
    输出：data 含 plan_id、step_no、command、exit_code、stdout、stderr、duration_ms；退出码非 0 时 status=error，方案中止。
    被门禁或过滤拦下时 status=rejected，message 写明原因。
    """
    return _gate().exec_step(plan_id, step_no)


@mcp_tool(title="回滚方案", phase="三期", read_only=False, destructive=True, idempotent=False)
def rollback_run(
    plan_id: PlanId,
    trigger: Annotated[str, Field(pattern=r"^(verify_failed|exec_failed)$", description="触发原因：verify_failed 验收未通过 / exec_failed 执行异常")] = "verify_failed",
) -> ToolResult[RollbackData]:
    """按方案回滚命令倒序回滚，退回执行前快照状态。在原审批范围内，验收失败或执行异常时自动触发并通知。

    回滚命令同样过命令安全过滤、走执行通道；回滚后与执行前快照逐项比对，配置项仍有差异就按快照值写回。
    事故标记为「已回滚，转人工复核」，并附证据包（执行输出、未通过的探针、回滚输出）。同一方案只回滚一次。
    输入：plan_id 方案 id；trigger 触发原因。
    输出：data 含 plan_id、snapshot_id、steps（[{step_no, command, exit_code, output}] 实际执行的回滚步骤；
    step_no=0 表示按快照写回的配置项）、restored（是否已恢复到执行前快照状态）。
    """
    return _gate().rollback(plan_id, trigger)


@mcp_tool(title="验收探针", phase="三期", read_only=False)
def verify_check(
    node_id: NodeId,
    probes: Annotated[list[ProbeSpec], Field(min_length=1, description="场景探针集")],
    plan_id: Annotated[PlanId | None, Field(description="所属方案；给了且方案已全部执行成功，就把验收结果写入事故记录（通过即关闭事故）")] = None,
) -> ToolResult[VerifyData]:
    """按探针集逐项检查节点状态，判定修复是否成功。对节点只读；带 plan_id 时把验收结果写入事故记录。

    探针类型除场景定义里的各类外，另有 node_rule_clear（复跑健康探针，告警规则不再点亮）与 node_healthy。
    输入：node_id 节点 id；probes 探针数组，每项含 probe_id、type、target、expect
    （与 schemas/scenario.schema.json 的 verify_probes 同构）；plan_id 可选。
    输出：data 含 node_id、results（[{probe_id, passed, observed, expected}]）、all_passed。
    """
    return _gate().verify(node_id, [p.model_dump() for p in probes], plan_id)
