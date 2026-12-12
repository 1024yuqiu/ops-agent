"""SOP 本地词法检索：按章节切块 + BM25 打分，纯标准库，零外部服务、零模型下载。

- 切块：每篇 SOP 按二级标题（## 适用症状 / 排查步骤 / 处置命令 / 风险提示 / 回滚方法）切；
  某章超过 CHUNK_MAX_CHARS 时按行（列表项、表格行、段落）再切，每块带 doc_id、篇名、章节标题。
- 分词：中文按相邻双字（bigram，单字成段时取单字），英文/数字按词（字母数字串，转小写）；
  `log.rotate.enabled`、`oa-web.log` 这类标识符按非字母数字切成词。
- 打分：BM25（k1=1.5, b=0.75）。分数只用于排序，不是概率，也不能跨查询比较。
- 索引：JSON 文件，默认 `<data_dir>/sop_index.json`（运行期产物，随 var/ 进 gitignore）；
  文件里记录 SOP 源文件摘要，源文件变了或索引缺失时自动重建，也可用 scripts/build_sop_index.py 一键重建。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

INDEX_VERSION = 1
TOKENIZER = "cjk-bigram/latin-word"
CHUNK_MAX_CHARS = 600
BM25_K1 = 1.5
BM25_B = 0.75

_SOP_FILE = re.compile(r"^SOP-(\d{2})-.+\.md$")
_H1 = re.compile(r"^# +(.+?)\s*$")
_H2 = re.compile(r"^## +(.+?)\s*$")
_LATIN = re.compile(r"[a-z0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


class SopError(Exception):
    """SOP 检索层错误（篇目不存在、语料缺失等）。"""


@dataclass(frozen=True)
class SopDoc:
    doc_id: str
    title: str
    version: str
    content: str


def tokenize(text: str) -> list[str]:
    """中英文混合分词。中文：连续汉字段取相邻双字（只有一个字的段取该字）；英文数字：小写词。"""
    text = text.lower()
    tokens: list[str] = _LATIN.findall(text)
    for run in _CJK.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


# ---------- 读取语料 ----------


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    """解析单行「键: 值」front matter，返回 (字段, 正文)。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return meta, "\n".join(lines[i + 1 :])
        key, sep, value = lines[i].partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    return {}, text


def sop_files(sop_dir: Path) -> list[Path]:
    """SOP-NN-*.md，按编号排序；下划线开头的模板不算。"""
    files = [p for p in sop_dir.glob("SOP-*.md") if _SOP_FILE.match(p.name)]
    return sorted(files, key=lambda p: p.name)


def load_docs(sop_dir: Path) -> dict[str, SopDoc]:
    docs: dict[str, SopDoc] = {}
    for path in sop_files(sop_dir):
        text = path.read_text(encoding="utf-8")
        meta, _ = _front_matter(text)
        doc_id = meta.get("doc_id", "")
        if not doc_id:
            raise SopError(f"{path.name} 缺少 doc_id")
        docs[doc_id] = SopDoc(doc_id=doc_id, title=meta.get("title", doc_id), version=meta.get("version", ""), content=text)
    if not docs:
        raise SopError(f"{sop_dir} 下没有 SOP 文档")
    return docs


def _digest(sop_dir: Path) -> str:
    h = hashlib.sha256()
    h.update(f"{INDEX_VERSION}|{TOKENIZER}|{CHUNK_MAX_CHARS}".encode())
    for path in sop_files(sop_dir):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    return h.hexdigest()


# ---------- 切块 ----------


def _split_long(lines: list[str]) -> list[str]:
    """把一章的行按 CHUNK_MAX_CHARS 合并成若干块。"""
    pieces: list[str] = []
    buf: list[str] = []
    size = 0
    for line in lines:
        if buf and size + len(line) > CHUNK_MAX_CHARS:
            pieces.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        pieces.append("\n".join(buf))
    return pieces


def chunk_doc(doc: SopDoc) -> list[dict]:
    """一篇 SOP → 块列表。块文本不含 front matter，保留正文原样。"""
    _, body = _front_matter(doc.content)
    sections: list[tuple[str, list[str]]] = []
    current: tuple[str, list[str]] | None = None
    for line in body.splitlines():
        if _H1.match(line):
            continue
        m = _H2.match(line)
        if m:
            current = (m.group(1), [])
            sections.append(current)
        elif current is not None and line.strip() and not line.lstrip().startswith("<!--"):
            current[1].append(line)
    chunks: list[dict] = []
    for section, lines in sections:
        text = "\n".join(lines)
        pieces = [text] if len(text) <= CHUNK_MAX_CHARS else _split_long(lines)
        for n, piece in enumerate(pieces, 1):
            if piece.strip():
                chunks.append({"doc_id": doc.doc_id, "title": doc.title, "section": section, "part": n, "text": piece})
    return chunks


# ---------- 构建与检索 ----------


def build_index(sop_dir: Path) -> dict:
    docs = load_docs(sop_dir)
    chunks: list[dict] = []
    for doc in docs.values():
        chunks.extend(chunk_doc(doc))
    df: Counter[str] = Counter()
    for i, c in enumerate(chunks):
        # 篇名与章节标题也参与检索（它们是块的上下文）
        tokens = tokenize(f"{c['title']} {c['section']} {c['text']}")
        c["id"] = i
        c["tf"] = dict(Counter(tokens))
        c["len"] = len(tokens)
        df.update(c["tf"].keys())
    avgdl = sum(c["len"] for c in chunks) / len(chunks)
    return {
        "version": INDEX_VERSION,
        "tokenizer": TOKENIZER,
        "digest": _digest(sop_dir),
        "avgdl": avgdl,
        "df": dict(df),
        "chunks": chunks,
    }


def write_index(index: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def load_or_build(sop_dir: Path, index_path: Path) -> dict:
    """读索引；缺失、损坏或与 SOP 源文件摘要不一致时重建并写回（写不了就只用内存版）。"""
    digest = _digest(sop_dir)
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        if index.get("digest") == digest and index.get("version") == INDEX_VERSION:
            return index
    except (OSError, ValueError):
        pass
    index = build_index(sop_dir)
    try:
        write_index(index, index_path)
    except OSError:
        pass
    return index


def search(index: dict, query: str, top_k: int = 5) -> list[dict]:
    """BM25 检索，返回按分数降序的块（含 score）；没有任何词命中时返回空列表。"""
    q_terms = set(tokenize(query))
    chunks = index["chunks"]
    n = len(chunks)
    avgdl = index["avgdl"]
    df = index["df"]
    scored: list[tuple[float, int]] = []
    for c in chunks:
        tf = c["tf"]
        score = 0.0
        for t in q_terms:
            f = tf.get(t)
            if not f:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * f * (BM25_K1 + 1) / (f + BM25_K1 * (1 - BM25_B + BM25_B * c["len"] / avgdl))
        if score > 0:
            scored.append((score, c["id"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for score, cid in scored[:top_k]:
        c = chunks[cid]
        out.append({k: c[k] for k in ("doc_id", "title", "section", "part", "text")} | {"score": round(score, 4)})
    return out


def get_doc(sop_dir: Path, doc_id: str) -> SopDoc:
    docs = load_docs(sop_dir)
    if doc_id not in docs:
        raise SopError(f"SOP 篇目不存在：{doc_id!r}；可用篇目 {sorted(docs)[0]} 至 {sorted(docs)[-1]}（共 {len(docs)} 篇）")
    return docs[doc_id]
