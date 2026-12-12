"""评测集（content/eval/evalset.json）：读取、冻结校验与留痕修订。

评测集只登记「跑哪些用例、每个用例对哪份标准答案、重复几次」，标准答案本身仍在场景文件与演示剧本里（单一正本）。
为防止「为迁就结果临时改题」，评测集记下每份标准答案源文件的 SHA-256（按 LF 换行归一后计算）和评测集自身定义
（用例清单、预期、次数、判定口径）的摘要 definition_digest，运行器开跑前逐个核对，并核对用例预期与场景 auto_fixable、
演示剧本 expect 一致：任何一处不符就拒绝运行。确有错题要改，只能走留痕流程：

    uv run python -m opsagent.eval.evalset freeze --version 1.1.0 --reason "S0x 标准答案某字段写错：……（依据：SOP-xx 第 n 步）"

freeze 会重算全部摘要、版本号必须变大、理由必填，并把（旧版本 → 新版本、理由、变更的文件、时间）追加到 errata；
旧的评测结果仍按它当时的评测集版本留在 results/history/ 里，不改写。
    uv run python -m opsagent.eval.evalset check      # 只核对，不改
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
EVALSET_PATH = ROOT / "content" / "eval" / "evalset.json"


class EvalSetError(RuntimeError):
    """评测集缺失、格式不对，或标准答案源文件与冻结摘要不符。"""


def digest(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def load(path: Path = EVALSET_PATH) -> dict[str, Any]:
    if not path.exists():
        raise EvalSetError(f"没有评测集文件：{path}")
    try:
        es = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise EvalSetError(f"评测集不是合法 JSON：{exc}") from None
    for k in ("evalset_id", "version", "repeats", "cases", "sources"):
        if k not in es:
            raise EvalSetError(f"评测集缺字段 {k}")
    ids = [c["case_id"] for c in es["cases"]]
    if len(ids) != len(set(ids)):
        raise EvalSetError("评测集里 case_id 有重复")
    return es


def definition_digest(es: dict[str, Any]) -> str:
    """评测集自身定义（用例清单、次数、判定口径）的摘要：改用例、改预期、改次数都要走 freeze 升版本。"""
    body = {k: es[k] for k in ("evalset_id", "version", "repeats", "judging", "cases")}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def mismatches(es: dict[str, Any], root: Path = ROOT) -> list[str]:
    """逐个核对标准答案源文件摘要、评测集自身定义摘要，以及用例预期与标准答案是否一致；返回不一致的说明（空 = 全部一致）。"""
    out = []
    for rel, want in es["sources"].items():
        p = root / rel
        if not p.exists():
            out.append(f"{rel}：文件不存在")
        elif digest(p) != want:
            out.append(f"{rel}：内容与评测集 v{es['version']} 冻结时不同")
    if es.get("definition_digest") != definition_digest(es):
        out.append(f"评测集 v{es['version']} 的用例、次数或判定口径与冻结时不同（definition_digest 不符）")
    demo = None
    for c in es["cases"]:
        if c["gold_file"] not in es["sources"]:
            out.append(f"{c['case_id']}：标准答案文件 {c['gold_file']} 没有登记摘要")
            continue
        sc_path = next((root / "content" / "scenarios").glob(f"{c['scenario']}-*.json"), None)
        if sc_path is None:
            out.append(f"{c['case_id']}：没有场景文件 {c['scenario']}")
            continue
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        if c["expect_direction"] != ("auto_fix" if sc["auto_fixable"] else "handoff"):
            out.append(f"{c['case_id']}：expect_direction={c['expect_direction']} 与场景 auto_fixable={sc['auto_fixable']} 不一致")
        if c["kind"] == "rollback_act":
            demo = demo or json.loads((root / c["gold_file"]).read_text(encoding="utf-8"))
            act = next((a for a in demo.get("acts", []) if a.get("scenario") == c["scenario"] and a.get("variant") == c.get("variant")), None)
            if act is None or act.get("expect") != c.get("expect_outcome"):
                out.append(f"{c['case_id']}：expect_outcome={c.get('expect_outcome')} 与演示剧本 {c['gold_file']} 的 expect 不一致")
    return out


def verify(es: dict[str, Any], root: Path = ROOT) -> None:
    bad = mismatches(es, root)
    if bad:
        raise EvalSetError("评测集与标准答案源文件不一致，拒绝运行（确有错题请走 freeze 留痕修订）：" + "；".join(bad))


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def freeze(version: str, reason: str, path: Path = EVALSET_PATH, root: Path = ROOT) -> dict[str, Any]:
    es = load(path)
    if not reason.strip():
        raise EvalSetError("修订评测集必须写理由")
    if _version_tuple(version) <= _version_tuple(es["version"]):
        raise EvalSetError(f"新版本 {version} 必须大于当前 {es['version']}")
    new = {rel: digest(root / rel) for rel in es["sources"]}
    changed = sorted(rel for rel in new if new[rel] != es["sources"][rel])
    if es.get("definition_digest") != definition_digest(es):
        changed.append("content/eval/evalset.json（用例、次数或判定口径）")
    es.setdefault("errata", []).append({"from": es["version"], "to": version, "reason": reason.strip(), "changed": changed,
                                        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    es["version"] = version
    es["sources"] = new
    es["frozen_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    es["definition_digest"] = definition_digest(es)
    path.write_text(json.dumps(es, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return es


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="评测集核对与留痕修订")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    f = sub.add_parser("freeze")
    f.add_argument("--version", required=True)
    f.add_argument("--reason", required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "check":
            es = load()
            bad = mismatches(es)
            print(f"评测集 {es['evalset_id']} v{es['version']}：{len(es['cases'])} 个用例 × {es['repeats']} 次；"
                  + ("标准答案源文件全部与冻结摘要一致" if not bad else "不一致：" + "；".join(bad)))
            return 1 if bad else 0
        es = freeze(args.version, args.reason)
        print(f"已修订为 v{es['version']}，变更文件 {es['errata'][-1]['changed']}")
        return 0
    except EvalSetError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
