"""事故生命周期命令行（演示台事故页只读，状态流转走这里）。

    uv run python -m opsagent.agent.incident_cli list                       # 事故列表（含告警计数）
    uv run python -m opsagent.agent.incident_cli ack INC-20261211-0001      # 新建 → 已确认
    uv run python -m opsagent.agent.incident_cli close INC-20261211-0001 --reason "磁盘已人工清理"   # → 已关闭
可加 --data-dir <目录>。退出码：0 成功；2 参数或状态不允许。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from opsagent.config import load_settings
from opsagent.store.incidents import IncidentError, IncidentStore, list_incidents


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="事故生命周期：列表 / 确认 / 关闭", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", help="数据目录，默认 OPSAGENT_DATA_DIR / 仓库 var/")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="事故列表")
    p_ack = sub.add_parser("ack", help="确认事故（新建 → 已确认）")
    p_ack.add_argument("incident_id")
    p_close = sub.add_parser("close", help="关闭事故（必须写理由）")
    p_close.add_argument("incident_id")
    p_close.add_argument("--reason", required=True)
    args = ap.parse_args(argv)

    settings = load_settings()
    if args.data_dir:
        path = Path(args.data_dir).resolve()
        settings = replace(settings, data_dir=path, db_path=path / "ops-agent.db")
    store = IncidentStore.from_settings(settings)
    try:
        if args.cmd == "list":
            rows = list_incidents(settings.db_path)
            for r in rows:
                print(f"{r['incident_id']}  {r['node_id']:12} {r['level']:8} {r['lifecycle_cn']:4} ×{r['alert_count']:<3} "
                      f"{r['rule'] or '-':22} 首次 {r['first_seen']}  最近 {r['last_seen']}")
            print(f"共 {len(rows)} 条")
        elif args.cmd == "ack":
            print(f"{args.incident_id} → {store.acknowledge(args.incident_id)}")
        else:
            print(f"{args.incident_id} → {store.close(args.incident_id, args.reason)}")
    except IncidentError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
