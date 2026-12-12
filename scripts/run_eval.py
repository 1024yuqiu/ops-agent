"""评测运行（四期）：以 12 个故障场景 + 回滚幕为底的评测集（content/eval/evalset.json）全量真跑。

    uv run python scripts/run_eval.py                     # 全量一轮：13 个用例 × 评测集规定次数（3），约 3–4 分钟
    uv run python scripts/run_eval.py --cases S01,S06     # 试跑部分用例：结果只落 results/tmp/，不进成绩单
    uv run python scripts/run_eval.py --publish-only      # 不跑，只按 results/history/ 重建正式报告与 README 成绩单段

全量一轮的结果写 results/history/<run_id>.json 与 .md（每轮都留，不删不改），然后按「history 里最新一轮」重建
results/eval-report.json / .md 与 README 成绩单段（正式口径由代码取最后一轮，不手选）。
开跑前核对评测集与标准答案源文件摘要，不一致直接拒绝运行（确有错题走 python -m opsagent.eval.evalset freeze 留痕修订）。
全程在临时目录里跑，不碰仓库 var/；不联网、不调用模型。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from opsagent.eval import evalset as es_mod
from opsagent.eval.report import RESULTS, build_run, publish, render_md, write_json
from opsagent.eval.runner import run_round


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="ops-agent 评测运行")
    ap.add_argument("--repeats", type=int, help="每个用例跑几次（默认取评测集规定次数；少于规定次数只算试跑）")
    ap.add_argument("--cases", help="只跑这些用例（逗号分隔）；试跑，不进成绩单")
    ap.add_argument("--publish-only", action="store_true", help="不跑评测，只按 results/history/ 重建正式报告与 README 成绩单段")
    args = ap.parse_args()
    if args.publish_only:
        off = publish()
        print(f"已按 history 最新一轮 {off['run_id']} 重建 results/eval-report.json / .md 与 README 成绩单段（历史 {len(off['history'])} 轮）")
        return 0
    try:
        evalset = es_mod.load()
        es_mod.verify(evalset)
    except es_mod.EvalSetError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    repeats = args.repeats or evalset["repeats"]
    case_ids = [c.strip() for c in args.cases.split(",")] if args.cases else None
    unknown = sorted(set(case_ids or []) - {c["case_id"] for c in evalset["cases"]})
    if unknown:
        print(f"错误：评测集里没有用例 {unknown}", file=sys.stderr)
        return 2
    official = case_ids is None and repeats >= evalset["repeats"]
    run_id = "EVAL-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    print(f"评测 {run_id}：评测集 v{evalset['version']}，{len(case_ids or evalset['cases'])} 个用例 × {repeats} 次"
          f"（{'全量，进成绩单' if official else '试跑，不进成绩单'}）", flush=True)
    run = run_round(evalset, repeats, case_ids, progress=lambda m: print(m, flush=True))
    rep = build_run(run, evalset, run_id)
    folder = RESULTS / ("history" if official else "tmp")
    write_json(folder / f"{run_id}.json", rep)
    (folder / f"{run_id}.md").write_text(render_md(rep), encoding="utf-8", newline="\n")
    print(f"\n明细：{folder / (run_id + '.json')}")
    for m in [*rep["summary"]["metrics"], rep["summary"]["cost"], *rep["summary"]["timing"]]:
        print(f"  {m['name']}：{m['display']}")
    if official:
        off = publish()
        print(f"\n正式口径已更新为 {off['run_id']}（历史 {len(off['history'])} 轮）：results/eval-report.md、README 成绩单段")
    if rep["summary"]["errors"]:
        print(f"运行异常（已按失败计入）：{rep['summary']['errors']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
