"""SOP 检索自检：索引可重复构建、12 个场景症状描述检索对照、sop_get_doc 正误例、MCP 工具返回形状。

    uv run python scripts/sop_selfcheck.py

索引与数据目录全部放临时目录，不碰仓库 var/，可重复执行。分数只用于排序，不做阈值断言。
场景里没有单独的「症状」字段，query 取两种来源：
- root_cause：场景根因描述（含可观察到的现象，信息最全）
- title：场景标题（最短、最像人工报修的一句话）
对照口径：top-1 篇目 ∈ 场景 sop_refs 算对齐；对不齐的只打印，不改场景数据；
断言的是回归下限（每个场景 top-3 内必含 sop_refs 之一；root_cause 的 top-1 对齐数不低于 10/12）。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_TMP = tempfile.TemporaryDirectory(prefix="sop-selfcheck-")
os.environ["OPSAGENT_DATA_DIR"] = _TMP.name  # 必须先于 load_settings() 调用
os.environ.pop("OPSAGENT_SOP_DIR", None)

from opsagent.config import load_settings  # noqa: E402
from opsagent.mcp_server.tools.knowledge import sop_get_doc, sop_search  # noqa: E402
from opsagent.store import sop_index  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'通过' if ok else '失败'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


def load_scenarios() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((ROOT / "content" / "scenarios").glob("S*.json"))]


def main() -> int:
    settings = load_settings()
    sop_dir = settings.sop_dir
    index_path = settings.data_dir / "sop_index.json"

    print("== 1. 索引构建 ==")
    a = sop_index.build_index(sop_dir)
    b = sop_index.build_index(sop_dir)
    check("重复构建结果一致", json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True))
    docs = sorted({c["doc_id"] for c in a["chunks"]})
    check("14 篇 SOP 全部入索引", docs == [f"SOP-{i:02d}" for i in range(1, 15)], str(docs))
    check("模板（_TEMPLATE.md）不入索引", all(not c["doc_id"].startswith("SOP-XX") for c in a["chunks"]))
    check("每块都带 doc_id、篇名、章节标题", all(c["doc_id"] and c["title"] and c["section"] for c in a["chunks"]))
    sections = {c["section"] for c in a["chunks"]}
    check("章节标题恰为模板五章", sections == {"适用症状", "排查步骤", "处置命令", "风险提示", "回滚方法"}, str(sections))
    check("块不超长（单块 ≤ 600 字 + 一行）", all(len(c["text"]) <= sop_index.CHUNK_MAX_CHARS + 400 for c in a["chunks"]))
    check("首次检索前索引文件尚不存在", not index_path.exists())
    res = sop_search("磁盘使用率 98% 日志未轮转", 3)
    check("首次检索自动建索引并落盘", index_path.exists() and res.status == "ok")
    first = index_path.read_bytes()
    sop_search("端口被占用", 3)
    check("索引文件在 SOP 不变时不被改写", index_path.read_bytes() == first)
    index_path.write_text("{ 损坏", encoding="utf-8")
    res = sop_search("磁盘使用率 98% 日志未轮转", 3)
    check("索引损坏时自动重建", res.status == "ok" and index_path.read_bytes() == first)

    print("\n== 2. 分词 ==")
    t = sop_index.tokenize("磁盘 98% log.rotate.enabled=false")
    check("中文按双字、英文按词", {"磁盘", "98", "log", "rotate", "enabled", "false"} <= set(t), str(t))
    check("单个汉字成段时保留单字", sorted(sop_index.tokenize("a 盘 b")) == ["a", "b", "盘"])
    check("英文大小写不敏感", sop_index.tokenize("OOM Out") == ["oom", "out"])

    print("\n== 3. 12 个场景症状描述检索对照 ==")
    scenarios = load_scenarios()
    check("场景共 12 个", len(scenarios) == 12, str(len(scenarios)))
    index = sop_index.build_index(sop_dir)
    summary: dict[str, int] = {}
    in_top3 = True  # 只在循环外初始化：两轮之间不许重置
    for src in ("root_cause", "title"):
        print(f"\n  query 来源 = {src}")
        print("  | 场景 | sop_refs | top-1 篇名 | top-1 章节 | 对齐 | refs 最高名次 |")
        print("  |---|---|---|---|---|---|")
        aligned = 0
        for sc in scenarios:
            hits = sop_index.search(index, sc[src], 10)
            top = hits[0] if hits else None
            ok = bool(top) and top["doc_id"] in sc["sop_refs"]
            aligned += ok
            ranks = [i for i, h in enumerate(hits, 1) if h["doc_id"] in sc["sop_refs"]]
            best = ranks[0] if ranks else None
            if src == "root_cause" and not (best and best <= 3):
                in_top3 = False
            label = f"{top['doc_id']} {top['title']}" if top else "（无命中）"
            sec = top["section"] if top else "-"
            print(f"  | {sc['scenario_id']} | {','.join(sc['sop_refs'])} | {label} | {sec} | {'是' if ok else '否'} | {best} |")
        summary[src] = aligned
        print(f"  top-1 对齐 {aligned}/12")
    check("root_cause 查询：每个场景 top-3 内含 sop_refs 之一", in_top3)
    check("root_cause 查询：top-1 对齐 ≥ 10/12", summary["root_cause"] >= 10, str(summary["root_cause"]))
    check("title 查询：top-1 对齐 ≥ 8/12", summary["title"] >= 8, str(summary["title"]))

    print("\n== 4. sop_search（MCP 工具函数）==")
    res = sop_search("磁盘使用率 98% 日志未轮转", 3)
    hits = res.data.hits if res.data else []
    check("返回 status=ok、tool 名正确", res.status == "ok" and res.tool == "sop_search")
    check("返回 top_k 条，分数降序", len(hits) == 3 and all(hits[i].score >= hits[i + 1].score for i in range(2)))
    check("每条含篇名/章节/片段/分数", all(h.doc_id and h.title and h.section and h.snippet and h.score > 0 for h in hits))
    check("磁盘日志症状 top-1 是 SOP-01", bool(hits) and hits[0].doc_id == "SOP-01", str(hits[0].doc_id if hits else ""))
    check("top_k=1 只返回 1 条", len(sop_search("证书过期", 1).data.hits) == 1)
    check("证书类查询 top-1 是 SOP-11", sop_search("证书已过期 certificate has expired", 1).data.hits[0].doc_id == "SOP-11")
    none = sop_search("zzzqqq", 5)
    check("无任何词命中时 status=ok 且 hits 为空并有提示", none.status == "ok" and none.data.hits == [] and bool(none.message))

    print("\n== 5. sop_get_doc 正误例 ==")
    for i in range(1, 15):
        r = sop_get_doc(f"SOP-{i:02d}")
        path = next(sop_dir.glob(f"SOP-{i:02d}-*.md"))
        full = path.read_text(encoding="utf-8")
        if not (r.status == "ok" and r.data and r.data.content == full and r.data.doc_id == f"SOP-{i:02d}"
                and r.data.title and r.data.version):
            check(f"SOP-{i:02d} 全文与源文件一致", False)
            break
    else:
        check("SOP-01..14 全文与源文件逐字一致，含 title、version", True)
    for bad in ("SOP-00", "SOP-15", "SOP-1", "sop-01x", "../etc/passwd", "S01", "SOP-XX"):
        r = sop_get_doc(bad)
        check(f"非法 doc_id {bad!r} 返回 error 且 data 为空", r.status == "error" and r.data is None and "不存在" in r.message, r.message)
    check("doc_id 前后空白容忍", sop_get_doc(" SOP-03 ").status == "ok")

    print()
    if FAILED:
        print(f"SOP 检索自检：{len(FAILED)} 项失败：{FAILED}")
        return 1
    print("SOP 检索自检：全部通过")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _TMP.cleanup()
    sys.exit(code)
