"""故障注入器与复位自检：全部在临时目录里跑，不碰仓库 var/，可重复执行。

    uv run python scripts/inject_selfcheck.py

检查项：
1. 12 个场景逐个：复位 → 注入 → 探针结论与点亮规则同 EXPECTED 一致、其余 3 台仍全绿 → 日志里能查到该场景的症状关键词。
2. 状态自洽：注入后换新进程重读状态，探针结论不变；指标当前值与服务状态相符；
   故障服务/日志源在故障起点之后没有「GET /health 200」之类的健康日志。
3. 重复注入明确报错（同场景、同节点另一场景）；复位后注入记录清空。
4. 复位彻底：固定时钟下，复位后每台节点的 state.json 与全新基线逐字相同（注入痕迹不残留），探针全绿。
5. 命令行：--scenario（先复位再注入）、--inject 重复、--reset、未知场景的退出码。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.config import load_settings  # noqa: E402
from opsagent.nodes.baseline import NODE_IDS, build_baseline  # noqa: E402
from opsagent.nodes.injector import EXPECTED, AlreadyInjected, Injector  # noqa: E402
from opsagent.nodes.model import iso  # noqa: E402
from opsagent.nodes.probe import evaluate  # noqa: E402
from opsagent.nodes.simulator import NodeSimulator  # noqa: E402
from opsagent.nodes.store import NodeStore, render  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


# 场景 → (在哪台节点的日志里)必须查到的症状关键词
SYMPTOMS: dict[str, list[str]] = {
    "S01": ["No space left"],
    "S02": ["terminated by signal SIGTERM"],
    "S03": ["allocation failed", "memory usage high"],
    "S04": ["worker blocked"],
    "S05": ["invalid timeout_ms=0"],
    "S06": ["Address already in use", "config set service.oa-web.port"],
    "S07": ["certificate has expired"],
    "S08": ["permission denied"],
    "S09": ["Reallocated_Sector_Ct", "FAILING"],
    "S10": ["backup failed", "unreachable"],
    "S11": ["checksum mismatch"],
    "S12": ["certificate has expired", "worker blocked"],
}


def make_injector(tmp: Path, clock=None) -> Injector:
    settings = replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db")
    inj = Injector.from_settings(settings)
    if clock:
        inj.store.clock = clock
    return inj


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="opsagent-injcheck-") as t:
        tmp = Path(t)
        inj = make_injector(tmp)
        scenarios = inj.scenarios()
        check("场景数量", len(scenarios) == 12 and set(scenarios) == set(EXPECTED), f"{len(scenarios)} 个")

        for sid, sc in scenarios.items():
            reports = inj.reset()
            check(f"{sid} 复位后全绿", all(r.healthy for r in reports.values()))
            res = inj.inject(sid)
            bad = res.mismatches()
            check(f"{sid} 注入后探针与预期一致", not bad,
                  f"{res.report.status} {sorted({r.code for r in res.report.blocking()})}" + (f" 问题：{bad}" if bad else ""))

            # 换新进程重读
            code = ("from pathlib import Path; import sys; from opsagent.nodes.store import NodeStore; "
                    "from opsagent.nodes.probe import evaluate; s = NodeStore(Path(sys.argv[1]) / 'nodes'); "
                    "print(evaluate(s.load(sys.argv[2]), s.clock()).status)")
            out = subprocess.run([sys.executable, "-c", code, str(tmp), sc.target_node], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=ROOT)
            check(f"{sid} 新进程重读结论一致", out.stdout.strip() == res.report.status, out.stdout.strip() or out.stderr[-200:])

            # 症状日志
            sim = NodeSimulator(inj.store)
            found = {k: bool(sim.logs(sc.target_node, k, 2 * 24 * 60, 50).lines) for k in SYMPTOMS[sid]}
            check(f"{sid} 症状日志可查", all(found.values()), str(found))

            # 状态自洽
            state = inj.store.load(sc.target_node)
            problems = []
            for svc in state.services.values():
                alive = state.current(f"process_alive@{svc.name}")
                if (svc.state == "running") != (alive == 1):
                    problems.append(f"{svc.name} state={svc.state} alive={alive}")
                if svc.state != "running":
                    cut = svc.last_exit.at if svc.last_exit else ""
                    stray = [r for r in state.logs if r.source == svc.log_file and r.ts > cut and r.message.startswith("GET /health 200")]
                    if stray:
                        problems.append(f"{svc.name} 宕机后仍有健康 200 日志")
            for vol in state.volumes.values():
                cur = state.current(f"disk_used_pct@{vol.name}")
                if cur is not None and abs(cur - vol.used_pct) > 1e-9:
                    problems.append(f"卷 {vol.name} used_pct={vol.used_pct} 指标={cur}")
            check(f"{sid} 状态自洽", not problems, "；".join(problems))

            # 重复注入
            try:
                inj.inject(sid)
                check(f"{sid} 重复注入报错", False, "没有报错")
            except AlreadyInjected:
                check(f"{sid} 重复注入报错", True)
            other = next(k for k, v in scenarios.items() if v.target_node == sc.target_node and k != sid) if any(
                v.target_node == sc.target_node and k != sid for k, v in scenarios.items()) else None
            if other:
                try:
                    inj.inject(other)
                    check(f"{sid} 同节点再注入 {other} 报错", False, "没有报错")
                except AlreadyInjected:
                    check(f"{sid} 同节点再注入 {other} 报错", True)

        # 复位彻底：固定时钟，逐字对比基线
        fixed = datetime(2026, 12, 20, 9, 30, 0, tzinfo=timezone.utc)
        inj2 = make_injector(tmp / "fixed", clock=lambda: fixed)
        inj2.reset()
        for sid in ("S01", "S09", "S11", "S12"):  # 四台节点各带一个故障
            inj2.inject(sid)
        check("复位前 4 台节点都带故障", all(not r.healthy for r in inj2.probe_all().values()))
        reports = inj2.reset()
        same = all(inj2.store.path(n).read_text(encoding="utf-8") == render(build_baseline(n, fixed)) for n in NODE_IDS)
        check("复位后 4 台节点与全新基线逐字相同", same)
        check("复位后探针全绿", all(r.healthy for r in reports.values()))
        check("复位后注入记录清空", inj2.active() == {})

        # 命令行
        cli = tmp / "cli"

        def run(*args: str) -> int:
            return subprocess.run([sys.executable, str(ROOT / "scripts" / "inject_fault.py"), "--data-dir", str(cli), *args],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=ROOT).returncode

        check("CLI --scenario S01 退出码 0", run("--scenario", "S01") == 0)
        check("CLI 重复 --inject S01 退出码 3", run("--inject", "S01") == 3)
        check("CLI --scenario S01 再来一次（先复位）退出码 0", run("--scenario", "S01") == 0)
        check("CLI --status 退出码 0", run("--status") == 0)
        check("CLI --reset 退出码 0", run("--reset") == 0)
        check("CLI 未知场景 退出码 2", run("--inject", "S99") == 2)

    print("\n全部通过" if not _failures else f"\n失败 {len(_failures)} 项：{_failures}")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
