"""模拟节点的读取门面：健康探针、指标、日志、配置。

模拟节点在本机以「状态文件」形式存在（var/nodes/<node_id>/state.json，模型见 model.py，
基线见 baseline.py，存储见 store.py），不起真实进程、不占真实磁盘、不碰任何真实系统。
MCP 观测类工具经 opsagent.services.observe 调用本门面；本门面只读，不改任何状态。
写状态的入口（故障注入、受控执行）在后续单里经 NodeStore.update 接入。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from opsagent.config import Settings, load_settings
from opsagent.nodes.baseline import NODE_IDS
from opsagent.nodes.model import NodeState, iso
from opsagent.nodes.probe import HealthReport, evaluate
from opsagent.nodes.series import AGGREGATORS, METRIC_UNITS, sample, step_for
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError, utcnow

__all__ = [
    "NODE_IDS",
    "ConfigResult",
    "LogResult",
    "MetricNotFound",
    "MetricResult",
    "NodeSimulator",
    "NodeStateError",
    "UnknownNodeError",
]


class MetricNotFound(LookupError):
    """该节点没有这个指标，或指定的对象不存在。"""


@dataclass(frozen=True)
class MetricResult:
    unit: str
    points: list[tuple[str, float]]


@dataclass(frozen=True)
class LogResult:
    lines: list[tuple[str, str, str, str]]  # (ts, level, source, message)
    truncated: bool


@dataclass(frozen=True)
class ConfigResult:
    value: Any
    source: str
    resolved_key: str | None  # 配置里的规范键；配置项不存在为 None


def config_source(key: str) -> str:
    """配置项所在的配置文件（节点内相对路径），按键前缀归类。"""
    parts = key.split(".")
    if parts[0] == "service" and len(parts) > 2:
        return f"conf/{parts[1]}.yaml"
    if parts[0] == "scheduler":
        return "conf/scheduler.yaml"
    if parts[0] in ("log", "fs"):
        return "conf/logging.yaml"
    if parts[0] == "backup":
        return "conf/backup.yaml"
    return "conf/node.yaml"


def _scope_matches(candidate: str, scope: str) -> bool:
    """对象名匹配：完整一致，或日志文件的文件名/不带扩展名的文件名一致（oa-web、oa-web.log、logs/oa-web.log）。"""
    if candidate == scope:
        return True
    base = candidate.rsplit("/", 1)[-1]
    return scope in (base, base.rsplit(".", 1)[0])


class NodeSimulator:
    def __init__(self, store: NodeStore) -> None:
        self.store = store

    @classmethod
    def from_settings(cls, settings: Settings | None = None, clock: Callable[[], datetime] = utcnow) -> NodeSimulator:
        return cls(NodeStore.from_settings(settings or load_settings(), clock))

    @property
    def node_ids(self) -> tuple[str, ...]:
        return self.store.node_ids

    def ensure_initialized(self) -> list[str]:
        return self.store.ensure_initialized()

    def state(self, node_id: str) -> NodeState:
        return self.store.load(node_id)

    # ----- 健康探针 -----

    def probe(self, node_id: str) -> HealthReport:
        return evaluate(self.store.load(node_id), self.store.clock())

    # ----- 指标 -----

    def metric_series(self, node_id: str, metric: str, window_minutes: int, scope: str | None = None) -> MetricResult:
        """查指标序列。

        scope 为空：有节点级序列用节点级（如 cpu_pct、mem_used_pct、conn_count），否则把各对象的序列按
        指标含义汇总（磁盘取各卷最大值、进程存活取最小值、健康检查码任一无响应即 0 等）。
        scope 非空：只取匹配的对象（服务名、卷名、日志文件）。
        """
        state = self.store.load(node_id)
        prefix = f"{metric}@"
        scoped = {k[len(prefix):]: v for k, v in state.metrics.items() if k.startswith(prefix)}
        if scope:
            picked = [v for obj, v in scoped.items() if _scope_matches(obj, scope)]
            if not picked:
                known = ", ".join(sorted(scoped)) or "（该指标不分对象）"
                raise MetricNotFound(f"节点 {node_id} 的指标 {metric} 没有对象 {scope!r}；可用对象：{known}")
        elif metric in state.metrics:
            picked = [state.metrics[metric]]
        elif scoped:
            picked = list(scoped.values())
        else:
            raise MetricNotFound(f"节点 {node_id} 没有指标 {metric}")

        end = self.store.clock()
        start = end - timedelta(minutes=window_minutes)
        points = sample(picked, AGGREGATORS.get(metric), start, end, step_for(window_minutes))
        return MetricResult(unit=METRIC_UNITS.get(metric, ""), points=points)

    # ----- 日志 -----

    def logs(self, node_id: str, keyword: str | None, window_minutes: int, limit: int) -> LogResult:
        """按关键字（不区分大小写、匹配日志正文）与时间窗取日志；超过 limit 时保留最近的 limit 行。"""
        state = self.store.load(node_id)
        end = self.store.clock()
        start_s, end_s = iso(end - timedelta(minutes=window_minutes)), iso(end)
        needle = keyword.strip().casefold() if keyword and keyword.strip() else None
        hits = [
            r for r in state.logs
            if start_s <= r.ts <= end_s and (needle is None or needle in r.message.casefold())
        ]
        truncated = len(hits) > limit
        if truncated:
            hits = hits[-limit:]
        return LogResult([(r.ts, r.level, r.source, r.message) for r in hits], truncated)

    # ----- 配置 -----

    def config_get(self, node_id: str, key: str) -> ConfigResult:
        state = self.store.load(node_id)
        resolved = state.resolve_config_key(key)
        if resolved is None:
            return ConfigResult(None, config_source(key), None)
        return ConfigResult(state.config[resolved], config_source(resolved), resolved)
