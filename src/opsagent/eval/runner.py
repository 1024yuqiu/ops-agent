"""评测运行器（四期）：对评测集里的每个用例全程真跑，逐次留下明细记录，不在这里算指标（指标见 metrics.py）。

每次运行都在独立的临时数据目录里从头来，不碰仓库 var/，与演示台、自检互不影响：
    复位 4 台节点 → 注入场景（回滚幕带演示变体）→ 一轮巡检开事故 → 对目标节点每起新事故跑诊断（DiagnosisService，MCP 子进程取数）
    → 可修类：按诊断生成方案（MCP plan_propose）→ 评测运行器以审批人演示角色经与审批页同一入口批准（审计 via=eval）
              → 执行控制器（MCP：snapshot_save → exec_step_run → verify_check → 不通过 rollback_run）
              → 用场景标准答案的 verify_probes 独立复核；回滚的用执行前快照逐项比对
    → 转人工类：确认事故 handoff、带证据包、生成方案被拒
    → 读对账视图 v_incident_ledger（每单耗时、审批等待、模型调用与 token、成本）
本模块只采集「原始事实」（结论、故障类型、根因原文、探针结果、快照差异、事故状态……），通过与否一律由 metrics.judge()
从这些事实判出来；scorecard_selfcheck 会用同一个 judge() 对报告里的每条明细重判，防止只改结论不改事实。
标准答案只在本模块读（场景文件、演示剧本），诊断与执行代码拿不到；不调用任何模型做裁判。
运行中出异常的那次照样记一条（error 字段），按失败计入，不跳过、不重跑。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from opsagent.agent.diagnosis import DiagnosisService
from opsagent.agent.patrol import Patrol
from opsagent.agent.remediation import RemediationService
from opsagent.config import Settings, load_settings
from opsagent.eval.evalset import ROOT
from opsagent.eval.metrics import judge, keyword_miss
from opsagent.nodes.injector import Injector
from opsagent.safety import snapshot as snap
from opsagent.services.verify import run_probes
from opsagent.store.incidents import list_incidents
from opsagent.store.remediation import RemediationError
from opsagent.store.sql import Database

APPROVER = "陈默"  # 审批人演示角色（设定集：技术中心运维部负责人）
RUNNER_VERSION = "eval-runner-2"
LEDGER_COLS = ("incident_id", "status", "fault_type", "plan_id", "total_seconds", "approval_wait_seconds", "llm_calls", "tokens_in",
               "tokens_out", "cost_usd", "exec_steps", "filter_blocks")


def utc_now() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def load_scenario(sid: str) -> dict[str, Any]:
    return json.loads(next((ROOT / "content" / "scenarios").glob(f"{sid}-*.json")).read_text(encoding="utf-8"))


def eval_settings(tmp: Path) -> Settings:
    """评测固定口径：SQLite 事故库、模拟执行通道、本地指标、通知与外部接入全关（与调用方环境变量无关，结果可复现）。"""
    tmp.mkdir(parents=True, exist_ok=True)
    return replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db", db_engine="sqlite", exec_channel="sim",
                   metrics_source="local", notify_channel="none", monitor_source="none", cmdb_source="none")


def _ledger(db: Database) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(f"SELECT {', '.join(LEDGER_COLS)} FROM v_incident_ledger ORDER BY incident_id").fetchall()
    finally:
        conn.close()
    return [{k: r[k] for k in LEDGER_COLS} for r in rows]


def _incident_row(db: Database, incident_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = conn.execute("SELECT status, handoff_json, rolled_back, rollback_restored, plan_id FROM incidents WHERE incident_id = ?",
                           (incident_id,)).fetchone()
    finally:
        conn.close()
    d = dict(row) if row else {}
    if isinstance(d.get("handoff_json"), str):
        d["handoff_json"] = json.loads(d["handoff_json"])
    return d


def _count(db: Database, sql: str, params: tuple = ()) -> int:
    conn = db.connect()
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def run_case(case: dict[str, Any], repeat: int, base: Path) -> dict[str, Any]:
    """跑一个用例一次，返回明细记录（原始事实 + judge() 判出的通过与否）。异常也落一条（error），按失败计。"""
    sc = load_scenario(case["scenario"])
    rec: dict[str, Any] = {
        "case_id": case["case_id"], "repeat": repeat, "kind": case["kind"], "scenario_id": sc["scenario_id"], "variant": case.get("variant"),
        "title": case["title"], "expect_direction": case["expect_direction"], "expect_outcome": case.get("expect_outcome"),
        "target_node": sc["target_node"], "gold": {"fault_type": sc["fault_type"], "root_cause_keywords": sc["root_cause_keywords"],
                                                   "sop_refs": sc["sop_refs"], "auto_fixable": sc["auto_fixable"]},
        "started_at": utc_now(), "opened": [], "incidents": [], "false_alarms": [], "plan": None, "rollback": None, "handoff_raw": None,
        "timing": {}, "ledger": [], "tool_calls": 0, "error": None,
    }
    t0 = time.perf_counter()
    try:
        _run(case, sc, rec, base / f"{case['case_id']}-r{repeat}")
    except Exception as exc:  # noqa: BLE001  评测要如实记失败，不让一次异常吞掉整轮
        rec["error"] = f"{type(exc).__name__}: {exc}\n" + "".join(traceback.format_exc().splitlines(keepends=True)[-6:])
    rec["timing"]["wall_s"] = round(time.perf_counter() - t0, 3)
    rec["finished_at"] = utc_now()
    rec.update(judge(rec))
    return rec


def _run(case: dict[str, Any], sc: dict[str, Any], rec: dict[str, Any], tmp: Path) -> None:
    s = eval_settings(tmp)
    db = Database(s)
    node = sc["target_node"]
    tm = rec["timing"]
    inj = Injector.from_settings(s)
    inj.reset()
    t = time.perf_counter()
    inj.inject(sc["scenario_id"], case.get("variant"))
    Patrol.from_settings(s).run_once()
    tm["detect_s"] = round(time.perf_counter() - t, 3)
    incs = sorted(list_incidents(db), key=lambda i: i["incident_id"])
    mine = [i for i in incs if i["node_id"] == node]
    rec["opened"] = [{"incident_id": i["incident_id"], "rule": i["rule"]} for i in mine]
    rec["false_alarms"] = [{"node_id": i["node_id"], "rule": i["rule"]} for i in incs if i["node_id"] != node]

    # ---- 诊断（每起事故一次） ----
    t = time.perf_counter()
    for inc in mine:
        t1 = time.perf_counter()
        d = asyncio.run(DiagnosisService(s).diagnose_incident(inc["incident_id"]))
        hits = [h["doc_id"] for h in (d.get("search") or {}).get("hits", [])]
        gold_refs = set(sc["sop_refs"])
        rec["incidents"].append({
            "incident_id": inc["incident_id"], "rule": inc["rule"], "verdict": d["verdict"], "fault_type": d.get("fault_type"),
            "root_cause": d.get("root_cause"), "direction": d["disposition"]["direction"],
            "missing_keywords": keyword_miss(d.get("root_cause"), sc["root_cause_keywords"]),
            "sop_hits": hits, "sop_top1": bool(hits) and hits[0] in gold_refs, "sop_top3": bool(gold_refs & set(hits[:3])),
            "sop_cited": [r["doc_id"] for r in d.get("sop_refs", [])], "tool_calls": len(d.get("tool_calls", [])),
            "diagnose_s": round(time.perf_counter() - t1, 3)})
    tm["diagnose_s"] = round(time.perf_counter() - t, 3)
    rec["tool_calls"] = sum(i["tool_calls"] for i in rec["incidents"])

    if case["expect_direction"] == "handoff":
        _handoff_facts(s, db, mine, rec)
    else:
        primary = next((i for i in rec["incidents"] if i["direction"] == "auto_fix"), None)
        if primary is not None:
            _closed_loop(case, sc, s, db, inj, node, primary["incident_id"], rec)
    rec["ledger"] = _ledger(db)


def _handoff_facts(s: Settings, db: Database, mine: list[dict[str, Any]], rec: dict[str, Any]) -> None:
    svc = RemediationService(s)
    refused = []
    for inc in mine:
        try:
            asyncio.run(svc.propose(inc["incident_id"]))
            refused.append(False)
        except RemediationError:
            refused.append(True)
    rows = [_incident_row(db, i["incident_id"]) for i in mine]
    packs = [r.get("handoff_json") or {} for r in rows]
    rec["handoff_raw"] = {
        "propose_refused": refused, "plans_submitted": _count(db, "SELECT COUNT(*) FROM audit_log WHERE event_type = 'plan_submitted'"),
        "statuses": [r.get("status") for r in rows],
        "packs": [{"summary": (p.get("summary") or "")[:160], "root_cause_present": p.get("root_cause") is not None,
                   "evidence": len(p.get("evidence") or []), "suggested_actions": len(p.get("suggested_actions") or [])} for p in packs]}


def _closed_loop(case: dict[str, Any], sc: dict[str, Any], s: Settings, db: Database, inj: Injector, node: str, iid: str,
                 rec: dict[str, Any]) -> None:
    tm = rec["timing"]
    svc = RemediationService(s)
    t = time.perf_counter()
    prop = asyncio.run(svc.propose(iid))
    tm["propose_s"] = round(time.perf_counter() - t, 3)
    res = prop["result"]
    pid = (res.get("data") or {}).get("plan_id")
    plan: dict[str, Any] = {"incident_id": iid, "plan_id": pid, "propose_status": res.get("status"), "propose_message": res.get("message")}
    rec["plan"] = plan
    if res.get("status") != "ok" or not pid:
        return
    svc.store.decide(pid, "approved", APPROVER, None, via="eval")
    t = time.perf_counter()
    rep = asyncio.run(svc.execute(pid))
    tm["execute_s"] = round(time.perf_counter() - t, 3)
    plan["outcome"] = rep.outcome
    if rep.rollback is not None or rep.outcome in ("rolled_back", "rollback_failed"):
        rec["rollback"] = {"triggered": True}  # 先记「已触发」：后面采集出异常，这次也留在回滚成功率的分母里（按失败）
    v = svc.store.plan(pid)
    answer = run_probes(inj.store, node, sc["verify_probes"])
    plan.update({
        "steps": [{"step_no": x.get("step_no"), "command": x.get("command"), "exit_code": x.get("exit_code")} for x in rep.steps],
        "incident_status": v.incident_status, "rolled_back": v.rolled_back,
        "verify_failed": [r["probe_id"] for r in (rep.verify or {}).get("results", []) if not r["passed"]],
        "gold_probes": [(r["probe_id"], r["passed"]) for r in answer["results"]], "gold_all_passed": answer["all_passed"],
        "node_incidents": {i["incident_id"]: i["status"] for i in list_incidents(db) if i["node_id"] == node},
    })
    if rec["rollback"] is not None or v.rolled_back:
        snapshot = svc.store.snapshot(v.snapshot_id) if v.snapshot_id else None
        cfg_diff, fp_diff = snap.diff(snapshot, inj.store.load(node)) if snapshot else (["没有执行前快照"], [])
        pack = _incident_row(db, iid).get("handoff_json") or {}
        rec["rollback"] = {"triggered": True, "trigger": "verify_failed" if plan["verify_failed"] else "exec_failed",
                           "rollback_status": "ok" if rep.outcome == "rolled_back" else "failed", "restored": v.rollback_restored == 1,
                           "diff": cfg_diff + fp_diff, "incident_status": v.incident_status,
                           "pack_summary": (pack.get("summary") or "")[:200], "pack_evidence": len(pack.get("evidence") or [])}


def run_round(evalset: dict[str, Any], repeats: int, case_ids: list[str] | None = None,
              progress: Callable[[str], None] = print) -> dict[str, Any]:
    """跑一轮：每个用例 repeats 次，按用例顺序依次跑（不并发，耗时数字才可比）。"""
    cases = [c for c in evalset["cases"] if not case_ids or c["case_id"] in case_ids]
    records = []
    started = utc_now()
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="opsagent-eval-") as tmp:
        for c in cases:
            for r in range(1, repeats + 1):
                rec = run_case(c, r, Path(tmp))
                records.append(rec)
                flag = "ERR" if rec["error"] else "ok"
                progress(f"[{len(records)}/{len(cases) * repeats}] {c['case_id']}#{r} {flag} 诊断{'对' if rec['diagnosis_correct'] else '错'}"
                         f" 闭环={rec['closed_loop_pass']} 转人工={rec['handoff_ok']} 回滚={rec['rollback_ok']} {rec['timing'].get('wall_s')}s"
                         + (f" | {rec['error'].splitlines()[0]}" if rec["error"] else ""))
    return {"started_at": started, "finished_at": utc_now(), "duration_s": round(time.perf_counter() - t0, 1), "repeats": repeats,
            "case_ids": [c["case_id"] for c in cases], "records": records}
