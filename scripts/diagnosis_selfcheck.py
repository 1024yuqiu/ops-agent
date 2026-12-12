"""诊断 Agent 端到端自检：全部在临时目录里跑，不碰仓库 var/，可重复执行，不需要网络与模型额度。

    uv run python scripts/diagnosis_selfcheck.py            # 12 个场景全跑（核心 3+1 与扩展场景）
    uv run python scripts/diagnosis_selfcheck.py --core     # 只跑核心场景 S01、S04、S09、S12

每个场景全程真跑：复位 → 注入故障 → 巡检产生告警（落事故）→ 对该节点每个新事故跑诊断
（DiagnosisService 默认路径：每次诊断拉起一个 MCP stdio 子进程，只经工具取数）→ 断言：
  ① 根因与场景标准答案一致：结论文字命中场景 root_cause_keywords 全部关键词（任务书第 6 章的程序化判定）；
  ② 证据链非空，每条证据都能回溯到工具返回：按 audit_id 找到审计表里那次工具调用，工具名、参数、节点一致，
     按证据记下的路径在 tool_result_json（工具返回原文）里重放取值，与证据值相等（或包含）；
  ③ 结论引用的 SOP 篇目与场景 sop_refs 有交集，且引用的章节在 SOP 原文里存在；
  不可自动修的场景，建议方向必须是转人工，事故状态推进到 handoff 并带证据包。
另有：诊断前后节点状态文件逐字节不变（只读）；故障类型与场景 fault_type 一致；审计里有接手、工具调用、结论三类记录。
反例：健康节点（另一台节点有故障时）按「节点 + 规则」诊断、Webhook 假告警事故诊断 → 只能是「未见异常 / 证据不足」，
不许有根因与故障类型；工具连续失败 → 证据不足并转人工。静态检查：诊断代码里没有场景编号、不读场景文件、不直读节点状态、不联网。
标准答案只在本脚本里从场景文件读取，诊断代码拿不到。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.diag_types import resolve  # noqa: E402
from opsagent.agent.diagnosis import DiagnosisError, DiagnosisService  # noqa: E402
from opsagent.agent.mcp_client import ToolTransportError  # noqa: E402
from opsagent.agent.patrol import Patrol  # noqa: E402
from opsagent.config import load_settings  # noqa: E402
from opsagent.console.app import build_server  # noqa: E402
from opsagent.nodes.injector import Injector  # noqa: E402
from opsagent.store.diagnoses import incident_row, latest_diagnosis, tool_call_rows  # noqa: E402
from opsagent.store.incidents import list_incidents  # noqa: E402

CORE = ("S01", "S04", "S09", "S12")
DIAG_MODULES = ("src/opsagent/agent/diagnosis.py", "src/opsagent/agent/playbooks.py", "src/opsagent/agent/diag_types.py",
                "src/opsagent/agent/mcp_client.py", "src/opsagent/store/diagnoses.py")

_failures: list[str] = []
_notes: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    if not ok:
        _failures.append(name)
    return ok


def scenario(sid: str) -> dict[str, Any]:
    path = next((ROOT / "content" / "scenarios").glob(f"{sid}-*.json"))
    return json.loads(path.read_text(encoding="utf-8"))


def settings_for(tmp: Path):
    return replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db")


def state_bytes(inj: Injector) -> dict[str, bytes]:
    return {n: inj.store.path(n).read_bytes() for n in inj.store.node_ids}


def keyword_hit(root_cause: str | None, keywords: list[str]) -> tuple[bool, list[str]]:
    """任务书第 6 章程序化判定：结论命中全部根因关键词即一致（英文不分大小写）。"""
    text = (root_cause or "").casefold()
    missing = [k for k in keywords if k.casefold() not in text]
    return not missing, missing


def trace_evidence(db: Path, d: dict[str, Any]) -> tuple[int, list[str]]:
    """逐条重放证据：返回（可回溯条数，问题清单）。"""
    rows = {r["audit_id"]: r for r in tool_call_rows(db, d["diagnosis_id"])}
    problems: list[str] = []
    ok = 0
    for e in d["evidence"]:
        row = rows.get(e["audit_id"])
        if row is None:
            problems.append(f"{e['id']}：审计里没有 audit_id={e['audit_id']}")
            continue
        if row["tool_name"] != e["tool"] or json.loads(row["tool_args_json"]) != e["args"] or row["tool_status"] != "ok":
            problems.append(f"{e['id']}：审计行工具/参数/状态不符")
            continue
        if e["tool"] in ("metrics_query", "logs_query", "config_get") and e["args"].get("node_id") != d["node_id"]:
            problems.append(f"{e['id']}：证据节点 {e['args'].get('node_id')} 不是诊断节点 {d['node_id']}")
            continue
        result = json.loads(row["tool_result_json"])
        bad = False
        for v in e["values"]:
            try:
                actual = resolve(result, v["path"])
            except LookupError as exc:
                problems.append(f"{e['id']}：{exc}")
                bad = True
                break
            if (v["op"] == "eq" and actual != v["value"]) or (v["op"] == "contains" and v["value"] not in str(actual)):
                problems.append(f"{e['id']}：路径 {v['path']} 重放值 {str(actual)[:60]!r} ≠ 证据值 {str(v['value'])[:60]!r}")
                bad = True
                break
        ok += not bad
    ids = {e["id"]: e for e in d["evidence"]}
    for h in d["hypotheses"]:
        for c in h["checks"]:
            dangling = [x for x in c["evidence"] if x not in ids]
            if dangling:
                problems.append(f"{h['key']} 的判定引用了不存在的证据 {dangling}")
            if c["step"] is not None and not c["step_text"]:
                problems.append(f"{h['key']}：{c['sop']} {c['section']} {c['step']} 在 SOP 原文里找不到")
        if h["status"] == "confirmed":  # 已确认的根因：通过的判定项必须挂着来自观测工具的支持证据
            backed = [c for c in h["checks"] if c["result"] == "pass" and any(
                ids.get(x, {}).get("kind") in ("metric", "log", "config", "probe") and ids.get(x, {}).get("stance") == "supports" for x in c["evidence"])]
            if not backed:
                problems.append(f"{h['key']}：已确认，但没有一项通过的判定挂着观测工具的支持证据")
    return ok, problems


def audit_rows(db: Path, sql: str, *args: Any) -> list[dict[str, Any]]:
    import sqlite3

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


# ---------- 场景 ----------


def run_scenario(sid: str, base: Path, summary: list[dict[str, Any]]) -> None:
    sc = scenario(sid)
    print(f"\n== {sid} {sc['title']}（{sc['fault_type']}，{'可自动修' if sc['auto_fixable'] else '转人工'}，节点 {sc['target_node']}） ==")
    tmp = base / sid
    tmp.mkdir()
    s = settings_for(tmp)
    inj = Injector.from_settings(s)
    inj.reset()
    res = inj.inject(sid)
    check(f"{sid} 注入：探针点亮规则与注入口径一致、其余节点健康", not res.mismatches(), "；".join(res.mismatches()))
    run = Patrol.from_settings(s).run_once()
    incs = [i for i in list_incidents(s.db_path) if i["node_id"] == sc["target_node"]]
    check(f"{sid} 巡检产生告警并开事故", bool(incs) and len(run.created) == len(incs),
          "、".join(f"{i['incident_id']}:{i['rule']}" for i in incs))
    before = state_bytes(inj)
    service = DiagnosisService(s)
    for inc in sorted(incs, key=lambda i: i["incident_id"]):
        t0 = time.perf_counter()
        d = asyncio.run(service.diagnose_incident(inc["incident_id"]))
        secs = time.perf_counter() - t0
        tag = f"{sid} {inc['incident_id']}（{inc['rule']}）"
        hit, miss = keyword_hit(d["root_cause"], sc["root_cause_keywords"])
        check(f"{tag} ① 根因命中标准答案关键词 {sc['root_cause_keywords']}", d["verdict"] == "confirmed" and hit,
              f"{d['verdict_cn']}；缺 {miss}" if miss or d["verdict"] != "confirmed" else (d["root_cause"] or "")[:90] + "…")
        traced, problems = trace_evidence(s.db_path, d)
        check(f"{tag} ② 证据链非空且每条可回溯到工具返回", bool(d["evidence"]) and traced == len(d["evidence"]) and not problems,
              f"{traced}/{len(d['evidence'])} 条可回溯" + (f"；{problems[:3]}" if problems else ""))
        refs = [r["doc_id"] for r in d["sop_refs"]]
        inter = sorted(set(refs) & set(sc["sop_refs"]))
        check(f"{tag} ③ 引用 SOP 与场景 sop_refs 有交集、章节在原文中存在", bool(inter) and all(r["verified"] for r in d["sop_refs"]),
              f"引用 {refs}，场景 {sc['sop_refs']}，交集 {inter}")
        check(f"{tag} 故障类型与场景一致", d["fault_type"] == sc["fault_type"], f"{d['fault_type']} / {sc['fault_type']}")
        direction = d["disposition"]["direction"]
        row = incident_row(s.db_path, inc["incident_id"]) or {}
        if not sc["auto_fixable"]:
            pack = row.get("handoff_json") or {}
            kinds = {e["kind"] for e in pack.get("evidence", [])}
            check(f"{tag} 转人工类：建议方向为转人工，事故进入 handoff 并带证据包", direction == "handoff" and row.get("status") == "handoff"
                  and bool(pack.get("summary")) and bool(pack.get("root_cause")) and "log" in kinds and bool(kinds & {"metric", "probe"})
                  and bool(pack.get("suggested_actions")) and row.get("auto_fixable") == 0,
                  f"方向 {direction}，状态 {row.get('status')}，证据包 {len(pack.get('evidence', []))} 条（{sorted(kinds)}），"
                  f"建议人工动作 {len(pack.get('suggested_actions', []))} 条；依据：{d['disposition'].get('handoff_trigger')}")
        else:
            check(f"{tag} 可自动修类：建议方向为自动修，事故保持 diagnosing 等方案", direction == "auto_fix"
                  and row.get("status") == "diagnosing" and row.get("auto_fixable") == 1,
                  f"状态 {row.get('status')}；方向 {d['disposition']['direction_cn']}")
        concl = audit_rows(s.db_path, "SELECT COUNT(*) n FROM audit_log WHERE trace_id = ? AND event_type = 'diagnosis_concluded'", d["diagnosis_id"])[0]["n"]
        started = audit_rows(s.db_path, "SELECT COUNT(*) n FROM audit_log WHERE trace_id = ? AND event_type = 'note' AND actor = 'diagnosis_agent'", d["diagnosis_id"])[0]["n"]
        calls = len(tool_call_rows(s.db_path, d["diagnosis_id"]))
        attempts = sum(c["attempts"] for c in d["tool_calls"])
        latest = latest_diagnosis(s.db_path, inc["incident_id"]) or {}
        check(f"{tag} 审计：接手 1 条、工具调用 {attempts} 条、结论 1 条，结论可查", started == 1 and calls == attempts and concl == 1
              and latest.get("diagnosis_id") == d["diagnosis_id"] and row.get("root_cause") is not None,
              f"工具调用 {len(d['tool_calls'])} 次（{', '.join(sorted({c['tool'] for c in d['tool_calls']}))}），{secs:.1f}s")
        summary.append({"sid": sid, "incident": inc["incident_id"], "rule": inc["rule"], "verdict": d["verdict"], "fault_type": d["fault_type"],
                        "direction": direction, "keywords": hit, "evidence": len(d["evidence"]), "traced": traced, "refs": refs, "inter": inter,
                        "calls": len(d["tool_calls"]), "confidence": d["confidence"]["level"], "secs": round(secs, 1),
                        "root_cause": d["root_cause"], "trigger": d["disposition"].get("handoff_trigger")})
    check(f"{sid} 诊断只读：诊断前后 4 台节点状态文件逐字节相同", state_bytes(inj) == before)


# ---------- 反例 ----------


class FailingClient:
    def __init__(self) -> None:
        self.calls = 0

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        raise ToolTransportError("模拟：MCP 服务无响应")


def post_json(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read())


def get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def no_root_cause(d: dict[str, Any]) -> bool:
    return (d["verdict"] in ("no_anomaly", "insufficient_evidence") and d["root_cause"] is None and d["fault_type"] is None
            and not any(h["status"] == "confirmed" for h in d["hypotheses"]))


def run_negatives(base: Path) -> None:
    print("\n== 反例：健康节点、假告警、工具失败 ==")
    tmp = base / "negative"
    tmp.mkdir()
    s = settings_for(tmp)
    inj = Injector.from_settings(s)
    inj.reset()
    inj.inject("S01")  # hq-app-01 有故障；诊断其余健康节点，结论不许串到别的节点
    Patrol.from_settings(s).run_once()
    service = DiagnosisService(s)

    for node, rule in (("ci-01", "disk_high"), ("prod-app-01", "health_bad_status"), ("hq-db-01", "service_not_running")):
        d = asyncio.run(service.diagnose_node(node, rule))
        check(f"健康节点 {node} + 规则 {rule}：结论为未见异常/证据不足，不编造根因", no_root_cause(d),
              f"{d['verdict_cn']}；方向 {d['disposition']['direction_cn']}；排除 {len(d['excluded'])} 项：{(d['excluded'] or [''])[0]}")
        traced, problems = trace_evidence(s.db_path, d)
        check(f"健康节点 {node}：证据仍可回溯（{traced} 条）、审计无事故号", traced == len(d["evidence"]) and not problems
              and audit_rows(s.db_path, "SELECT incident_id FROM audit_log WHERE trace_id = ? AND event_type = 'diagnosis_concluded'",
                             d["diagnosis_id"])[0]["incident_id"] is None, "; ".join(problems[:2]))

    # 故障节点上问一条不存在的告警：节点另有已确认故障（磁盘写满），也不许把它当成本告警的根因
    d = asyncio.run(service.diagnose_node("hq-app-01", "cert_expired"))
    check("故障节点 hq-app-01 + 未发生的规则 cert_expired：不借用节点上其他故障的根因",
          d["verdict"] in ("no_anomaly", "insufficient_evidence") and d["root_cause"] is None and d["fault_type"] is None
          and any("另案" in n for n in d["notes"]), f"{d['verdict_cn']}；notes：{[n[:50] for n in d['notes']][:2]}")

    # Webhook 假告警（真 HTTP 入口）→ 诊断 → 演示台接口能看到结论
    server = build_server(replace(s, web_port=0))
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        code, body = post_json(base_url + "/api/webhook/alert", {"node": "hq-db-01", "rule": "disk_high", "level": "critical",
                                                                  "title": "卷 data 使用率 97%", "description": "外部监控：hq-db-01 data 卷 97%"})
        check("Webhook 假告警开事故", code == 201, json.dumps(body, ensure_ascii=False))
        fake_id = body["incident_id"]
        d = asyncio.run(service.diagnose_incident(fake_id))
        row = incident_row(s.db_path, fake_id) or {}
        check("假告警事故：结论为未见异常，不下根因，事故停在 diagnosing、不自动关闭", no_root_cause(d) and d["verdict"] == "no_anomaly"
              and row.get("status") == "diagnosing" and row.get("root_cause") is None and row.get("auto_fixable") is None,
              f"{d['verdict_cn']}；{d['disposition']['summary']}")
        lst = get_json(base_url + "/api/incidents")["incidents"]
        brief = next(i for i in lst if i["incident_id"] == fake_id).get("diagnosis") or {}
        real = next(i for i in lst if i["node_id"] == "hq-app-01" and i["rule"] == "disk_high")
        check("演示台 /api/incidents 带诊断摘要", brief.get("verdict") == "no_anomaly" and real.get("diagnosis") is None)
        asyncio.run(service.diagnose_incident(real["incident_id"]))
        det = get_json(base_url + f"/api/incidents/{real['incident_id']}")
        dd = det.get("diagnosis") or {}
        check("演示台 /api/incidents/<事故号> 返回根因、证据链、SOP 引用、建议方向", bool(dd.get("root_cause")) and bool(dd.get("evidence"))
              and bool(dd.get("sop_refs")) and dd.get("disposition", {}).get("direction") == "auto_fix" and det["incident"]["status"] == "diagnosing",
              f"证据 {len(dd.get('evidence', []))} 条，引用 {[r['doc_id'] for r in dd.get('sop_refs', [])]}")
        page = urllib.request.urlopen(base_url + "/incidents", timeout=10).read().decode("utf-8")
        check("演示台事故页可打开", "incidents" in page)

        # 工具连续失败 → 证据不足并转人工（SOP-14），证据包仍过 DDL 约束
        code, body = post_json(base_url + "/api/webhook/alert", {"node": "ci-01", "rule": "disk_high", "level": "warning",
                                                                  "description": "外部监控：ci-01 磁盘告警"})
        fail_id = body["incident_id"]
        fc = FailingClient()
        d = asyncio.run(service.diagnose_incident(fail_id, client=fc))
        row = incident_row(s.db_path, fail_id) or {}
        check("工具连续 3 次失败：中止、证据不足、转人工，不下根因", no_root_cause(d) and d["verdict"] == "insufficient_evidence"
              and bool(d["aborted"]) and fc.calls == 3 and d["disposition"]["direction"] == "handoff" and row.get("status") == "handoff"
              and (row.get("handoff_json") or {}).get("root_cause", "").startswith("证据不足"),
              f"调用 {fc.calls} 次；{d['aborted']}；事故 {row.get('status')}")
        calls = tool_call_rows(s.db_path, d["diagnosis_id"])
        check("工具失败也逐次落审计", len(calls) == 3 and all(c["tool_status"] == "error" for c in calls))
        try:
            asyncio.run(service.diagnose_incident(fail_id))
            refused = False
        except DiagnosisError:
            refused = True
        check("已转人工的事故不再诊断（SOP-14 风险提示）", refused)
        try:
            asyncio.run(service.diagnose_incident("INC-19990101-0001"))
            refused = False
        except DiagnosisError:
            refused = True
        check("不存在的事故号被拒", refused)
    finally:
        server.shutdown()
        server.server_close()

    # 命令行
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPSAGENT_")}
    env["PYTHONUTF8"] = "1"

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "opsagent.agent.diagnosis", *args, "--data-dir", str(tmp)], cwd=ROOT, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=180)

    open_inc = next(i for i in list_incidents(s.db_path) if i["node_id"] == "hq-app-01" and i["status"] == "open")
    r = cli("run", open_inc["incident_id"])
    check("命令行 run <事故号>：退出码 0，输出根因与证据链", r.returncode == 0 and "根因：" in r.stdout and "证据链" in r.stdout,
          r.stdout.splitlines()[2][:100] if r.returncode == 0 and len(r.stdout.splitlines()) > 2 else r.stderr[-200:])
    r = cli("show", open_inc["incident_id"], "--json")
    check("命令行 show --json：读回同一事故的结论", r.returncode == 0 and json.loads(r.stdout)["incident_id"] == open_inc["incident_id"])
    r = cli("run", "--node", "ci-01", "--rule", "disk_high")
    check("命令行 run --node --rule：健康节点退出码 0、未见异常", r.returncode == 0 and "未见异常" in r.stdout, r.stderr[-200:])
    r = cli("run", fail_id)
    check("命令行 run 已转人工事故：退出码 2", r.returncode == 2, r.stderr.strip()[-120:])


# ---------- 静态检查 ----------


def static_checks() -> None:
    print("\n== 静态检查：诊断代码不碰标准答案、不直读节点、不联网 ==")
    bad: list[str] = []
    for rel in DIAG_MODULES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for pat, why in ((r"\bS(0[1-9]|1[0-2])\b", "场景编号"), (r"scenario", "场景文件/目录"),
                         (r"root_cause_keywords|expected_fix_actions|verify_probes", "标准答案字段"),
                         (r"opsagent\.nodes|state\.json|NodeStore", "直读节点状态"), (r"\b(urllib|http\.client|requests|httpx|socket)\b", "联网"),
                         (r"llm_|OPSAGENT_LLM|openai|anthropic", "模型调用")):
            for m in re.finditer(pat, text):
                line = text.count("\n", 0, m.start()) + 1
                bad.append(f"{rel}:{line} {why}：{m.group(0)}")
    check("诊断模块里没有场景编号、场景文件、标准答案字段、节点状态直读、网络与模型调用", not bad, "；".join(bad[:5]))


def print_summary(summary: list[dict[str, Any]]) -> None:
    print("\n== 汇总 ==")
    print("场景 | 事故 | 规则 | 结论 | 故障类型 | 方向 | 关键词 | 证据(可回溯) | SOP 引用 ∩ 场景 | 置信 | 工具调用 | 秒")
    for r in summary:
        print(f"{r['sid']} | {r['incident']} | {r['rule']} | {r['verdict']} | {r['fault_type']} | {r['direction']} | "
              f"{'命中' if r['keywords'] else '未命中'} | {r['evidence']}({r['traced']}) | {','.join(r['refs'])} ∩ = {','.join(r['inter'])} | "
              f"{r['confidence']} | {r['calls']} | {r['secs']}")
    for n in _notes:
        print(f"[NOTE] {n}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="诊断 Agent 端到端自检")
    ap.add_argument("--core", action="store_true", help=f"只跑核心场景 {', '.join(CORE)}")
    ap.add_argument("--summary-json", help="把汇总写到这个文件（可选）")
    args = ap.parse_args()
    ids = list(CORE) if args.core else [f"S{i:02d}" for i in range(1, 13)]
    summary: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="opsagent-diagcheck-") as t:
        base = Path(t)
        for sid in ids:
            run_scenario(sid, base, summary)
        run_negatives(base)
    static_checks()
    print_summary(summary)
    if args.summary_json:
        Path(args.summary_json).write_text(json.dumps({"summary": summary, "notes": _notes, "failures": _failures},
                                                      ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n用时 {time.perf_counter() - t0:.0f}s")
    if _failures:
        print(f"诊断自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("诊断自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
