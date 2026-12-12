"""观测类服务：node_list、metrics_query、logs_query、config_get 背后的实现。

全部只读。返回统一信封 ToolResult：
- 成功 status=ok；
- 节点不存在、状态文件损坏、指标或对象不存在 status=error，message 写明原因与可选项；
- config_get 查不到配置项不算错误：status=ok、value=null（与工具说明一致）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from opsagent.config import Settings, load_settings
from opsagent.mcp_server.models import (
    ConfigData,
    LogLine,
    LogsData,
    MetricPoint,
    MetricsData,
    NodeInfo,
    NodeListData,
    ToolResult,
)
from opsagent.nodes.model import iso
from opsagent.nodes.simulator import MetricNotFound, NodeSimulator, NodeStateError, UnknownNodeError
from opsagent.services.prometheus import PrometheusError, PrometheusMetrics

# 与 schemas/incident_audit.sql 一致：只有 resolved / dismissed 算闭环。
_CLOSED = ("resolved", "dismissed")


def _database(settings: Settings) -> Any:
    from opsagent.store.sql import Database  # noqa: PLC0415

    return Database(settings)


class ObserveService:
    def __init__(self, simulator: NodeSimulator, db_path: Path | Any | None = None,
                 prometheus: PrometheusMetrics | None = None) -> None:
        self.sim = simulator
        self.db_path = db_path
        # 指标数据源开关：None = 本地模拟节点（默认）；非 None = Prometheus，不可达时报错、不回退本地
        self.prometheus = prometheus

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ObserveService:
        """按配置建服务，并保证四台（或 OPSAGENT_NODE_COUNT 台）节点已有状态文件（只补缺，不覆盖）。"""
        settings = settings or load_settings()
        sim = NodeSimulator.from_settings(settings)
        sim.ensure_initialized()
        prom = (PrometheusMetrics(settings.prometheus_url, settings.prometheus_timeout_s)
                if settings.metrics_source == "prometheus" else None)
        return cls(sim, settings.db_path if settings.db_engine == "sqlite" else _database(settings), prom)

    # ----- node_list -----

    def node_list(self) -> ToolResult[NodeListData]:
        nodes: list[NodeInfo] = []
        problems: list[str] = []
        for node_id in self.sim.node_ids:
            try:
                report = self.sim.probe(node_id)
                role, status, checked = self.sim.state(node_id).role, report.status, iso(report.checked_at)
                if not report.healthy:
                    problems.append(report.summary())
            except NodeStateError as exc:
                role, status, checked = "unknown", "unknown", None
                problems.append(f"{node_id}: unknown — {str(exc).splitlines()[0]}")
            nodes.append(NodeInfo(node_id=node_id, role=role, status=status, last_checked_at=checked,  # type: ignore[arg-type]
                                  open_incident_id=self._open_incident(node_id)))
        message = f"{len(nodes)} 台节点全部健康。" if not problems else "；".join(problems)
        return ToolResult[NodeListData](status="ok", tool="node_list", data=NodeListData(nodes=nodes), message=message)

    def _open_incident(self, node_id: str) -> str | None:
        """该节点未闭环的事故 id。事故库还不存在或还没建表（二期前）时为 None。"""
        if self.db_path is None:
            return None
        from opsagent.store.sql import Database  # noqa: PLC0415

        db = Database.resolve(self.db_path)
        conn = db.open_ro()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT incident_id FROM incidents WHERE node_id = ? AND status NOT IN (?, ?) "
                "ORDER BY detected_at DESC LIMIT 1", (node_id, *_CLOSED),
            ).fetchone()
        except db.errors as exc:
            text = str(exc).lower()
            if "no such table" in text or "doesn't exist" in text or "does not exist" in text:
                return None
            raise
        finally:
            conn.close()
        return row[0] if row else None

    # ----- metrics_query -----

    def metrics_query(self, node_id: str, metric: str, window_minutes: int,
                      scope: str | None = None) -> ToolResult[MetricsData]:
        try:
            if self.prometheus is None:
                result = self.sim.metric_series(node_id, metric, window_minutes, scope)
            else:
                if node_id not in self.sim.node_ids:  # 节点清单仍以本地配置为准，未知节点与本地模式同样报错
                    raise UnknownNodeError(node_id, self.sim.node_ids)
                result = self.prometheus.metric_series(node_id, metric, window_minutes, scope)
        except (UnknownNodeError, NodeStateError, MetricNotFound, PrometheusError) as exc:
            return ToolResult[MetricsData](status="error", tool="metrics_query", message=str(exc))
        data = MetricsData(node_id=node_id, metric=metric, unit=result.unit,  # type: ignore[arg-type]
                           points=[MetricPoint(ts=t, value=v) for t, v in result.points])
        return ToolResult[MetricsData](status="ok", tool="metrics_query", data=data)

    # ----- logs_query -----

    def logs_query(self, node_id: str, keyword: str | None, window_minutes: int, limit: int) -> ToolResult[LogsData]:
        try:
            result = self.sim.logs(node_id, keyword, window_minutes, limit)
        except (UnknownNodeError, NodeStateError) as exc:
            return ToolResult[LogsData](status="error", tool="logs_query", message=str(exc))
        data = LogsData(node_id=node_id, truncated=result.truncated,
                        lines=[LogLine(ts=t, level=lv, source=s, message=m) for t, lv, s, m in result.lines])
        note = f"超过 limit={limit}，只返回最近的 {limit} 行。" if result.truncated else ""
        return ToolResult[LogsData](status="ok", tool="logs_query", data=data, message=note)

    # ----- config_get -----

    def config_get(self, node_id: str, key: str) -> ToolResult[ConfigData]:
        try:
            result = self.sim.config_get(node_id, key)
        except (UnknownNodeError, NodeStateError) as exc:
            return ToolResult[ConfigData](status="error", tool="config_get", message=str(exc))
        note = "" if result.resolved_key else f"节点 {node_id} 没有配置项 {key!r}。"
        return ToolResult[ConfigData](
            status="ok", tool="config_get", message=note,
            data=ConfigData(node_id=node_id, key=key, value=result.value, source=result.source),
        )
