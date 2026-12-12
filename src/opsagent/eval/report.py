"""评测结果落盘与渲染（四期）：一份 JSON 是唯一数据源，eval-report.md、README 成绩单段、演示台成绩单面板都由它渲染。

目录（results/）：
    history/<run_id>.json / .md   每一轮全量评测各留一份，不删不改、不挑
    eval-report.json / .md        正式口径 = history 里最新的一轮（按 run_id 时间序取最后一个，代码决定，不手选），
                                  另附全部历史轮次的关键数字对照
    tmp/                          只跑部分用例或次数不足的试跑（已 gitignore，不进成绩单）
README.md 里 <!-- scorecard:begin --> 与 <!-- scorecard:end --> 之间的成绩单段由 readme_block() 生成，不手填。
"""

from __future__ import annotations

import json
import platform
import sys
from pathlib import Path
from typing import Any

from opsagent.eval.evalset import ROOT
from opsagent.eval.metrics import METRICS_VERSION, compute
from opsagent.eval.runner import RUNNER_VERSION

DISCLAIMER = "数据均为虚构，仅做演示用途"
ENV_NOTE = ("模拟环境数据：4 台本机进程级模拟节点、合成的 SOP 与故障场景，不连接任何真实服务器或监控系统；"
            "诊断与方案生成为确定性规则，不调用模型")
OFFICIAL_RULE = "正式口径取最后一轮全量评测（按 run_id 时间序自动取最新），之前各轮全部保留在 results/history/，不挑轮次"
RESULTS = ROOT / "results"
README = ROOT / "README.md"
BEGIN, END = "<!-- scorecard:begin -->", "<!-- scorecard:end -->"
KEY_ORDER = ("detection", "diagnosis_accuracy", "closed_loop_pass", "handoff_accuracy", "sop_top1", "sop_top3", "rollback_success",
             "rollback_act_repro")


def build_run(run: dict[str, Any], evalset: dict[str, Any], run_id: str) -> dict[str, Any]:
    return {
        "report": "ops-agent 评测报告", "disclaimer": DISCLAIMER, "environment_note": ENV_NOTE, "run_id": run_id,
        "evalset": {"id": evalset["evalset_id"], "version": evalset["version"], "frozen_at": evalset["frozen_at"],
                    "repeats": evalset["repeats"], "judging": evalset["judging"], "errata": evalset.get("errata", [])},
        "runner": RUNNER_VERSION, "metrics_version": METRICS_VERSION,
        "started_at": run["started_at"], "finished_at": run["finished_at"], "duration_s": run["duration_s"],
        "repeats": run["repeats"], "case_ids": run["case_ids"],
        "host": {"python": sys.version.split()[0], "platform": platform.system()},
        "summary": compute(run), "records": run["records"],
    }


def _metric(rep: dict[str, Any], key: str) -> dict[str, Any]:
    s = rep["summary"]
    for m in [*s["metrics"], s["cost"], *s["timing"]]:
        if m["key"] == key:
            return m
    raise KeyError(key)


def history_runs(results: Path = RESULTS) -> list[dict[str, Any]]:
    out = []
    for p in sorted((results / "history").glob("EVAL-*.json")):
        out.append(json.loads(p.read_text(encoding="utf-8")))
    return sorted(out, key=lambda r: r["run_id"])


def build_official(results: Path = RESULTS) -> dict[str, Any]:
    runs = history_runs(results)
    if not runs:
        raise FileNotFoundError("results/history/ 里还没有全量评测结果，先跑 scripts/run_eval.py")
    latest = runs[-1]
    hist = [{"run_id": r["run_id"], "started_at": r["started_at"], "finished_at": r["finished_at"], "duration_s": r["duration_s"],
             "evalset_version": r["evalset"]["version"], "official": r["run_id"] == latest["run_id"],
             "key": {k: _metric(r, k)["display"] for k in (*KEY_ORDER, "cost_per_incident", "time_per_incident")}} for r in runs]
    return {**latest, "official_rule": OFFICIAL_RULE, "history": hist}


# ---------- 渲染 ----------


def _esc(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_md(rep: dict[str, Any]) -> str:
    s = rep["summary"]
    L: list[str] = []
    L += [f"# {rep['report']}", "", f"> **{DISCLAIMER}。** {ENV_NOTE}。", ""]
    L += [f"- 评测轮次：`{rep['run_id']}`（{rep['started_at']} → {rep['finished_at']}，UTC；用时 {rep['duration_s']} 秒）",
          f"- 评测集：`{rep['evalset']['id']}` v{rep['evalset']['version']}（冻结于 {rep['evalset']['frozen_at']}，"
          f"{len(rep['case_ids'])} 个用例 × {rep['repeats']} 次 = {len(rep['records'])} 次运行；`content/eval/evalset.json`）",
          f"- 运行器 `{rep['runner']}`，指标 `{rep['metrics_version']}`，Python {rep['host']['python']}（{rep['host']['platform']}）"]
    if "official_rule" in rep:
        L.append(f"- {rep['official_rule']}")
    if s["errors"]:
        L.append(f"- 运行异常（按失败计入）：{'、'.join(s['errors'])}")
    L += ["", "## 关键数字", "", "| 指标 | 结果 | 样本量 | 口径 |", "|---|---|---|---|"]
    L += [f"| {m['name']} | {m['display']} | {_esc(m['sample'])} | {_esc(m['definition'])} |" for m in s["metrics"]]
    L += ["", "## 成本与耗时", "", "| 指标 | 结果 | 样本量 | 口径 |", "|---|---|---|---|"]
    L += [f"| {m['name']} | {m['display']} | {_esc(m['sample'])} | {_esc(m['definition'])} |" for m in [s["cost"], *s["timing"]]]
    if rep.get("history"):
        L += ["", "## 各轮对照（全部保留，不挑轮次）", "",
              "| 轮次 | 正式口径 | 评测集 | 检测率 | 诊断正确率 | 闭环通过率 | 转人工正确率 | SOP top-1 | SOP top-3 | 回滚成功率 | 每单成本 | 每单全程耗时 |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for h in rep["history"]:
            k = h["key"]
            L.append(f"| `{h['run_id']}` | {'是' if h['official'] else '否'} | v{h['evalset_version']} | {k['detection']} | {k['diagnosis_accuracy']} | "
                     f"{k['closed_loop_pass']} | {k['handoff_accuracy']} | {k['sop_top1']} | {k['sop_top3']} | {k['rollback_success']} | "
                     f"{_esc(k['cost_per_incident'])} | {_esc(k['time_per_incident'])} |")
    L += ["", "## 逐场景汇总", "", "| 用例 | 名称 | 类别 | 运行次数 | 检测 | 诊断正确 | SOP top-1 | SOP top-3 | 处置结果（闭环/转人工/回滚） | 平均每次耗时 | 异常 |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    L += [f"| {c['case_id']} | {_esc(c['title'])} | {c['track']} | {c['runs']} | {c['detected']} | {c['diagnosis']} | {c['sop_top1']} | "
          f"{c['sop_top3']} | {c['outcome']} | {c['wall_mean_s']} 秒 | {c['errors']} |" for c in s["per_case"]]
    L += ["", "## 逐次明细", "",
          "| 运行 | 事故（规则 → 结论 / 故障类型 / 缺关键词 / SOP 检索前 3） | 处置 | 回滚 | 耗时 | 异常 |", "|---|---|---|---|---|---|"]
    for r in rep["records"]:
        incs = "<br>".join(f"{i['incident_id']}（{i['rule']}）→ {i['verdict']} / {i['fault_type']} / "
                           f"{'无' if not i['missing_keywords'] else '缺 ' + '、'.join(i['missing_keywords'])} / "
                           f"{','.join(i['sop_hits'][:3])}{'' if i['sop_top1'] else '（top-1 未中）'}" for i in r["incidents"]) or "（未开事故）"
        p = r.get("plan") or {}
        if r["kind"] == "scenario" and r["expect_direction"] == "handoff":
            disp = f"转人工 {'通过' if r['handoff_ok'] else '未通过'}"
        elif p:
            disp = (f"{p.get('plan_id')} {len(p.get('steps') or [])} 步 → {p.get('outcome')}；标准答案探针 "
                    f"{sum(1 for _, ok in p.get('gold_probes') or [] if ok)}/{len(p.get('gold_probes') or [])}")
            if r["kind"] == "scenario":
                disp += f"；闭环 {'通过' if r['closed_loop_pass'] else '未通过'}"
        else:
            disp = "未生成方案"
        rb = r.get("rollback") or {}
        rbt = (f"{rb.get('trigger')} → restored={rb.get('restored')}，差异 {len(rb.get('diff') or [])} 项，{rb.get('incident_status')}；"
               f"{'成功' if r['rollback_ok'] else '失败'}") if rb.get("triggered") else ("未触发（应触发，计失败）" if r["kind"] == "rollback_act" else "—")
        err = _esc(r["error"].splitlines()[0]) if r.get("error") else ""
        L.append(f"| {r['case_id']}#{r['repeat']} | {_esc(incs)} | {_esc(disp)} | {_esc(rbt)} | {r['timing'].get('wall_s')} 秒 | {err} |")
    L += ["", "## 判定口径（评测集 judging，开跑前与标准答案源文件摘要核对）", ""]
    L += [f"- **{k}**：{v}" for k, v in rep["evalset"]["judging"].items()]
    if rep["evalset"].get("errata"):
        L += ["", "评测集修订留痕：", *[f"- v{e['from']} → v{e['to']}（{e['at']}）：{e['reason']}；变更 {e['changed']}" for e in rep["evalset"]["errata"]]]
    L += ["", "## 复跑", "", "```powershell", "uv run python scripts/run_eval.py              # 全量一轮（13 个用例 × 3 次），落 results/history/ 并刷新本报告与 README 成绩单",
          "uv run python scripts/scorecard_selfcheck.py   # 同源校验：报告 / README / 演示台成绩单面板与 JSON 逐字一致，指标按明细重算一致", "```", "",
          f"{DISCLAIMER}。", ""]
    return "\n".join(L)


def readme_block(rep: dict[str, Any]) -> str:
    s = rep["summary"]
    rows = [_metric(rep, k) for k in KEY_ORDER] + [s["cost"], *s["timing"][:2]]
    L = [BEGIN, "", f"> 模拟环境评测数据，{DISCLAIMER}。由 `results/eval-report.json` 生成（轮次 `{rep['run_id']}`，"
                    f"评测集 v{rep['evalset']['version']}，{len(rep['case_ids'])} 个用例 × {rep['repeats']} 次），请勿手改；"
                    "口径与逐场景明细见 [results/eval-report.md](results/eval-report.md)。", "",
         "| 指标 | 结果 | 样本量 |", "|---|---|---|"]
    L += [f"| {m['name']} | {_esc(m['display'])} | {_esc(m['sample'])} |" for m in rows]
    L += ["", END]
    return "\n".join(L)


def apply_readme(text: str, block: str) -> str:
    if BEGIN not in text or END not in text:
        raise ValueError("README 里没有成绩单标记段")
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    return head + block + tail


def scorecard_payload(rep: dict[str, Any]) -> dict[str, Any]:
    """演示台 /api/scorecard：直接给正式报告的摘要部分（不含逐次明细原文），数字与报告同一份 JSON。"""
    return {"disclaimer": DISCLAIMER, "environment_note": ENV_NOTE, "available": True, "run_id": rep["run_id"],
            "started_at": rep["started_at"], "finished_at": rep["finished_at"], "evalset": {k: rep["evalset"][k] for k in ("id", "version", "repeats")},
            "case_count": len(rep["case_ids"]), "record_count": len(rep["records"]), "official_rule": rep.get("official_rule"),
            "summary": rep["summary"], "history": rep.get("history", [])}


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def publish(results: Path = RESULTS, readme: Path = README) -> dict[str, Any]:
    """按 history 重建正式报告（JSON + MD）并刷新 README 成绩单段。"""
    off = build_official(results)
    write_json(results / "eval-report.json", off)
    (results / "eval-report.md").write_text(render_md(off), encoding="utf-8", newline="\n")
    text = readme.read_text(encoding="utf-8")
    readme.write_text(apply_readme(text, readme_block(off)), encoding="utf-8", newline="\n")
    return off
