"""SOP 知识类工具：只读，供 Agent 内部检索，没有面向最终用户的问答入口。

纯本地词法检索（BM25，中文字/双字 + 英文词），零外部服务；实现见 opsagent.store.sop_index。
分数只用于排序，不是概率，不同查询之间不可比较。
"""

from typing import Annotated

from pydantic import Field

from opsagent.config import load_settings
from opsagent.mcp_server.models import SopDocData, SopHit, SopSearchData, ToolResult
from opsagent.mcp_server.registry import mcp_tool
from opsagent.store import sop_index


@mcp_tool(title="SOP 检索", phase="二期（本地词法检索）")
def sop_search(
    query: Annotated[str, Field(min_length=1, description="检索语句，如 磁盘使用率 98% 日志未轮转")],
    top_k: Annotated[int, Field(ge=1, le=20, description="返回片段数")] = 5,
) -> ToolResult[SopSearchData]:
    """在 SOP 手册里做本地词法（BM25）检索，返回最相关的片段。

    输入：query 检索语句；top_k 返回片段数，默认 5。
    输出：data.hits 为片段数组（按分数降序），每项 doc_id（如 SOP-01）、title（篇名）、section（所在章节）、
    snippet（片段原文）、score（BM25 分数，只用于排序，不同查询间不可比较）。没有任何词命中时 hits 为空数组。
    """
    settings = load_settings()
    try:
        index = sop_index.load_or_build(settings.sop_dir, settings.data_dir / "sop_index.json")
    except sop_index.SopError as exc:
        return ToolResult[SopSearchData](status="error", tool="sop_search", data=None, message=str(exc))
    hits = [
        SopHit(doc_id=h["doc_id"], title=h["title"], section=h["section"], snippet=h["text"], score=h["score"])
        for h in sop_index.search(index, query, top_k)
    ]
    message = "" if hits else "没有 SOP 片段命中该查询，请换用故障现象、报错原文或指标名重试。"
    return ToolResult[SopSearchData](status="ok", tool="sop_search", data=SopSearchData(hits=hits), message=message)


@mcp_tool(title="SOP 全文", phase="二期")
def sop_get_doc(
    doc_id: Annotated[str, Field(min_length=1, description="SOP 篇目 id，SOP-01 至 SOP-14")],
) -> ToolResult[SopDocData]:
    """按篇目 id 取 SOP 全文。

    输入：doc_id 篇目 id（SOP-01 至 SOP-14）。
    输出：data 含 doc_id、title、version、content（Markdown 全文，含 front matter）。
    doc_id 不存在时 status=error，message 写明原因与可用范围，data 为 null。
    """
    settings = load_settings()
    try:
        doc = sop_index.get_doc(settings.sop_dir, doc_id.strip())
    except sop_index.SopError as exc:
        return ToolResult[SopDocData](status="error", tool="sop_get_doc", data=None, message=str(exc))
    return ToolResult[SopDocData](
        status="ok",
        tool="sop_get_doc",
        data=SopDocData(doc_id=doc.doc_id, title=doc.title, version=doc.version, content=doc.content),
    )
