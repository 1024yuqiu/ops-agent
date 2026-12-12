"""诊断 Agent 的数据结构与取证上下文。

- Call：一次工具调用（含全部重试），结果原样保留，证据从这里按路径取值。
- Evidence：证据链的一环。values 里每项是「工具返回结果里的路径 + 当时取到的值」，
  事后拿审计表里同一次调用的 tool_result_json 按路径重放，就能逐条核对证据确实来自工具返回。
- Check：SOP 排查步骤的一项判定（pass / fail / unknown），挂着支撑它的证据编号。
- Hyp：一个根因假设（对应一篇 SOP 的一条判定分支）的取证结果。
- Ctx：取证上下文。只经 ToolClient（MCP）取数；同参数调用复用结果；连续失败计数，满 3 次中止（SOP-14）。

本模块不读节点状态文件、不读场景文件、不调用任何模型。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from opsagent.agent.mcp_client import ToolClient, ToolTransportError

MAX_ATTEMPTS = 3  # 单次调用最多尝试次数（仅传输层异常重试）
MAX_FAIL_STREAK = 3  # 传输层连续失败上限，达到即中止诊断（SOP-14：诊断工具连续 3 次调用失败）

KINDS = {"node_list": "probe", "metrics_query": "metric", "logs_query": "log", "config_get": "config",
         "sop_search": "sop", "sop_get_doc": "sop"}


def parse_ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def minutes_between(a: str, b: str) -> float:
    return (parse_ts(b) - parse_ts(a)).total_seconds() / 60


def resolve(obj: Any, path: list[Any]) -> Any:
    """按路径取值：字符串是字典键，整数是列表下标。取不到抛 LookupError。"""
    cur = obj
    for seg in path:
        if isinstance(seg, int):
            if not isinstance(cur, list) or not -len(cur) <= seg < len(cur):
                raise LookupError(f"路径 {path} 在 {seg} 处越界")
            cur = cur[seg]
        else:
            if not isinstance(cur, dict) or seg not in cur:
                raise LookupError(f"路径 {path} 在 {seg!r} 处不存在")
            cur = cur[seg]
    return cur


class DiagnosisAborted(RuntimeError):
    """工具连续失败达到上限，中止诊断。"""


@dataclass
class Call:
    call_id: int
    tool: str
    args: dict[str, Any]
    status: str  # ok / error / rejected / not_implemented
    result: dict[str, Any] | None
    message: str
    attempts: int
    duration_ms: int
    audit_ids: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and isinstance(self.result, dict) and self.result.get("data") is not None

    @property
    def data(self) -> dict[str, Any]:
        return (self.result or {}).get("data") or {}

    def points(self) -> list[tuple[int, str, float]]:
        return [(i, p["ts"], p["value"]) for i, p in enumerate(self.data.get("points", []))]

    def lines(self) -> list[tuple[int, dict[str, Any]]]:
        return list(enumerate(self.data.get("lines", [])))

    def brief(self) -> dict[str, Any]:
        return {"call_id": self.call_id, "tool": self.tool, "args": self.args, "status": self.status,
                "message": self.message, "attempts": self.attempts, "duration_ms": self.duration_ms,
                "audit_ids": self.audit_ids}


@dataclass
class Evidence:
    id: str
    kind: str  # probe / metric / log / config / sop
    tool: str
    call_id: int
    audit_id: int | None
    node_id: str | None
    args: dict[str, Any]
    values: list[dict[str, Any]]  # [{"path": [...], "value": v, "op": "eq" | "contains"}]
    excerpt: str
    step: str  # 对应的 SOP 排查步骤，如 "SOP-01 排查步骤 1"
    stance: str  # supports（支持结论）/ refutes（排除某方向）/ context（背景）

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "tool": self.tool, "call_id": self.call_id, "audit_id": self.audit_id,
                "node_id": self.node_id, "args": self.args, "values": self.values, "excerpt": self.excerpt,
                "step": self.step, "stance": self.stance}


@dataclass
class Check:
    sop: str
    section: str
    step: int | None
    step_text: str  # SOP 原文里该步的首句
    result: str  # pass / fail / unknown
    detail: str
    evidence: list[str]

    def to_json(self) -> dict[str, Any]:
        return {"sop": self.sop, "section": self.section, "step": self.step, "step_text": self.step_text,
                "result": self.result, "detail": self.detail, "evidence": self.evidence}


@dataclass
class Symptom:
    """node_list 里某台节点的一条探针原因（按探针原文格式解析出规则名与对象）。"""

    code: str
    subject: str | None
    detail: str
    fields: dict[str, str]
    evidence: str  # 指向 node_list 返回的证据编号


@dataclass
class SopDoc:
    doc_id: str
    title: str
    content: str
    sections: dict[str, str]
    steps: dict[int, str]
    call: Call

    def step_text(self, n: int | None, section: str = "排查步骤") -> str:
        if n is None:
            body = self.sections.get(section, "")
            return body.strip().splitlines()[0][:120] if body.strip() else ""
        text = self.steps.get(n, "")
        head = text.split("。", 1)[0]
        return (head + "。") if head and "。" in text else head


def parse_sop(doc_id: str, title: str, content: str, call: Call) -> SopDoc:
    sections: dict[str, str] = {}
    for m in re.finditer(r"^## (.+?)\s*$(.*?)(?=^## |\Z)", content, flags=re.M | re.S):
        sections[m.group(1).strip()] = m.group(2)
    steps: dict[int, str] = {}
    for m in re.finditer(r"^(\d+)\. (.+)$", sections.get("排查步骤", ""), flags=re.M):
        steps[int(m.group(1))] = m.group(2).strip()
    return SopDoc(doc_id, title, content, sections, steps, call)


@dataclass
class Hyp:
    """一个根因假设的取证结果。status：confirmed / ruled_out / inconclusive / not_reproduced（症状未复现）。"""

    key: str
    name: str
    sop: str
    fault_type: str
    subject: str | None
    explains: set[str]
    status: str = "inconclusive"
    checks: list[Check] = field(default_factory=list)
    root_cause: str | None = None
    excluded: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unverifiable: list[str] = field(default_factory=list)
    direction: str | None = None  # auto_fix / handoff
    handoff_trigger: str | None = None
    disposition_sop: str | None = None
    disposition_sections: list[str] = field(default_factory=list)
    disposition_summary: str = ""
    preconditions: list[str] = field(default_factory=list)
    suggested_actions: list[str] = field(default_factory=list)
    refs: list[tuple[str, list[str], str]] = field(default_factory=list)  # (doc_id, 章节, 用途)
    note: str = ""  # 状态说明（排除/未复现/证据不足的原因）
    facts: dict[str, Any] = field(default_factory=dict)  # 三期：确认可自动修时，方案生成要用的取证结果（服务、文件、设计值等），只记录不参与判定

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "name": self.name, "sop": self.sop, "fault_type": self.fault_type, "subject": self.subject,
                "status": self.status, "note": self.note, "explains": sorted(self.explains),
                "root_cause": self.root_cause, "checks": [c.to_json() for c in self.checks],
                "excluded": self.excluded, "missing": self.missing, "unverifiable": self.unverifiable,
                "direction": self.direction, "handoff_trigger": self.handoff_trigger, "facts": self.facts}


class Ctx:
    """取证上下文：一台节点、一次诊断。"""

    def __init__(self, client: ToolClient, node_id: str, recorder: Callable[[Call, int, dict[str, Any], str, int], int | None]):
        self.client = client
        self.node_id = node_id
        self.recorder = recorder  # (call, attempt, result, status, duration_ms) -> audit_id
        self.calls: list[Call] = []
        self.evidence: list[Evidence] = []
        self.symptoms: list[Symptom] = []
        self.node_status: str | None = None
        self.error_lines: list[dict[str, Any]] = []
        self._memo: dict[str, Call] = {}
        self._ev_index: dict[str, str] = {}
        self._docs: dict[str, SopDoc] = {}
        self._fail_streak = 0
        self.aborted: str | None = None
        self.internal_error: str | None = None

    # ----- 工具调用 -----

    async def call(self, tool: str, **args: Any) -> Call:
        args = {k: v for k, v in args.items() if v is not None}
        key = tool + json.dumps(args, sort_keys=True, ensure_ascii=False)
        if key in self._memo:
            return self._memo[key]
        call = Call(len(self.calls) + 1, tool, args, "error", None, "", 0, 0)
        self.calls.append(call)
        started = time.perf_counter()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            t0 = time.perf_counter()
            transport = False
            try:
                result = await self.client.call(tool, args)
                status = str(result.get("status", "error"))
                message = str(result.get("message", ""))
            except ToolTransportError as exc:
                result, status, message, transport = {"error": str(exc)}, "error", f"传输失败：{exc}", True
            ms = int((time.perf_counter() - t0) * 1000)
            call.attempts, call.status, call.message = attempt, status, message
            call.result = result if not transport else None
            audit_id = self.recorder(call, attempt, result, status, ms)
            if audit_id is not None:
                call.audit_ids.append(audit_id)
            if status == "ok":
                self._fail_streak = 0
                break
            if not transport:
                break  # 工具明确返回的错误（对象不存在、参数不合等）是确定的答复：不重试，也不计入连续失败
            self._fail_streak += 1
            if self._fail_streak >= MAX_FAIL_STREAK:
                call.duration_ms = int((time.perf_counter() - started) * 1000)
                self.aborted = f"工具连续 {self._fail_streak} 次调用失败（最后一次：{tool}，{message}）"
                raise DiagnosisAborted(self.aborted)
        call.duration_ms = int((time.perf_counter() - started) * 1000)
        if call.result is not None:  # 成功与确定性错误都复用，传输失败不复用
            self._memo[key] = call
        return call

    async def metrics(self, metric: str, window: int, scope: str | None = None) -> Call:
        return await self.call("metrics_query", node_id=self.node_id, metric=metric, window_minutes=window, scope=scope)

    async def logs(self, keyword: str | None, window: int, limit: int = 200) -> Call:
        return await self.call("logs_query", node_id=self.node_id, keyword=keyword, window_minutes=window, limit=limit)

    async def config(self, key: str) -> Call:
        return await self.call("config_get", node_id=self.node_id, key=key)

    async def sop(self, doc_id: str) -> SopDoc | None:
        if doc_id in self._docs:
            return self._docs[doc_id]
        c = await self.call("sop_get_doc", doc_id=doc_id)
        if not c.ok:
            return None
        doc = parse_sop(doc_id, c.data.get("title", doc_id), c.data.get("content", ""), c)
        self._docs[doc_id] = doc
        return doc

    @property
    def docs(self) -> dict[str, SopDoc]:
        return self._docs

    # ----- 证据 -----

    def ev(self, call: Call, paths: list[list[Any]], excerpt: str, step: str, stance: str = "supports",
           contains: dict[int, str] | None = None) -> str:
        """登记一条证据。paths 是工具返回里的取值路径；contains 指定某些路径按「包含子串」核对（node_list 的 message、SOP 正文）。"""
        contains = contains or {}
        values = []
        for i, p in enumerate(paths):
            actual = resolve(call.result, p)
            if i in contains:
                if contains[i] not in str(actual):
                    raise LookupError(f"证据子串不在工具返回里：{contains[i]!r}")
                values.append({"path": p, "value": contains[i], "op": "contains"})
            else:
                values.append({"path": p, "value": actual, "op": "eq"})
        sig = json.dumps([call.call_id, values, step], ensure_ascii=False, sort_keys=True)
        if sig in self._ev_index:
            return self._ev_index[sig]
        eid = f"E{len(self.evidence) + 1}"
        self.evidence.append(Evidence(eid, KINDS.get(call.tool, "other"), call.tool, call.call_id,
                                      call.audit_ids[-1] if call.audit_ids else None,
                                      call.args.get("node_id"), call.args, values, excerpt, step, stance))
        self._ev_index[sig] = eid
        return eid

    def ev_line(self, call: Call, idx: int, step: str, stance: str = "supports", prefix: str = "") -> str:
        line = call.data["lines"][idx]
        return self.ev(call, [["data", "lines", idx, "message"], ["data", "lines", idx, "ts"]],
                       f"{prefix}{line['ts']} [{line['source']}] {line['message']}", step, stance)

    def ev_config(self, call: Call, step: str, stance: str = "supports") -> str:
        d = call.data
        return self.ev(call, [["data", "value"]], f"{d.get('key')} = {json.dumps(d.get('value'), ensure_ascii=False)}"
                       f"（来源 {d.get('source')}）", step, stance)

    # ----- 节点症状 -----

    def subjects(self, code: str) -> list[str]:
        return [s.subject for s in self.symptoms if s.code == code and s.subject]

    def symptom(self, code: str, subject: str | None = None) -> Symptom | None:
        for s in self.symptoms:
            if s.code == code and (subject is None or s.subject == subject):
                return s
        return None

    def check(self, hyp: Hyp, step: int | None, result: str, detail: str, evidence: list[str],
              sop: str | None = None, section: str = "排查步骤") -> Check:
        sop = sop or hyp.sop
        doc = self._docs.get(sop)
        text = doc.step_text(step, section) if doc else ""
        c = Check(sop, section, step, text, result, detail, [e for e in evidence if e])
        hyp.checks.append(c)
        return c
