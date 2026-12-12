"""Prometheus 指标数据源（二期第 4 单，企业接口 #2）：把 metrics_query 的参数翻成 PromQL，经 Prometheus HTTP API 取数，
返回与本地模式同形的 MetricResult（单位 + [(ISO 时间, 值)]），调用方无感切换。

取数口径（与 NodeSimulator.metric_series 对齐，指标由 opsagent.nodes.exporter 暴露）：
- 序列：opsagent_<指标名>{node="<节点>"[,scope=...]}；时间窗走 /api/v1/query_range，步长同 series.step_for（≤60 分钟 1 分钟一点）。
- scope 为空：优先取节点级序列（无 scope 标签）；没有就把各对象序列按 series.AGGREGATORS 汇总（max/min/sum；
  健康检查码「任一无响应即 0，否则取最大」写成 (min(x)==0) or max(x)）。
- scope 非空：只取匹配对象，匹配规则同本地（完整一致，或日志文件的文件名/不带扩展名的文件名一致），再按同一汇总。
- 没取到点（指标、节点、对象不存在，或暴露器停了超过 Prometheus 的 5 分钟回看窗）：抛 MetricNotFound，
  并用 /api/v1/query 列出该节点该指标现有的对象，写进错误信息。
- Prometheus 不可达、HTTP 错误、返回 status != success、返回体不是预期 JSON：抛 PrometheusError。
  不回退本地、不返回空序列冒充成功。

Prometheus 只保存被抓取之后的数据：切到 Prometheus 后，窗口里早于首次抓取的时段没有点（本地模式的序列是状态文件里的完整历史）。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from opsagent.nodes.exporter import metric_name
from opsagent.nodes.model import iso
from opsagent.nodes.series import AGGREGATORS, METRIC_UNITS, step_for
from opsagent.nodes.simulator import MetricNotFound, MetricResult

_AGG_PROMQL = {min: "min", max: "max", sum: "sum"}


class PrometheusError(RuntimeError):
    """Prometheus 不可达或返回了不可用的响应（不同于「查到了但没有这个指标」）。"""


def _q(value: str) -> str:
    """PromQL 字符串字面量转义。"""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def scope_regex(scope: str) -> str:
    """与 simulator._scope_matches 同口径的对象名正则（Prometheus 正则整体锚定）：
    候选 == scope，或候选的文件名 == scope，或候选的文件名去掉最后一个扩展名 == scope。"""
    return rf"(?:.*/)?{re.escape(scope)}(?:\.[^./]*)?"


def build_promql(metric: str, node_id: str, scope: str | None, node_level: bool) -> str:
    """生成一条查询。node_level=True 取节点级序列（无 scope 标签）；否则按对象（可带 scope 过滤）汇总。"""
    name = metric_name(metric)
    if node_level:
        return f'{name}{{node="{_q(node_id)}",scope=""}}'
    matcher = f',scope=~"{_q(scope_regex(scope))}"' if scope else ',scope!=""'
    sel = f'{name}{{node="{_q(node_id)}"{matcher}}}'
    agg = AGGREGATORS.get(metric)
    if agg is None:
        return f"max({sel})"
    if agg in _AGG_PROMQL:
        return f"{_AGG_PROMQL[agg]}({sel})"
    return f"(min({sel}) == 0) or max({sel})"  # series._worst_http


class PrometheusMetrics:
    def __init__(self, base_url: str, timeout_s: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        # 本机与内网目标不走环境里的代理
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ----- HTTP -----

    def _get(self, path: str, params: dict[str, str]) -> dict:
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        try:
            with self._opener.open(url, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                body = json.loads(exc.read().decode("utf-8", "replace"))
                detail = f"：{body.get('errorType', '')} {body.get('error', '')}".rstrip()
            except Exception:  # noqa: BLE001
                pass
            raise PrometheusError(f"Prometheus {self.base_url} 返回 HTTP {exc.code}{detail}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            raise PrometheusError(f"Prometheus 不可达（{self.base_url}）：{type(reason).__name__}: {reason}") from exc
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise PrometheusError(f"Prometheus {self.base_url} 返回的不是 JSON（{path}）") from exc
        if not isinstance(body, dict) or body.get("status") != "success" or "data" not in body:
            err = body.get("error") if isinstance(body, dict) else None
            raise PrometheusError(f"Prometheus 查询失败（{path}）：{err or '返回体不含 status=success'}")
        return body["data"]

    def query_range(self, promql: str, start: datetime, end: datetime, step_s: int) -> list[list]:
        data = self._get("/api/v1/query_range", {"query": promql, "start": f"{start.timestamp():.3f}",
                                                 "end": f"{end.timestamp():.3f}", "step": str(step_s)})
        if data.get("resultType") != "matrix" or not isinstance(data.get("result"), list):
            raise PrometheusError("query_range 返回的不是 matrix")
        return data["result"]

    def query(self, promql: str) -> list[dict]:
        data = self._get("/api/v1/query", {"query": promql})
        if data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
            raise PrometheusError("query 返回的不是 vector")
        return data["result"]

    # ----- 与 NodeSimulator.metric_series 同签名的取数 -----

    def metric_series(self, node_id: str, metric: str, window_minutes: int, scope: str | None = None,
                      now: datetime | None = None) -> MetricResult:
        end = now or datetime.now(timezone.utc)
        start = end - timedelta(minutes=window_minutes)
        step_s = int(step_for(window_minutes).total_seconds())
        queries = [build_promql(metric, node_id, scope, True)] if not scope else []
        queries.append(build_promql(metric, node_id, scope, False))
        for promql in queries:
            result = self.query_range(promql, start, end, step_s)
            values = next((s.get("values") for s in result if s.get("values")), None)
            pts = _points(values) if values else []
            if pts:  # 全为 NaN/Inf 的序列等同没取到点
                return MetricResult(unit=METRIC_UNITS.get(metric, ""), points=pts)
        raise MetricNotFound(self._not_found(node_id, metric, scope))

    def _not_found(self, node_id: str, metric: str, scope: str | None) -> str:
        probe = f'count by (scope) ({metric_name(metric)}{{node="{_q(node_id)}"}})'
        existing = self.query(probe)
        if not existing:
            return (f"Prometheus 里没有节点 {node_id} 的指标 {metric}（节点或指标不存在，或暴露器 /metrics 未被抓取、"
                    "已停止超过 5 分钟）")
        objs = sorted(s.get("metric", {}).get("scope", "") for s in existing)
        if scope:
            return (f"Prometheus 里节点 {node_id} 的指标 {metric} 没有对象 {scope!r}；"
                    f"可用对象：{', '.join(o for o in objs if o) or '（该指标不分对象）'}")
        return f"Prometheus 里节点 {node_id} 的指标 {metric} 在 {len(objs)} 个对象上都没有窗口内的点（抓取可能中断）"


def _points(values: list[list]) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for ts, raw in values:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value != value or value in (float("inf"), float("-inf")):  # NaN / Inf 不是有效读数
            continue
        out.append((iso(datetime.fromtimestamp(float(ts), tz=timezone.utc)), value))
    return out
