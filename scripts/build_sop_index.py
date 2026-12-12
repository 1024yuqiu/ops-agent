"""一键重建 SOP 本地检索索引（运行期产物，写到 <data_dir>/sop_index.json，已在 gitignore 的 var/ 下）。

    uv run python scripts/build_sop_index.py

SOP 源文件不变时重复执行得到逐字节相同的索引。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.config import load_settings  # noqa: E402
from opsagent.store import sop_index  # noqa: E402


def main() -> int:
    settings = load_settings()
    out = settings.data_dir / "sop_index.json"
    try:
        index = sop_index.build_index(settings.sop_dir)
    except sop_index.SopError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    sop_index.write_index(index, out)
    docs = len({c["doc_id"] for c in index["chunks"]})
    print(f"已重建 SOP 索引：{docs} 篇、{len(index['chunks'])} 块、{len(index['df'])} 个词项 → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
