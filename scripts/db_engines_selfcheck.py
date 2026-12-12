"""事故/审计库三引擎自检（三期，企业接口 #1 真实现）：SQLite / MySQL / PostgreSQL 各跑一遍同一套用例。

    $env:OPSAGENT_SELFCHECK_MYSQL = "127.0.0.1:34406:opsagent"      # 主机:端口:用户（密码走 OPSAGENT_SELFCHECK_MYSQL_PASSWORD）
    $env:OPSAGENT_SELFCHECK_PG    = "127.0.0.1:56432:opsagent"      # 主机:端口:用户（密码走 OPSAGENT_SELFCHECK_PG_PASSWORD）
    uv run python scripts/db_engines_selfcheck.py

每个引擎：在专用库 opsagent_selfcheck 里（每次重建，不碰演示库 opsagent）——
1. 迁移：按该引擎的 DDL 建表，二次执行幂等；表、视图齐全，两张表的列与 SQLite 正本一致（MySQL 的去重辅助生成列 ux_* 除外）。
2. 核心读写（走与业务同一套代码：IncidentStore / RemediationStore / list_incidents）：告警开事故、同源去重合并、
   方案提交 → 审批 → 执行记录 → 验收关闭；读回事故列表、方案、审计事件；对账视图的执行步数与全程耗时。
3. 约束：审计禁止 UPDATE / DELETE / 覆盖已有行（MySQL 另测 REPLACE）；同一方案同一步只许一条执行记录；
   同源未闭环事故不许重复开单、闭环后可重开；驳回必须带理由；转人工必须带证据包；关闭时间不早于发现时间。
4. 端到端：OPSAGENT_DB_ENGINE 切到该引擎，跑一次 S02 处置闭环（巡检 → 诊断 → 方案 → 审批 → MCP 执行 → 验收），
   MCP 服务子进程同样落到该引擎。
任一引擎连不上或缺配置都算失败，不跳过。全部通过退出码 0。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.diagnosis import DiagnosisService  # noqa: E402
from opsagent.agent.patrol import Patrol  # noqa: E402
from opsagent.agent.remediation import RemediationService  # noqa: E402
from opsagent.config import load_settings  # noqa: E402
from opsagent.nodes.injector import Injector  # noqa: E402
from opsagent.store.incidents import AlertInput, IncidentStore, list_incidents  # noqa: E402
from opsagent.store.remediation import RemediationError, RemediationStore  # noqa: E402
from opsagent.store.sql import Database  # noqa: E402

DB_NAME = "opsagent_selfcheck"
_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    if not ok:
        _failures.append(name)
    return ok


def target(engine: str) -> tuple[str, int, str, str] | None:
    key = {"mysql": "OPSAGENT_SELFCHECK_MYSQL", "postgresql": "OPSAGENT_SELFCHECK_PG"}[engine]
    raw = os.environ.get(key, "").strip()
    if not raw:
        return None
    host, port, user = raw.split(":")
    return host, int(port), user, os.environ.get(key + "_PASSWORD", "")


def recreate(engine: str, host: str, port: int, user: str, pw: str) -> None:
    if engine == "mysql":
        import pymysql

        c = pymysql.connect(host=host, port=port, user=user, password=pw, autocommit=True)
        with c.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {DB_NAME}")
            cur.execute(f"CREATE DATABASE {DB_NAME} CHARACTER SET utf8mb4")
        c.close()
    else:
        import psycopg

        with psycopg.connect(host=host, port=port, user=user, password=pw, dbname="postgres", autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {DB_NAME}")
            c.execute(f"CREATE DATABASE {DB_NAME} ENCODING 'UTF8'")


def columns(db: Database, conn, table: str) -> list[str]:
    if db.engine == "sqlite":
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    schema = "DATABASE()" if db.engine == "mysql" else "current_schema()"
    rows = conn.execute(f"SELECT column_name FROM information_schema.columns WHERE table_schema = {schema} AND table_name = ? "
                        "ORDER BY ordinal_position", (table,)).fetchall()
    return [str(r[0]) for r in rows if not str(r[0]).startswith("ux_")]


def fails(db: Database, conn, sql: str, params=(), fragment: str | None = None) -> tuple[bool, str]:
    try:
        conn.execute(sql, params)
    except db.errors as exc:
        return (fragment is None or fragment in str(exc)), str(exc).splitlines()[0][:120]
    return False, "语句居然成功了"


def run_engine(engine: str, base: Path, sqlite_cols: dict[str, list[str]]) -> None:
    print(f"\n== {engine} ==")
    tmp = base / engine
    tmp.mkdir()
    s = replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db")
    if engine != "sqlite":
        t = target(engine)
        if not check(f"{engine} 连接配置已给出", t is not None, "设 OPSAGENT_SELFCHECK_MYSQL / OPSAGENT_SELFCHECK_PG"):
            return
        host, port, user, pw = t
        try:
            recreate(engine, host, port, user, pw)
        except Exception as exc:  # noqa: BLE001
            check(f"{engine} 本地实例可连并重建自检库", False, f"{type(exc).__name__}: {exc}")
            return
        s = replace(s, db_engine=engine, db_host=host, db_port=port, db_user=user, db_password=pw, db_name=DB_NAME)
    db = Database(s)
    conn = db.connect()
    try:
        ver = conn.execute("SELECT sqlite_version()" if engine == "sqlite" else "SELECT VERSION()").fetchone()[0]
        check(f"{engine} 连通", True, f"{db.label} 版本 {str(ver)[:60]}")
        first = db.migrate(conn)
        again = db.migrate(conn)
        tables = db.tables(conn)
        check(f"{engine} 迁移建表（2 表 + 对账视图），二次执行幂等", {"incidents", "audit_log", "v_incident_ledger"} <= tables and first
              and (again is False or engine == "sqlite"), f"首次执行 DDL={first}，二次执行 DDL={again}")
        for tb in ("incidents", "audit_log"):
            cols = columns(db, conn, tb)
            if engine == "sqlite":
                sqlite_cols[tb] = cols
            check(f"{engine} {tb} 列与 SQLite 正本一致（{len(cols)} 列）", cols == sqlite_cols[tb],
                  "" if cols == sqlite_cols[tb] else f"差异 {sorted(set(cols) ^ set(sqlite_cols[tb]))}")
    finally:
        conn.close()

    # ---- 核心读写：业务代码同一条路径 ----
    istore = IncidentStore.from_settings(s)
    a = AlertInput("hq-app-01", "disk_high", "critical", "卷 data 使用率 98%", ({"kind": "metric", "ref": "x", "summary": "98%"},))
    r1, r2 = istore.raise_alert(a), istore.raise_alert(a)
    check(f"{engine} 告警开事故 + 同源去重合并", r1.created and not r2.created and r2.alert_count == 2 and r1.incident_id == r2.incident_id,
          f"{r1.incident_id} alert_count={r2.alert_count}")
    rows = list_incidents(db)
    check(f"{engine} 读事故列表（含 JSON 证据解析）", len(rows) == 1 and rows[0]["rule"] == "disk_high" and rows[0]["alert_count"] == 2)
    conn = db.connect()
    conn.execute("UPDATE incidents SET status = 'diagnosing', auto_fixable = 1, fault_type = 'disk_full', root_cause = ? WHERE incident_id = ?",
                 ("三引擎自检样例", r1.incident_id))
    conn.close()
    rs = RemediationStore(s, db)
    plan = {"steps": [{"step_no": 1, "command": "nodectl --node hq-app-01 config set log.rotate.enabled true", "expected_effect": "x",
                       "rollback_command": "nodectl --node hq-app-01 config set log.rotate.enabled false", "snapshot_keys": ["log.rotate.enabled"]}],
            "verify_probes": [{"probe_id": "p", "type": "config_equals", "target": "log.rotate.enabled", "expect": True}]}
    pid = rs.submit(r1.incident_id, plan)
    try:
        rs.decide(pid, "rejected", "陈默", "   ")
        bad_reject = False
    except RemediationError:
        bad_reject = True
    v = rs.decide(pid, "approved", "陈默", None)
    check(f"{engine} 方案提交 → 审批（空理由驳回被拒）", v.approval_state == "approved" and bad_reject and v.plan["steps"][0]["step_no"] == 1, pid)
    rs.save_snapshot(v, {"snapshot_id": "SNAP-SELFCHECK-1", "config": {"log.rotate.enabled": False}, "fingerprint": {}})
    v = rs.plan(pid)
    rs.record_step(v, 1, plan["steps"][0]["command"], 0, "ok", "", 12, "sim")
    try:
        rs.record_step(v, 1, plan["steps"][0]["command"], 0, "ok", "", 12, "sim")
        dup = False
    except db.integrity_errors:
        dup = True
    check(f"{engine} 同一方案同一步只许一条执行记录（唯一索引）", dup)
    rs.record_verify(rs.plan(pid), {"all_passed": True, "results": [{"probe_id": "p", "type": "config_equals", "target": "x", "passed": True}]})
    v = rs.plan(pid)
    ev = [e["event_type"] for e in rs.events(pid)]
    check(f"{engine} 验收通过 → 事故 resolved，审计事件齐", v.incident_status == "resolved" and v.verify_passed == 1
          and ev[:1] == ["plan_submitted"] and {"approval_decided", "snapshot_saved", "exec_step", "verify", "incident_closed"} <= set(ev),
          "、".join(ev))
    conn = db.connect()
    try:
        led = conn.execute("SELECT exec_steps, filter_blocks, llm_calls, total_seconds, approval_wait_seconds FROM v_incident_ledger "
                           "WHERE incident_id = ?", (r1.incident_id,)).fetchone()
        check(f"{engine} 对账视图：执行步数、全程耗时、审批等待", led is not None and int(led[0]) == 1 and int(led[2]) == 0
              and led[3] is not None and float(led[3]) >= 0 and led[4] is not None, str(dict(led) if led else None))

        # ---- 约束 ----
        ok, msg = fails(db, conn, "UPDATE audit_log SET reason = 'x'", (), "禁止 UPDATE")
        check(f"{engine} 审计禁止 UPDATE", ok, msg)
        ok, msg = fails(db, conn, "DELETE FROM audit_log", (), "禁止 DELETE")
        check(f"{engine} 审计禁止 DELETE", ok, msg)
        first_id = conn.execute("SELECT MIN(audit_id) FROM audit_log").fetchone()[0]
        ok, msg = fails(db, conn, "INSERT INTO audit_log (audit_id, actor, event_type) VALUES (?, 'system', 'note')", (first_id,))
        check(f"{engine} 审计禁止覆盖已有行（插入已有 audit_id）", ok, msg)
        if engine == "mysql":
            ok, msg = fails(db, conn, "REPLACE INTO audit_log (audit_id, actor, event_type) VALUES (?, 'system', 'note')", (first_id,), "audit_log 只许追加")
            check("mysql 审计 REPLACE 覆盖被拦（BEFORE INSERT 防覆盖触发器先拦，DELETE 触发器兜底）", ok, msg)
        if engine == "sqlite":
            ok, msg = fails(db, conn, "INSERT OR REPLACE INTO audit_log (audit_id, actor, event_type) VALUES (?, 'system', 'note')", (first_id,), "禁止覆盖")
            check("sqlite 审计 INSERT OR REPLACE 被拦", ok, msg)
        ins = ("INSERT INTO incidents (incident_id, node_id, source, severity, dedup_key, detected_at) "
               "VALUES (?, 'ci-01', 'alert', 'major', 'ci-01:x', '2026-01-01T00:00:00.000Z')")
        conn.execute(ins, ("INC-SC-0001",))
        ok, msg = fails(db, conn, ins, ("INC-SC-0002",))
        check(f"{engine} 同源未闭环事故不许重复开单", ok, msg)
        conn.execute("UPDATE incidents SET status = 'resolved', closed_at = '2026-01-01T00:05:00.000Z' WHERE incident_id = 'INC-SC-0001'")
        try:
            conn.execute(ins, ("INC-SC-0002",))
            reopened = True
        except db.errors:
            reopened = False
        check(f"{engine} 闭环后同源故障可重新开单", reopened)
        ok, msg = fails(db, conn, "UPDATE incidents SET approval_state = 'rejected', approval_reason = '  ' WHERE incident_id = 'INC-SC-0002'")
        check(f"{engine} 驳回必须带理由（CHECK）", ok, msg)
        ok, msg = fails(db, conn, "UPDATE incidents SET status = 'handoff', handoff_json = '{}' WHERE incident_id = 'INC-SC-0002'")
        check(f"{engine} 转人工必须带证据包（CHECK）", ok, msg)
        ok, msg = fails(db, conn, "UPDATE incidents SET closed_at = '2025-12-31T23:59:59.100Z' WHERE incident_id = 'INC-SC-0002'")
        check(f"{engine} 关闭时间早于发现时间被拒（按时刻比较）", ok, msg)
        ok, msg = fails(db, conn, "UPDATE incidents SET plan_json = 'not json' WHERE incident_id = 'INC-SC-0002'")
        check(f"{engine} JSON 列只收合法 JSON", ok, msg)
    finally:
        conn.close()

    # ---- 端到端：处置闭环落到该引擎（MCP 子进程同引擎） ----
    e2e = replace(s, data_dir=tmp / "e2e", db_path=tmp / "e2e" / "ops-agent.db")
    # 与核心读写共用同一个自检库（审计只追加，不清行），S02 在另一台节点 prod-app-01，事故号顺延
    inj = Injector.from_settings(e2e)
    inj.reset()
    inj.inject("S02")
    Patrol.from_settings(e2e).run_once()
    inc = next(i for i in list_incidents(Database(e2e)) if i["node_id"] == "prod-app-01" and i["open"])
    d = asyncio.run(DiagnosisService(e2e).diagnose_incident(inc["incident_id"]))
    svc = RemediationService(e2e)
    prop = asyncio.run(svc.propose(inc["incident_id"]))
    pid = (prop["result"].get("data") or {}).get("plan_id")
    svc.store.decide(pid, "approved", "陈默", None)
    rep = asyncio.run(svc.execute(pid))
    row = [r for r in list_incidents(Database(e2e)) if r["incident_id"] == inc["incident_id"]][0]
    check(f"{engine} 端到端：S02 诊断 → 方案 → 审批 → MCP 执行 → 验收关闭，全程落在 {engine}",
          d["disposition"]["direction"] == "auto_fix" and rep.outcome == "resolved" and row["status"] == "resolved",
          f"{inc['incident_id']} {pid} outcome={rep.outcome} status={row['status']}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sqlite_cols: dict[str, list[str]] = {}
    with tempfile.TemporaryDirectory(prefix="opsagent-db3-") as tmp:
        for engine in ("sqlite", "mysql", "postgresql"):
            try:
                run_engine(engine, Path(tmp), sqlite_cols)
            except Exception as exc:  # noqa: BLE001
                check(f"{engine} 自检过程未出异常", False, f"{type(exc).__name__}: {exc}")
    print()
    if _failures:
        print(f"三引擎自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("三引擎自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
