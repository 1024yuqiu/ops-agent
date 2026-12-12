"""观测类工具：节点清单、指标、日志、配置。全部只读，不需审批。

工具函数只声明参数并转发；读模拟节点、拼返回结构都在 opsagent.services.observe，
节点状态模型与健康探针在 opsagent.nodes。
"""

from typing import Annotated

from pydantic import Field

from opsagent.mcp_server.models import (
    ConfigData,
    LogsData,
    MetricName,
    MetricsData,
    NodeListData,
    ToolResult,
)
from opsagent.mcp_server.registry import mcp_tool
from opsagent.services.observe import ObserveService

NodeId = Annotated[
    str,
    Field(pattern=r"^[a-z][a-z0-9-]*$", description="模拟节点 id：hq-app-01、hq-db-01、prod-app-01、ci-01"),
]
WindowMinutes = Annotated[int, Field(ge=1, le=1440, description="时间窗：从现在往前推的分钟数")]


@mcp_tool(title="节点清单", phase="一期（模拟节点与健康探针）")
def node_list() -> ToolResult[NodeListData]:
    """列出全部模拟节点及其当前状态。

    输入：无。
    输出：data.nodes 为节点数组，每项含 node_id、role、status（healthy/degraded/down/unknown）、
    last_checked_at（最近巡检时间）、open_incident_id（未闭环事故 id，没有则为 null）。
    每次调用现场跑一遍健康探针；有节点不健康时，message 逐台写明原因。
    """
    return ObserveService.from_settings().node_list()


@mcp_tool(title="指标查询", phase="一期（模拟节点与健康探针）")
def metrics_query(
    node_id: NodeId,
    metric: Annotated[MetricName, Field(description="指标名")],
    window_minutes: WindowMinutes = 15,
    scope: Annotated[
        str | None,
        Field(description="可选。指标作用对象：服务名（如 crm-api）、卷名（如 data）或日志文件（如 logs/oa-web.log）；"
                          "为空取节点级值，没有节点级值的指标按含义汇总各对象（磁盘取最满的卷）"),
    ] = None,
) -> ToolResult[MetricsData]:
    """查询某节点某项指标在时间窗内的数值序列。

    输入：node_id 节点 id；metric 指标名（disk_used_pct、cpu_pct、mem_used_pct、process_alive、
    port_open、http_status、response_ms、conn_count、worker_busy、mem_rss_mb、log_bytes、
    log_rate_mb_per_min）；window_minutes 时间窗分钟数，默认 15；scope 可选，指定服务、卷或日志文件。
    输出：data 含 node_id、metric、unit（单位）、points（[{ts, value}] 按时间升序）。
    http_status 为 0 表示健康检查无响应（超时或连接被拒）。节点或对象不存在时 status=error，message 列出可选项。
    """
    return ObserveService.from_settings().metrics_query(node_id, metric, window_minutes, scope)


@mcp_tool(title="日志查询", phase="一期（模拟节点与健康探针）")
def logs_query(
    node_id: NodeId,
    keyword: Annotated[str | None, Field(description="关键字，不区分大小写；为空则不过滤")] = None,
    window_minutes: WindowMinutes = 15,
    limit: Annotated[int, Field(ge=1, le=1000, description="最多返回行数")] = 200,
) -> ToolResult[LogsData]:
    """按关键字和时间窗查询某节点的日志行。

    输入：node_id 节点 id；keyword 关键字（可空）；window_minutes 时间窗分钟数，默认 15；
    limit 最多返回行数，默认 200。
    输出：data 含 node_id、lines（[{ts, level, source, message}] 按时间升序）、
    truncated（是否因 limit 截断；截断时保留最近的 limit 行）。
    """
    return ObserveService.from_settings().logs_query(node_id, keyword, window_minutes, limit)


@mcp_tool(title="配置读取", phase="一期（模拟节点与健康探针）")
def config_get(
    node_id: NodeId,
    key: Annotated[str, Field(min_length=1, description="配置项名，点分层级，如 service.oa-web.port、log.rotate.enabled")],
) -> ToolResult[ConfigData]:
    """读取某节点某个配置项的当前值。

    输入：node_id 节点 id；key 配置项名（如 service.oa-web.port、log.rotate.enabled）。
    也接受 SOP 里的简写：省略 service. 前缀（saas-api.timeout_ms），以及 pool.size、timeout_ms
    （指向该节点的主服务）。
    输出：data 含 node_id、key（原样回显所查的键）、value（当前值，不存在为 null）、source（配置来源文件）。
    """
    return ObserveService.from_settings().config_get(node_id, key)
