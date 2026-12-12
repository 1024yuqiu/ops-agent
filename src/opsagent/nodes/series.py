"""指标序列的采样与汇总。

序列按「变化事件」存（见 model.py）。查询时：
- 在时间窗内按固定步长取样（窗口 ≤ 60 分钟每分钟一点，更长的窗口取约 60 点），
- 再并入窗口内的每个原始事件时刻，这样短促的尖峰不会被步长漏掉；
- 窗口起点早于序列第一个事件时，取第一个事件的值（节点一直在稳态运行）。
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from opsagent.nodes.model import iso

Events = Sequence[tuple[str, float]]

# 指标单位。键为指标名（不含 @对象）。
METRIC_UNITS: dict[str, str] = {
    "disk_used_pct": "%",
    "cpu_pct": "%",
    "mem_used_pct": "%",
    "process_alive": "flag",
    "port_open": "flag",
    "http_status": "code",
    "response_ms": "ms",
    "conn_count": "count",
    "worker_busy": "count",
    "mem_rss_mb": "MB",
    "log_bytes": "bytes",
    "log_rate_mb_per_min": "MB/min",
}


def _worst_http(values: list[float]) -> float:
    """多个服务的健康检查码汇总：任何一个无响应（0）算 0，否则取最大码（5xx 比 200 更坏）。"""
    return 0.0 if 0 in values else max(values)


# 不带对象查询、且没有节点级序列时，对各对象的值怎么汇总。
AGGREGATORS: dict[str, Callable[[list[float]], float]] = {
    "process_alive": min,
    "port_open": min,
    "http_status": _worst_http,
    "response_ms": max,
    "worker_busy": max,
    "disk_used_pct": max,
    "cpu_pct": max,
    "conn_count": max,
    "mem_rss_mb": sum,
    "log_bytes": sum,
    "log_rate_mb_per_min": sum,
}


def value_at(events: Events, stamp: str) -> float:
    """stamp 时刻的值：不晚于它的最后一个事件；早于所有事件时取第一个事件。"""
    stamps = [e[0] for e in events]
    idx = bisect.bisect_right(stamps, stamp) - 1
    return events[max(idx, 0)][1]


def step_for(window_minutes: int) -> timedelta:
    return timedelta(minutes=1 if window_minutes <= 60 else math.ceil(window_minutes / 60))


def sample(
    series: Sequence[Events],
    agg: Callable[[list[float]], float] | None,
    start: datetime,
    end: datetime,
    step: timedelta,
) -> list[tuple[str, float]]:
    """对一组序列取样并汇总（只有一条序列时不汇总）。返回按时间升序的 (ts, value)。"""
    start_s, end_s = iso(start), iso(end)
    stamps: set[str] = set()
    t = start
    while t <= end:
        stamps.add(iso(t))
        t += step
    stamps.add(end_s)
    for events in series:
        stamps.update(e[0] for e in events if start_s <= e[0] <= end_s)

    points: list[tuple[str, float]] = []
    for stamp in sorted(stamps):
        values = [value_at(events, stamp) for events in series]
        points.append((stamp, values[0] if len(values) == 1 or agg is None else agg(values)))
    return points
