"""MCP 工具的输入输出数据结构。

约定：13 个工具统一返回 ToolResult 信封——
- status：ok（成功）/ not_implemented（骨架占位）/ rejected（被门禁或安全过滤拒绝）/ error（执行出错）
- tool：工具名，便于审计日志对齐
- data：该工具的业务输出（结构见各 *Data 模型，对应任务书第 4 章工具清单的「输出」列）；非 ok 时为 null
- message：给人和 Agent 看的说明（拒绝理由、错误原因、占位说明）

统一信封的理由：后续审批门禁（未批准拒绝执行）和命令安全过滤（命中黑名单拦截）
都需要「结构化地说不」，用同一个 status 字段表达，Agent 侧只需一套处理逻辑。
"""

from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

T = TypeVar("T")

# 去掉首尾空白后不能为空：防止用空格冒充回滚命令。
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

ToolStatus = Literal["ok", "not_implemented", "rejected", "error"]


class ToolResult(BaseModel, Generic[T]):
    """全部 MCP 工具的统一返回信封。"""

    status: ToolStatus = Field(description="ok / not_implemented / rejected / error")
    tool: str = Field(description="工具名")
    data: T | None = Field(default=None, description="业务输出；status 非 ok 时为 null")
    message: str = Field(default="", description="说明文字：拒绝理由、错误原因或占位说明")


# ---------- 公共片段 ----------

NodeHealth = Literal["healthy", "degraded", "down", "unknown"]

MetricName = Literal[
    "disk_used_pct",  # 磁盘使用率（%）
    "cpu_pct",  # CPU 使用率（%）
    "mem_used_pct",  # 内存使用率（%）
    "process_alive",  # 服务进程存活（1/0）
    "port_open",  # 服务端口可连（1/0）
    "http_status",  # 健康检查响应码
    "response_ms",  # 健康检查响应耗时（毫秒）
    "conn_count",  # 当前连接数
    "worker_busy",  # 线程池忙线程数（SOP-03 假死判定）
    "mem_rss_mb",  # 进程常驻内存（MB，SOP-05 泄漏判定）
    "log_bytes",  # 日志文件大小（字节，SOP-01 找占满来源）
    "log_rate_mb_per_min",  # 日志增长速率（MB/分钟，SOP-13）
]


class ProbeSpec(BaseModel):
    """验收探针定义，与 schemas/scenario.schema.json 中 verify_probes 的条目同构。"""

    model_config = ConfigDict(extra="forbid")

    probe_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$", description="探针 id，场景内唯一，如 disk-below-80")
    type: str = Field(pattern=r"^[a-z][a-z0-9_]*$", description="探针类型，如 disk_usage_below、http_status、file_writable、config_equals")
    target: NonBlank = Field(description="探测对象：卷名、文件相对路径、URL 路径或配置项名")
    expect: Any = Field(description="期望值，含义随 type 而定")


# ---------- 观测类 ----------


class NodeInfo(BaseModel):
    node_id: str = Field(description="节点 id，如 hq-app-01")
    role: str = Field(description="节点角色：app、db-sim、ci")
    status: NodeHealth = Field(description="最近一次巡检得出的健康状态")
    last_checked_at: str | None = Field(default=None, description="最近巡检时间，ISO 8601")
    open_incident_id: str | None = Field(default=None, description="未闭环的事故 id，没有则为 null")


class NodeListData(BaseModel):
    nodes: list[NodeInfo]


class MetricPoint(BaseModel):
    ts: str = Field(description="采样时间，ISO 8601")
    value: float


class MetricsData(BaseModel):
    node_id: str
    metric: MetricName
    unit: str = Field(description="单位，如 %、ms、count")
    points: list[MetricPoint]


class LogLine(BaseModel):
    ts: str = Field(description="日志时间，ISO 8601")
    level: str = Field(description="日志级别，如 INFO、WARN、ERROR")
    source: str = Field(description="日志来源文件（节点内相对路径）")
    message: str


class LogsData(BaseModel):
    node_id: str
    lines: list[LogLine]
    truncated: bool = Field(description="结果是否因 limit 被截断")


class ConfigData(BaseModel):
    node_id: str
    key: str
    value: Any = Field(description="当前配置值；配置项不存在时为 null")
    source: str = Field(description="配置来源文件（节点内相对路径）")


# ---------- SOP 检索类 ----------


class SopHit(BaseModel):
    doc_id: str = Field(description="SOP 篇目 id，如 SOP-01")
    title: str = Field(description="篇名")
    section: str = Field(description="片段所在章节，如 排查步骤")
    snippet: str = Field(description="命中片段原文")
    score: float = Field(description="相似度，越大越相关")


class SopSearchData(BaseModel):
    hits: list[SopHit]


class SopDocData(BaseModel):
    doc_id: str
    title: str
    version: str
    content: str = Field(description="SOP Markdown 全文")


# ---------- 方案与审批类 ----------


class PlanStepIn(BaseModel):
    """方案中的一步。回滚命令必填且不能为空：没有回滚命令的方案不许提交审批。"""

    model_config = ConfigDict(extra="forbid")

    command: NonBlank = Field(description="要执行的命令（只作用于模拟节点）")
    expected_effect: NonBlank = Field(description="该步预期效果，供审批人判断与验收对照")
    rollback_command: NonBlank = Field(description="该步的回滚命令，必填且不能为空白")
    snapshot_keys: list[NonBlank] = Field(
        default_factory=list, description="执行该步前须快照原值的配置项，执行控制器据此调用 snapshot_save"
    )


class PlanProposeData(BaseModel):
    plan_id: str


ApprovalState = Literal["pending", "approved", "rejected", "expired"]


class ApprovalData(BaseModel):
    plan_id: str
    state: ApprovalState = Field(description="pending 待批 / approved 批准 / rejected 拒绝 / expired 超时作废")
    approver: str | None = Field(default=None, description="审批人（演示角色名）")
    reason: str | None = Field(default=None, description="拒绝或作废理由；拒绝时必有")
    decided_at: str | None = Field(default=None, description="审批完成时间，ISO 8601")


# ---------- 执行与验收类 ----------


class SnapshotData(BaseModel):
    snapshot_id: str
    node_id: str
    config_keys: list[str] = Field(description="已保存原值的配置项")
    taken_at: str = Field(description="快照时间，ISO 8601")


class ExecStepData(BaseModel):
    plan_id: str
    step_no: int
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


class RollbackStepResult(BaseModel):
    step_no: int
    command: str
    exit_code: int
    output: str


class RollbackData(BaseModel):
    plan_id: str
    snapshot_id: str | None
    steps: list[RollbackStepResult]
    restored: bool = Field(description="是否已恢复到执行前快照状态")


class ProbeResult(BaseModel):
    probe_id: str
    passed: bool
    observed: Any = Field(description="实测值")
    expected: Any = Field(description="期望值")


class VerifyData(BaseModel):
    node_id: str
    results: list[ProbeResult]
    all_passed: bool


# ---------- 事故记录类 ----------

NoteType = Literal["handoff", "note"]


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["metric", "log", "config", "sop", "probe", "other"] = Field(description="证据类别")
    ref: str = Field(description="证据出处，如 metrics_query:hq-app-01/disk_used_pct、SOP-01#排查步骤")
    summary: str = Field(description="证据要点，如 disk_used_pct=98.4 持续 10 分钟")


class EvidencePack(BaseModel):
    """证据包。转人工记录须带齐根因判断、已查证据、已排除项、建议人工动作（四期在工具实现里强制）。"""

    model_config = ConfigDict(extra="forbid")

    summary: NonBlank = Field(description="一句话概述")
    root_cause: str | None = Field(default=None, description="根因判断；备注类可为空")
    evidence: list[EvidenceItem] = Field(default_factory=list, description="已查证据")
    excluded: list[str] = Field(default_factory=list, description="已排除的可能原因")
    suggested_actions: list[str] = Field(default_factory=list, description="建议的人工动作")


class IncidentNoteData(BaseModel):
    note_id: str
    incident_id: str
    recorded_at: str = Field(description="记录时间，ISO 8601")
