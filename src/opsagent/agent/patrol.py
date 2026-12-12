"""巡检器（二期第 1 单）：按间隔对全部模拟节点跑一遍既有探针，出健康结论，探针点亮的异常生成告警并落库。

职责边界：
- 只读节点：只调用 NodeStore.load 与 probe.evaluate，不调用任何写状态的方法（自检里对比巡检前后的状态文件字节）。
- 不调用 LLM，不诊断，不处置。告警去重与落库见 opsagent.store.incidents；告警规则与证据见 opsagent.agent.alerts。
- 单个节点读不出（状态文件缺失/损坏）只记在该节点的 error 里，不影响其余节点；CLI 以退出码 1 提示。

命令行（单次模式跑一遍就退出，演示与自测用；--loop 为循环模式）：
    uv run python -m opsagent.agent.patrol                     # 单次
    uv run python -m opsagent.agent.patrol --loop              # 循环，间隔取 OPSAGENT_PATROL_INTERVAL_S（默认 60 秒）
    uv run python -m opsagent.agent.patrol --loop --interval 30 --max-runs 5
    uv run python -m opsagent.agent.patrol --json              # 机器可读输出
可加 --data-dir <目录>（默认 OPSAGENT_DATA_DIR）、--window <秒>（去重时间窗，默认 OPSAGENT_ALERT_DEDUP_WINDOW_S）。
退出码：0 巡检完成（有告警也是 0）；1 有节点读取失败；2 参数或环境问题（如节点状态未初始化）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from opsagent.agent.alerts import alerts_from_report
from opsagent.config import ConfigError, Settings, load_settings
from opsagent.nodes.model import iso
from opsagent.nodes.probe import HealthReport, evaluate
from opsagent.nodes.store import NodeStateError, NodeStore
from opsagent.store.incidents import IncidentStore, RaiseResult


@dataclass(frozen=True)
class RaisedAlert:
    rule: str
    level: str
    result: RaiseResult


@dataclass(frozen=True)
class NodeResult:
    node_id: str
    report: HealthReport | None  # 读取失败时为 None
    alerts: tuple[RaisedAlert, ...] = ()
    error: str | None = None

    @property
    def status(self) -> str:
        return self.report.status if self.report else "unknown"


@dataclass(frozen=True)
class PatrolRun:
    run_id: str
    started_at: str
    nodes: tuple[NodeResult, ...]

    @property
    def all_green(self) -> bool:
        return all(n.report is not None and n.report.healthy for n in self.nodes)

    @property
    def errors(self) -> list[NodeResult]:
        return [n for n in self.nodes if n.error]

    @property
    def created(self) -> list[tuple[str, RaisedAlert]]:
        return [(n.node_id, a) for n in self.nodes for a in n.alerts if a.result.created]

    @property
    def merged(self) -> list[tuple[str, RaisedAlert]]:
        return [(n.node_id, a) for n in self.nodes for a in n.alerts if not a.result.created]

    def to_json(self) -> dict:
        return {
            "run_id": self.run_id, "started_at": self.started_at, "all_green": self.all_green,
            "new_incidents": len(self.created), "merged_alerts": len(self.merged),
            "nodes": [{
                "node_id": n.node_id, "status": n.status, "error": n.error,
                "summary": n.report.summary() if n.report else None,
                "alerts": [{"rule": a.rule, "level": a.level, "incident_id": a.result.incident_id,
                            "created": a.result.created, "alert_count": a.result.alert_count} for a in n.alerts],
            } for n in self.nodes],
        }


class Patrol:
    def __init__(self, nodes: NodeStore, incidents: IncidentStore, clock: Callable[[], datetime] | None = None) -> None:
        self.nodes = nodes
        self.incidents = incidents
        self.clock = clock or nodes.clock

    @classmethod
    def from_settings(cls, settings: Settings) -> Patrol:
        return cls(NodeStore.from_settings(settings), IncidentStore.from_settings(settings))

    def run_once(self) -> PatrolRun:
        """巡检一遍：每台节点读状态 → 探针 → 按规则生成告警 → 去重落库。一次巡检里同一（节点, 规则）只计一次。"""
        run_id = "PATROL-" + uuid.uuid4().hex[:8]
        started = self.clock()
        results: list[NodeResult] = []
        for node_id in self.nodes.node_ids:
            try:
                state = self.nodes.load(node_id)
            except NodeStateError as exc:
                results.append(NodeResult(node_id, None, error=str(exc).splitlines()[0]))
                continue
            report = evaluate(state, started)
            raised = tuple(
                RaisedAlert(a.rule, a.level, self.incidents.raise_alert(a))
                for a in alerts_from_report(report, seen_at=started, trace_id=run_id)
            )
            results.append(NodeResult(node_id, report, raised))
        return PatrolRun(run_id, iso(started), tuple(results))

    def run_loop(self, interval_s: float, stop: threading.Event | None = None, max_runs: int | None = None,
                 on_run: Callable[[PatrolRun], None] | None = None) -> int:
        """循环巡检，直到 stop 被置位或跑满 max_runs 次；返回已跑次数。一次巡检出错不终止循环。"""
        stop = stop or threading.Event()
        runs = 0
        while not stop.is_set():
            try:
                run = self.run_once()
                if on_run:
                    on_run(run)
            except Exception as exc:  # noqa: BLE001  循环模式不因一轮失败退出，错误打到 stderr
                print(f"[patrol] 本轮巡检失败：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            runs += 1
            if max_runs is not None and runs >= max_runs:
                break
            stop.wait(interval_s)
        return runs


# ---------- 命令行 ----------

_LEVEL_CN = {"critical": "严重", "warning": "告警"}


def _print_run(run: PatrolRun) -> None:
    print(f"巡检 {run.run_id}（{run.started_at}）")
    for n in run.nodes:
        if n.error:
            print(f"  {n.node_id}: 读取失败 — {n.error}")
        else:
            print(f"  {n.report.summary()}")  # type: ignore[union-attr]
        for a in n.alerts:
            r = a.result
            tag = "新建" if r.created else f"合并 ×{r.alert_count}"
            print(f"      告警 [{_LEVEL_CN[a.level]}] {a.rule} → {r.incident_id}（{tag}）")
    print(f"结果：新建事故 {len(run.created)}，并入已有 {len(run.merged)}，" + ("全部健康" if run.all_green else "有节点不健康"), flush=True)


def _settings(data_dir: str | None, window: int | None) -> Settings:
    settings = load_settings()
    if data_dir:
        path = Path(data_dir).resolve()
        settings = replace(settings, data_dir=path, db_path=path / "ops-agent.db")
    if window is not None:
        if window < 1:
            raise ConfigError("--window 必须 ≥ 1 秒")
        settings = replace(settings, alert_dedup_window_s=window)
    return settings


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="巡检器：对模拟节点跑探针，生成并去重告警", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", action="store_true", help="循环模式（默认单次，跑一遍就退出）")
    ap.add_argument("--interval", type=float, help="循环间隔秒数，默认 OPSAGENT_PATROL_INTERVAL_S")
    ap.add_argument("--max-runs", type=int, help="循环模式最多跑几次（默认一直跑，Ctrl+C 退出）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（循环模式每轮一行）")
    ap.add_argument("--data-dir", help="数据目录，默认 OPSAGENT_DATA_DIR / 仓库 var/")
    ap.add_argument("--window", type=int, help="去重时间窗（秒），默认 OPSAGENT_ALERT_DEDUP_WINDOW_S")
    args = ap.parse_args(argv)
    try:
        settings = _settings(args.data_dir, args.window)
        interval = args.interval if args.interval is not None else settings.patrol_interval_s
        if interval <= 0:
            raise ConfigError("--interval 必须 > 0")
    except ConfigError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    patrol = Patrol.from_settings(settings)
    if not patrol.nodes.is_initialized():  # 巡检只读：不替节点建状态
        print("错误：节点状态尚未初始化，先运行 uv run python scripts/inject_fault.py --reset", file=sys.stderr)
        return 2

    def show(run: PatrolRun) -> None:
        print(json.dumps(run.to_json(), ensure_ascii=False), flush=True) if args.json else _print_run(run)

    if not args.loop:
        run = patrol.run_once()
        show(run)
        return 1 if run.errors else 0
    try:
        patrol.run_loop(interval, max_runs=args.max_runs, on_run=show)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
