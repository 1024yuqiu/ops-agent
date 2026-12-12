"""成绩单同源自检（四期）：评测报告、README 成绩单段、演示台成绩单面板三处数字同源，且指标能按明细重算出来。

    uv run python scripts/scorecard_selfcheck.py

只读仓库 results/ 与 README（不改任何文件），演示台在临时数据目录里起、只绑 127.0.0.1 的随机端口。逐项：
1. 评测集：标准答案源文件与 content/eval/evalset.json 冻结摘要一致；正式报告用的评测集版本就是当前版本。
2. 两轮都留：results/history/ 至少 2 轮全量评测（用例齐、次数够），每轮的 .md 由同一轮 JSON 渲染（逐字一致）。
3. 不挑轮次：正式报告 = history 最新一轮（按 run_id 时间序）+ 各轮对照，由代码重建结果与 results/eval-report.json 完全相同。
4. 防手改：当前运行器采集的每条明细，用 metrics.judge() 从原始事实（结论、根因原文、探针、快照差异、事故状态）重判通过与否；
   每一轮的指标按该轮逐次明细用 metrics.compute 重算，与 JSON 里存的逐项相同；比率指标的 display 与分子分母一致。
5. 三处同源：results/eval-report.md、README 成绩单段由正式 JSON 渲染（逐字一致）；演示台 GET /api/scorecard 与正式 JSON 的摘要逐项相同；
   成绩单页 /report 可打开、带虚构横幅，前端只显示接口给的 display 字符串、不自己算数。
6. 标注：报告、README 成绩单段、接口都带「数据均为虚构，仅做演示用途」与模拟环境说明；每个指标都有样本量与口径。
全部通过退出码 0。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import urllib.request
from dataclasses import replace
from pathlib import Path

from opsagent.config import load_settings
from opsagent.console.app import build_server
from opsagent.eval import evalset as es_mod
from opsagent.eval.metrics import JUDGED, compute, judge, pct
from opsagent.eval.report import (BEGIN, DISCLAIMER, END, ENV_NOTE, README, RESULTS, build_official, history_runs, readme_block,
                                  render_md, scorecard_payload)

ROOT = Path(__file__).resolve().parents[1]
_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    if not ok:
        _failures.append(name)
    return ok


def roundtrip(obj):
    return json.loads(json.dumps(obj, ensure_ascii=False))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    print("== 1. 评测集冻结 ==")
    es = es_mod.load()
    bad = es_mod.mismatches(es)
    check(f"评测集 {es['evalset_id']} v{es['version']}：{len(es['sources'])} 份标准答案源文件与冻结摘要一致", not bad, "；".join(bad))
    off_path = RESULTS / "eval-report.json"
    if not check("正式报告 results/eval-report.json 存在", off_path.exists()):
        return 1
    official = json.loads(off_path.read_text(encoding="utf-8"))
    check("正式报告用的评测集版本 = 当前评测集版本", official["evalset"]["version"] == es["version"],
          f"{official['evalset']['version']} / {es['version']}")

    print("\n== 2. 两轮都留 ==")
    runs = history_runs()
    case_ids = [c["case_id"] for c in es["cases"]]
    full = [r for r in runs if r["repeats"] >= r["evalset"]["repeats"] and len(r["records"]) == len(r["case_ids"]) * r["repeats"]
            and sorted({x["case_id"] for x in r["records"]}) == sorted(r["case_ids"])]
    check("results/history/ 至少 2 轮全量评测，每轮按它当时的评测集版本用例齐、次数够", len(full) >= 2 and len(full) == len(runs),
          f"共 {len(runs)} 轮，全量 {len(full)} 轮：{[(r['run_id'], 'v' + r['evalset']['version']) for r in runs]}")
    check("正式报告的用例清单就是当前评测集的用例清单", official["case_ids"] == case_ids)
    for r in runs:
        md = RESULTS / "history" / f"{r['run_id']}.md"
        check(f"{r['run_id']}.md 由同一轮 JSON 渲染（逐字一致）", md.exists() and md.read_text(encoding="utf-8") == render_md(r))

    print("\n== 3. 不挑轮次 ==")
    rebuilt = build_official()
    check("正式报告 = history 最新一轮 + 各轮对照（代码重建结果与 eval-report.json 完全相同）", roundtrip(rebuilt) == official,
          f"正式 {official['run_id']}，history 最新 {runs[-1]['run_id'] if runs else None}")
    check("正式轮次是 history 里时间最晚的一轮，且各轮对照里只有它标「正式」", official["run_id"] == max(r["run_id"] for r in runs)
          and [h["run_id"] for h in official["history"] if h["official"]] == [official["run_id"]]
          and [h["run_id"] for h in official["history"]] == [r["run_id"] for r in runs])

    print("\n== 4. 防手改：按明细重判、重算 ==")
    official_runner = official["runner"]
    for r in runs:
        if r["runner"] == official_runner:  # 当前运行器采集原始事实：逐条用 judge() 从事实重判通过与否
            bad = [f"{x['case_id']}#{x['repeat']}" for x in r["records"] if {k: x.get(k) for k in JUDGED} != judge(x)]
            check(f"{r['run_id']}：每条明细的通过与否都能从原始事实用 judge() 重判出来（{len(r['records'])} 条）", not bad, f"不一致 {bad}")
        else:
            print(f"[NOTE] {r['run_id']} 由 {r['runner']} 采集，早于原始事实字段，只核对指标重算，不做逐条重判")
    for r in runs:
        again = compute({"records": r["records"], "repeats": r["repeats"], "case_ids": r["case_ids"]})
        check(f"{r['run_id']}：按逐次明细重算的指标、成本、耗时、逐场景汇总与 JSON 逐项相同", roundtrip(again) == r["summary"])
        rates = [m for m in r["summary"]["metrics"] if m["kind"] == "rate"]
        check(f"{r['run_id']}：比率指标 display 与分子分母一致、样本量 > 0", all(m["display"] == pct(m["num"], m["den"]) and m["den"] > 0 for m in rates),
              "；".join(f"{m['name']} {m['display']}" for m in rates))

    print("\n== 5. 三处同源 ==")
    md = (RESULTS / "eval-report.md").read_text(encoding="utf-8")
    check("results/eval-report.md 由正式 JSON 渲染（逐字一致）", md == render_md(official))
    readme = README.read_text(encoding="utf-8")
    m = re.search(re.escape(BEGIN) + ".*?" + re.escape(END), readme, re.S)
    check("README 成绩单段由正式 JSON 渲染（逐字一致）", bool(m) and m.group(0) == readme_block(official))
    shown = [x for x in [*official["summary"]["metrics"], official["summary"]["cost"], *official["summary"]["timing"]]]
    missing = [x["name"] for x in shown[:9] if x["display"].replace("|", "\\|") not in readme]
    check("README 里逐字出现成绩单的关键数字（检测、诊断、闭环、转人工、SOP、回滚、成本）", not missing, f"缺 {missing}")
    with tempfile.TemporaryDirectory(prefix="opsagent-scorecard-") as tmp:
        s = replace(load_settings(), data_dir=Path(tmp), db_path=Path(tmp) / "ops-agent.db", web_host="127.0.0.1", web_port=0)
        server = build_server(s)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urllib.request.urlopen(base + "/api/scorecard", timeout=10) as r:
                api = json.loads(r.read())
            check("演示台 GET /api/scorecard 与正式 JSON 的摘要逐项相同（指标、成本、耗时、逐场景、各轮对照）",
                  api == roundtrip(scorecard_payload(official)) and api["summary"] == official["summary"], f"轮次 {api.get('run_id')}")
            check("接口带虚构标注与模拟环境说明", api.get("disclaimer") == DISCLAIMER and api.get("environment_note") == ENV_NOTE)
            with urllib.request.urlopen(base + "/report", timeout=10) as r:
                page = r.read().decode("utf-8")
            check("成绩单页 /report 可打开，带全宽虚构横幅与页脚，加载 app.js", DISCLAIMER in page and 'class="banner"' in page
                  and "/static/app.js" in page and 'data-page="report"' in page)
        finally:
            server.shutdown()
            server.server_close()
    js = (ROOT / "src" / "opsagent" / "console" / "static" / "app.js").read_text(encoding="utf-8")
    body = js[js.index("async function report()"):js.index("// ---------- 三期")]
    check("前端成绩单只显示接口给的 display / sample / definition 字符串，不自己算数", "m.display" in body and "/api/scorecard" in body
          and not re.search(r"toFixed|Math\.|\.num\s*/|/\s*m\.den", body))

    print("\n== 6. 标注与口径 ==")
    check("评测报告带虚构标注与模拟环境说明", DISCLAIMER in md and ENV_NOTE in md)
    check("README 成绩单段带虚构标注与模拟环境说明", bool(m) and DISCLAIMER in m.group(0) and "模拟环境" in m.group(0))
    lacking = [x["name"] for x in shown if not (x.get("sample") and x.get("definition") and x.get("display"))]
    check("每个指标都有结果、样本量与口径", not lacking, f"缺 {lacking}")
    print()
    if _failures:
        print(f"成绩单同源自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("成绩单同源自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
