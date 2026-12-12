"""故障注入器与一键复位（本地脚本，不进 MCP 工具清单）。

    uv run python scripts/inject_fault.py --scenario S01     # 标准演示准备：先复位 4 台节点，再注入 S01
    uv run python scripts/inject_fault.py --inject S01       # 只注入（节点已有未复位的故障则报错）
    uv run python scripts/inject_fault.py --reset            # 4 台节点恢复健康基线，清注入记录，探针必须全绿
    uv run python scripts/inject_fault.py --status           # 4 台节点当前探针结论 + 未复位的注入记录
    uv run python scripts/inject_fault.py --list             # 12 个场景一览
    uv run python scripts/inject_fault.py --check-all        # 临时目录里把 12 个场景逐个实测一遍（不动 var/）

可加 --data-dir <目录> 指向别的数据目录（默认读 OPSAGENT_DATA_DIR，缺省为仓库下 var/）。

重复注入：明确报错（退出码 3），不做幂等覆盖；同一节点同时只允许一个场景的故障。
退出码：0 成功；1 结果与预期不符（注入后探针结论/规则不对、复位后没全绿）；2 参数或场景问题；3 重复注入。
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from opsagent.config import Settings, load_settings
from opsagent.nodes.injector import EXPECTED, AlreadyInjected, InjectionResult, Injector, InjectorError
from opsagent.nodes.probe import HealthReport
from opsagent.nodes.store import NodeStateError, UnknownNodeError

DISCLAIMER = "数据均为虚构，仅做演示用途。"


def _settings(data_dir: str | None) -> Settings:
    settings = load_settings()
    if data_dir:
        path = Path(data_dir).resolve()
        settings = replace(settings, data_dir=path, db_path=path / "ops-agent.db")
    return settings


def _print_report(rep: HealthReport) -> None:
    print(f"  {rep.node_id}: {rep.status}")
    for r in rep.reasons:
        print(f"    [{r.severity:8}] {r.code:22} {r.subject}: {r.detail}")


def _print_injection(res: InjectionResult) -> list[str]:
    sc = res.scenario
    print(f"[{sc.scenario_id}] {sc.title} → {sc.target_node}（{'可自动修' if sc.auto_fixable else '不可修，转人工'}，注入于 {res.injected_at}）")
    print("注入后探针：")
    _print_report(res.report)
    exp = EXPECTED[sc.scenario_id]
    print(f"预期：{exp.status}，规则 {sorted(exp.rules)}")
    bad = res.mismatches()
    print("与预期一致 ✓" if not bad else "与预期不一致 ✗：" + "；".join(bad))
    print("其余节点：" + "，".join(f"{n} {r.status}" for n, r in res.others.items()))
    return bad


def _do_reset(inj: Injector) -> bool:
    reports = inj.reset()
    bad = [n for n, r in reports.items() if not r.healthy]
    print("复位：" + "，".join(f"{n} {r.status}" for n, r in reports.items()) + ("  全绿 ✓" if not bad else "  未全绿 ✗"))
    for n in bad:
        _print_report(reports[n])
    return not bad


def _check_all(settings: Settings) -> int:
    """临时目录里的全量实测：每个场景 复位 → 注入 → 核对 → 复位 → 核对全绿。"""
    with tempfile.TemporaryDirectory(prefix="opsagent-inject-") as tmp:
        inj = Injector.from_settings(replace(settings, data_dir=Path(tmp), db_path=Path(tmp) / "ops-agent.db"))
        scenarios = inj.scenarios()
        rows, failures = [], 0
        for sid, sc in scenarios.items():
            if not _do_reset(inj):
                return 1
            res = inj.inject(sid)
            bad = res.mismatches()
            again = None
            try:
                inj.inject(sid)
            except AlreadyInjected:
                again = "拒绝重复"
            after = inj.reset()
            green = all(r.healthy for r in after.values())
            ok = not bad and green and again == "拒绝重复"
            failures += not ok
            rows.append((sid, sc.target_node, "可修" if sc.auto_fixable else "不可修", res.report.status,
                         ",".join(sorted({r.code for r in res.report.blocking()})), again or "未拒绝", "是" if green else "否",
                         "通过" if ok else "失败：" + "；".join(bad)))
        print("| 场景 | 节点 | 类型 | 注入后结论 | 点亮规则 | 重复注入 | 复位后全绿 | 判定 |")
        print("|---|---|---|---|---|---|---|---|")
        for row in rows:
            print("| " + " | ".join(row) + " |")
        print(f"\n{len(rows) - failures}/{len(rows)} 通过。")
        return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="故障注入器与一键复位", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--scenario", metavar="Sxx", help="先复位再注入（演示前的标准准备动作）")
    group.add_argument("--inject", metavar="Sxx", help="只注入，不复位")
    group.add_argument("--reset", action="store_true", help="4 台节点恢复健康基线并清注入记录")
    group.add_argument("--status", action="store_true", help="当前探针结论与未复位的注入")
    group.add_argument("--list", action="store_true", help="列出 12 个场景")
    group.add_argument("--check-all", action="store_true", help="临时目录里全量实测 12 个场景")
    ap.add_argument("--data-dir", help="数据目录，默认 OPSAGENT_DATA_DIR / 仓库 var/")
    args = ap.parse_args(argv)

    try:
        settings = _settings(args.data_dir)
        if args.check_all:
            return _check_all(settings)
        inj = Injector.from_settings(settings)
        if args.list:
            for sid, sc in inj.scenarios().items():
                print(f"{sid}  {sc.target_node:12} {'可修' if sc.auto_fixable else '不可修'}  {sc.action:22} {sc.title}")
            return 0
        if args.status:
            inj.store.ensure_initialized()
            for rep in inj.probe_all().values():
                _print_report(rep)
            active = inj.active()
            print("未复位的注入：" + ("；".join(f"{k}@{v['node_id']}（{v['injected_at']}）" for k, v in active.items()) or "无"))
            return 0
        if args.reset:
            return 0 if _do_reset(inj) else 1
        sid = args.scenario or args.inject
        if args.scenario and not _do_reset(inj):
            return 1
        inj.store.ensure_initialized()
        res = inj.inject(sid)
        bad = _print_injection(res)
        print(DISCLAIMER)
        return 1 if bad else 0
    except AlreadyInjected as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 3
    except (InjectorError, UnknownNodeError, NodeStateError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
