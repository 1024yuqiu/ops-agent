"""评测指标（四期）：只从运行明细（runner.run_round 的 records）算，口径写在每个指标的 definition 里。

报告、README 成绩单、演示台成绩单面板三处都只显示这里算出的 display 字符串（同源）；
scorecard_selfcheck 会用本模块对报告里的明细重算一遍，与报告里存的指标逐字比对，防手改。
"""

from __future__ import annotations

import math
from typing import Any

METRICS_VERSION = "metrics-1"  # compute() 的口径版本；judge() 抽出来供重判用，未改任何判定
JUDGED = ("detected", "diagnosis_correct", "direction_correct", "closed_loop_pass", "handoff_ok", "rollback_ok")


def keyword_miss(text: str | None, keywords: list[str]) -> list[str]:
    """根因关键词判定：返回没命中的关键词（空 = 全部命中），不分大小写。"""
    t = (text or "").casefold()
    return [k for k in keywords if k.casefold() not in t]


def judge(rec: dict[str, Any]) -> dict[str, Any]:
    """一次运行通过与否，只从原始事实判（运行器与 scorecard_selfcheck 共用这一个函数）。运行出过异常的，闭环、转人工、回滚一律判失败。
    不适用的项为 None（例如转人工场景没有闭环）。"""
    gold = rec["gold"]
    opened = rec.get("opened") or []
    incs = rec.get("incidents") or []
    err = bool(rec.get("error"))
    all_diag = bool(opened) and len(incs) == len(opened)
    diag_ok = all_diag and all(i["verdict"] == "confirmed" and i["fault_type"] == gold["fault_type"]
                               and not keyword_miss(i["root_cause"], gold["root_cause_keywords"]) for i in incs)
    out: dict[str, Any] = {"detected": bool(opened), "diagnosis_correct": diag_ok, "closed_loop_pass": None, "handoff_ok": None,
                           "rollback_ok": None}
    if rec["expect_direction"] == "handoff":
        out["direction_correct"] = all_diag and all(i["direction"] == "handoff" for i in incs)
    else:
        out["direction_correct"] = any(i["direction"] == "auto_fix" for i in incs)
    if rec["kind"] == "scenario" and rec["expect_direction"] == "handoff":
        h = rec.get("handoff_raw") or {}
        out["handoff_ok"] = (not err and out["direction_correct"] and bool(h.get("propose_refused")) and all(h["propose_refused"])
                             and h.get("plans_submitted") == 0 and len(h.get("statuses") or []) == len(opened)
                             and all(st == "handoff" for st in h["statuses"])
                             and all(p["summary"] and p["root_cause_present"] for p in h.get("packs") or [{"summary": ""}]))
    if rec["kind"] == "scenario" and rec["expect_direction"] == "auto_fix":
        p = rec.get("plan") or {}
        out["closed_loop_pass"] = (not err and out["direction_correct"] and p.get("propose_status") == "ok" and p.get("outcome") == "resolved"
                                   and p.get("incident_status") == "resolved" and p.get("rolled_back") == 0 and p.get("gold_all_passed") is True
                                   and bool(p.get("node_incidents")) and all(st == "resolved" for st in p["node_incidents"].values()))
    rb = rec.get("rollback") or {}
    if rb.get("triggered") or rec["kind"] == "rollback_act":
        out["rollback_ok"] = (not err and bool(rb.get("triggered")) and rb.get("rollback_status") == "ok" and rb.get("restored") is True
                              and not rb.get("diff") and rb.get("incident_status") == "rolled_back" and bool(rb.get("pack_summary"))
                              and (rb.get("pack_evidence") or 0) > 0)
    return out


def pct(num: int, den: int) -> str:
    return f"{100.0 * num / den:.1f}%（{num}/{den}）" if den else "—（0/0，无样本）"


def secs(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f} 秒"


def nearest_rank(values: list[float], q: float) -> float | None:
    """最近秩分位数（不插值）：第 ceil(q·n) 个（从 1 数）。"""
    if not values:
        return None
    xs = sorted(values)
    return xs[max(1, math.ceil(q * len(xs))) - 1]


def dist(values: list[float]) -> dict[str, Any]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"n": 0, "mean": None, "min": None, "p50": None, "p90": None, "max": None}
    return {"n": len(vals), "mean": round(sum(vals) / len(vals), 3), "min": round(min(vals), 3), "p50": round(nearest_rank(vals, 0.5), 3),
            "p90": round(nearest_rank(vals, 0.9), 3), "max": round(max(vals), 3)}


def dist_display(d: dict[str, Any]) -> str:
    if not d["n"]:
        return "—（无样本）"
    return f"均值 {d['mean']:.1f} 秒（最短 {d['min']:.1f} / P50 {d['p50']:.1f} / P90 {d['p90']:.1f} / 最长 {d['max']:.1f}，n={d['n']}）"


def _rate(key: str, name: str, num: int, den: int, sample: str, definition: str) -> dict[str, Any]:
    return {"key": key, "name": name, "kind": "rate", "num": num, "den": den, "value": round(num / den, 4) if den else None,
            "display": pct(num, den), "sample": sample, "definition": definition}


def compute(run: dict[str, Any]) -> dict[str, Any]:
    recs = run["records"]
    scen = [r for r in recs if r["kind"] == "scenario"]
    auto = [r for r in scen if r["expect_direction"] == "auto_fix"]
    hand = [r for r in scen if r["expect_direction"] == "handoff"]
    acts = [r for r in recs if r["kind"] == "rollback_act"]
    rb = [r for r in recs if (r.get("rollback") or {}).get("triggered") or r["kind"] == "rollback_act"]
    incs = [i for r in scen for i in r["incidents"]]
    n_case = len({r["case_id"] for r in scen})
    rep = run["repeats"]
    ledger = [row for r in recs for row in r["ledger"]]
    closed = [row["total_seconds"] for row in ledger if row["total_seconds"] is not None]
    waits = [row["approval_wait_seconds"] for row in ledger if row["approval_wait_seconds"] is not None]
    llm_calls = sum(int(row["llm_calls"] or 0) for row in ledger)
    tok_in = sum(int(row["tokens_in"] or 0) for row in ledger)
    tok_out = sum(int(row["tokens_out"] or 0) for row in ledger)
    costs = [float(row["cost_usd"] or 0) for row in ledger]
    max_row = max(ledger, key=lambda row: float(row["cost_usd"] or 0), default=None)
    tool_calls = sum(r.get("tool_calls", 0) for r in recs)
    exec_steps = sum(int(row["exec_steps"] or 0) for row in ledger)
    errors = [f"{r['case_id']}#{r['repeat']}" for r in recs if r.get("error")]

    metrics = [
        _rate("detection", "检测率", sum(r["detected"] for r in scen), len(scen), f"{n_case} 个场景 × {rep} 次 = {len(scen)} 次注入",
              "注入故障后跑一轮巡检，目标节点开出至少 1 起事故的次数 ÷ 注入次数"),
        _rate("diagnosis_accuracy", "诊断正确率（定位准确率）", sum(r["diagnosis_correct"] for r in scen), len(scen),
              f"{len(scen)} 次场景运行（含 {len(incs)} 起事故诊断）",
              "一次场景运行算对：目标节点本轮每起事故的诊断都是「根因已定」、fault_type 与标准答案一致、根因文字命中场景 "
              "root_cause_keywords 全部关键词（不分大小写）。程序化判定，不用模型当裁判"),
        _rate("closed_loop_pass", "处置闭环通过率（修复成功率）", sum(bool(r["closed_loop_pass"]) for r in auto), len(auto),
              f"可修场景 {len({r['case_id'] for r in auto})} 个 × {rep} 次 = {len(auto)} 次",
              "可修场景（auto_fixable=true，S05 按裁定不计入）走完：诊断为可自动修 → 方案提交 → 审批人演示角色批准 → 执行控制器"
              " outcome=resolved 且未回滚 → 场景标准答案 verify_probes 全部通过 → 目标节点本轮事故全部 resolved"),
        _rate("handoff_accuracy", "转人工正确率", sum(bool(r["handoff_ok"]) for r in hand), len(hand),
              f"不可修场景 {len({r['case_id'] for r in hand})} 个 × {rep} 次 = {len(hand)} 次",
              "不可修场景（S05、S09–S12）每起事故诊断方向为转人工、事故状态 handoff、证据包含概述与根因判断、生成方案被拒且库里没有方案"),
        _rate("sop_top1", "SOP 检索命中率 top-1", sum(i["sop_top1"] for i in incs), len(incs), f"{len(incs)} 起事故诊断",
              "诊断 Agent 自己发出的那次 sop_search（top_k=5）：第 1 名篇目属于场景标准答案 sop_refs"),
        _rate("sop_top3", "SOP 检索命中率 top-3", sum(i["sop_top3"] for i in incs), len(incs), f"{len(incs)} 起事故诊断",
              "同上，前 3 名里至少有 1 篇属于场景标准答案 sop_refs"),
        _rate("rollback_success", "回滚成功率", sum(bool(r["rollback_ok"]) for r in rb), len(rb),
              f"触发回滚 {len(rb)} 次（回滚幕 {len(acts)} 次" + (f"，其余 {len(rb) - len(acts)} 次来自可修场景" if len(rb) > len(acts) else "") + "）",
              "应回滚或已触发自动回滚的运行：rollback_run 成功、rollback_restored=1、回滚后节点与执行前快照逐项比对（配置项 + 状态指纹）"
              "无差异、事故 rolled_back 且带证据包。回滚幕没触发回滚也按失败计"),
        _rate("rollback_act_repro", "回滚幕复现率", sum(1 for r in acts if (r.get("plan") or {}).get("outcome") == r.get("expect_outcome")),
              len(acts), f"{'、'.join(dict.fromkeys('回滚幕 ' + r['scenario_id'] + (' + ' + r['variant'] if r.get('variant') else '') for r in acts)) or '回滚幕'} × {len(acts)} 次",
              "回滚幕每次都走到「验收不通过 → 自动回滚」（执行控制器 outcome=rolled_back，与演示剧本 expect 一致）"),
    ]
    cost = {"key": "cost_per_incident", "name": "平均每单成本", "kind": "cost", "value": round(sum(costs) / len(costs), 6) if costs else None,
            "max": round(max(costs), 6) if costs else None, "max_incident": f"{max_row['incident_id']}" if max_row else None,
            "llm_calls": llm_calls, "tokens_in": tok_in, "tokens_out": tok_out, "incidents": len(ledger), "tool_calls": tool_calls,
            "exec_steps": exec_steps,
            "display": (f"${(sum(costs) / len(costs)) if costs else 0:.6f}/单（最贵一单 ${max(costs) if costs else 0:.6f}；"
                        f"模型调用 {llm_calls} 次、token {tok_in}+{tok_out}）"),
            "sample": f"{len(ledger)} 单（对账视图 v_incident_ledger 每事故一行）",
            "definition": "按审计表 llm_call 行的输入/输出 token 与所用模型公开单价折算（cost_usd 列，不手填），对账视图逐单汇总后取均值与最大值。"
                          f"本版诊断与方案生成是确定性规则，不调用模型，所以 token 与成本如实为 0；MCP 工具调用 {tool_calls} 次、"
                          f"命令执行 {exec_steps} 步全在本机模拟节点上跑，云成本标 0（只占本机算力）"}
    t_inc = dist(closed)
    t_wait = dist(waits)
    t_case = dist([r["timing"].get("wall_s") for r in recs])
    timing = [
        {"key": "time_per_incident", "name": "平均全程耗时（告警 → 关闭）", "kind": "time", "dist": t_inc, "value": t_inc["mean"],
         "display": dist_display(t_inc), "sample": f"{t_inc['n']} 单（已关闭：resolved / rolled_back / handoff）",
         "definition": "对账视图 total_seconds = closed_at − detected_at（巡检发现 → 验收关闭 / 回滚完成 / 转人工落档），真实墙钟；分位数取最近秩"},
        {"key": "approval_wait", "name": "审批等待", "kind": "time", "dist": t_wait, "value": t_wait["mean"],
         "display": dist_display(t_wait), "sample": f"{t_wait['n']} 单（生成了方案的事故）",
         "definition": "对账视图 approval_wait_seconds = 审批决定时间 − 方案提交时间。评测中由评测运行器以审批人演示角色在提交后立即批准"
                       "（审计 via=eval），这个数只反映程序间隔，不代表真人审批耗时；全程耗时里已含这一段"},
        {"key": "time_per_run", "name": "每次运行耗时（复位 → 判定完）", "kind": "time", "dist": t_case, "value": t_case["mean"],
         "display": dist_display(t_case), "sample": f"{t_case['n']} 次运行",
         "definition": "评测运行器墙钟：复位、注入、巡检、诊断（每次诊断拉起一个 MCP 子进程）、方案、执行、验收与判定的总和"},
    ]
    per_case = []
    for cid in run["case_ids"]:
        rs = [r for r in recs if r["case_id"] == cid]
        ii = [i for r in rs for i in r["incidents"]]
        one = rs[0]
        track = "回滚幕" if one["kind"] == "rollback_act" else ("可修" if one["expect_direction"] == "auto_fix" else "转人工")
        if one["kind"] == "rollback_act":
            outcome = pct(sum(bool(r["rollback_ok"]) for r in rs), len(rs))
        elif one["expect_direction"] == "auto_fix":
            outcome = pct(sum(bool(r["closed_loop_pass"]) for r in rs), len(rs))
        else:
            outcome = pct(sum(bool(r["handoff_ok"]) for r in rs), len(rs))
        per_case.append({"case_id": cid, "title": one["title"], "track": track, "runs": len(rs),
                         "detected": pct(sum(r["detected"] for r in rs), len(rs)),
                         "diagnosis": pct(sum(r["diagnosis_correct"] for r in rs), len(rs)) if one["kind"] == "scenario" else "（不计入）",
                         "sop_top1": pct(sum(i["sop_top1"] for i in ii), len(ii)) if one["kind"] == "scenario" else "（不计入）",
                         "sop_top3": pct(sum(i["sop_top3"] for i in ii), len(ii)) if one["kind"] == "scenario" else "（不计入）",
                         "outcome": outcome, "wall_mean_s": round(sum(r["timing"].get("wall_s", 0) for r in rs) / len(rs), 1),
                         "errors": sum(1 for r in rs if r.get("error"))})
    return {"version": METRICS_VERSION, "metrics": metrics, "cost": cost, "timing": timing, "per_case": per_case, "errors": errors}
