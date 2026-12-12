"""诊断 Agent（二期第 3 单）：对一个事故（或「节点 + 告警规则」）跑确定性诊断，输出根因 + 证据链并落库。

流程（顺序写死，不用模型临场决定）：
    1. 接单：读事故（节点、规则、告警时间）；事故 open → diagnosing，写审计
    2. 现场：node_list 取该节点此刻的全部探针原因（解析成症状：规则名 + 对象）
    3. 报错原文：logs_query 取近 1 小时 ERROR/WARN 行
    4. 检索：sop_search，query = 告警原文 + 报错原文 + 指标名（第 2 单实测的召回要点）
    5. 定候选：告警规则 → 候选假设（playbooks.RULE_HYPS）；检索命中的篇目补充候选
    6. 取证：逐个候选按 SOP 排查步骤调工具取证（playbooks），得出 confirmed / ruled_out / inconclusive / not_reproduced
    7. 关联：节点上其余未被已确认根因解释的症状，也按其规则取证；两个以上互不解释的根因同时成立 → 多故障并发
    8. 结论：confirmed → 根因 + 处置方向（SOP 处置章节或 SOP-14 转人工）；否则「证据不足、无法定根因」并列明缺什么，
       节点健康且告警现象全部未复现 → 「未见异常」。不猜。
    9. 落库：每次工具调用写 audit_log(tool_call)，结论写 audit_log(diagnosis_concluded)；事故表写根因摘要，
       转人工的事故状态推进到 handoff 并写证据包（handoff_json）

只经 MCP 工具取数（opsagent.agent.mcp_client），不读节点状态文件，不读场景定义，不调用任何外部模型。
修复方案生成（逐条命令 + 回滚）是三期的事，这里只给方向与引用的 SOP 处置章节。

命令行：
    uv run python -m opsagent.agent.diagnosis run INC-20261211-0001          # 对事故跑诊断
    uv run python -m opsagent.agent.diagnosis run --node hq-app-01 --rule disk_high   # 不建事故，直接对节点 + 规则诊断
    uv run python -m opsagent.agent.diagnosis show INC-20261211-0001         # 查看事故最近一次诊断结论
可加 --data-dir <目录>、--json。退出码：0 完成（含证据不足），1 运行失败，2 参数或事故状态不允许。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from opsagent.agent.diag_types import Call, Ctx, DiagnosisAborted, Hyp, Symptom
from opsagent.agent.mcp_client import McpToolClient, ToolClient, ToolTransportError
from opsagent.agent.playbooks import (
    PLAYBOOKS,
    RULE_HYPS,
    RULE_METRICS,
    SOP_HYPS,
    UNCOVERED_RULES,
    classify,
    node_reasons,
)
from opsagent.config import Settings, load_settings

ENGINE_VERSION = "diag-rules-1"
VERDICT_CN = {"confirmed": "根因已定", "insufficient_evidence": "证据不足、无法定根因", "no_anomaly": "未见异常"}
DIRECTION_CN = {"auto_fix": "可自动修（待方案生成与人工审批）", "handoff": "转人工", "none": "无需处置"}
_MAX_SUBJECTS = 4


def _now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def new_diagnosis_id(now: datetime | None = None) -> str:
    return f"DIAG-{(now or _now()):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"


@dataclass
class DiagnosisInput:
    node_id: str
    rule: str
    incident_id: str | None = None
    title: str = ""
    level: str = ""
    first_seen: str | None = None
    alert_summary: str = ""
    alert_items: list[dict[str, str]] = field(default_factory=list)


# ---------- 引擎 ----------


class DiagnosisEngine:
    def __init__(self, client: ToolClient, recorder=None) -> None:
        self.client = client
        self.recorder = recorder or (lambda *a: None)
        self._done: set[str] = set()

    async def run(self, inp: DiagnosisInput, diagnosis_id: str) -> dict[str, Any]:
        started = _now()
        ctx = Ctx(self.client, inp.node_id, self.recorder)
        primary: list[Hyp] = []
        results: dict[str, Hyp] = {}
        search_hits: list[dict[str, Any]] = []
        notes: list[str] = []
        try:
            await self._survey(ctx)
            await self._scan_logs(ctx)
            search_hits = await self._search(ctx, inp)
            primary = await self._evaluate_primary(ctx, inp, search_hits, results, notes)
            await self._evaluate_related(ctx, results)
        except DiagnosisAborted:
            pass
        except Exception as exc:  # noqa: BLE001  引擎自身异常也要落一条结论，不能把事故卡在 diagnosing
            ctx.internal_error = f"{type(exc).__name__}: {exc}"
            ctx.aborted = f"诊断引擎异常：{ctx.internal_error}"
        return await self._conclude(ctx, inp, diagnosis_id, started, primary, results, search_hits, notes)

    # ----- 2 现场 -----

    async def _survey(self, ctx: Ctx) -> None:
        c = await ctx.call("node_list")
        if not c.ok:
            return
        nodes = c.data.get("nodes", [])
        idx = next((i for i, n in enumerate(nodes) if n.get("node_id") == ctx.node_id), None)
        if idx is None:
            ctx.aborted = f"节点 {ctx.node_id} 不在 node_list 返回的节点清单里（{', '.join(n.get('node_id', '') for n in nodes)}）"
            raise DiagnosisAborted(ctx.aborted)
        ctx.node_status = nodes[idx].get("status")
        e_status = ctx.ev(c, [["data", "nodes", idx, "status"]], f"node_list：{ctx.node_id} 状态 {ctx.node_status}", "现场", "context")
        for detail in node_reasons(c.result.get("message", ""), ctx.node_id):
            parsed = classify(detail)
            eid = ctx.ev(c, [["message"]], f"node_list 探针原因：{detail}", "现场", "supports", contains={0: detail})
            if parsed:
                code, subject, fields = parsed
                ctx.symptoms.append(Symptom(code, subject, detail, fields, eid))
            else:
                ctx.symptoms.append(Symptom("unparsed", None, detail, {}, eid))
        if not ctx.symptoms and ctx.node_status != "healthy":
            ctx.symptoms.append(Symptom("unparsed", None, f"节点状态 {ctx.node_status}，但 message 里没有原因", {}, e_status))

    # ----- 3 报错原文 -----

    async def _scan_logs(self, ctx: Ctx) -> None:
        c = await ctx.logs(None, 60, 200)
        if not c.ok:
            return
        seen: set[str] = set()
        for i, ln in reversed(c.lines()):
            if ln.get("level") not in ("ERROR", "WARN"):
                continue
            norm = re.sub(r"\d+", "#", ln["message"])
            if norm in seen:
                continue
            seen.add(norm)
            ctx.error_lines.append({"idx": i, **ln, "call": c})
        ctx.error_lines.reverse()

    # ----- 4 检索 -----

    async def _search(self, ctx: Ctx, inp: DiagnosisInput) -> list[dict[str, Any]]:
        parts: list[str] = []
        lit = [s for s in ctx.symptoms if s.code == inp.rule] or ctx.symptoms[:1]
        parts += [s.detail for s in lit[:2]]
        if not lit:
            parts += [x for x in (inp.title, inp.alert_summary) if x]
        parts += [e["message"] for e in ctx.error_lines[-3:]]
        parts.append(RULE_METRICS.get(inp.rule, inp.rule))
        query = " ".join(p for p in parts if p)[:500]
        c = await ctx.call("sop_search", query=query, top_k=5)
        if not c.ok:
            return []
        hits = []
        for rank, hit in enumerate(c.data.get("hits", []), 1):
            eid = ctx.ev(c, [["data", "hits", rank - 1, "doc_id"], ["data", "hits", rank - 1, "section"]],
                         f"sop_search 第 {rank} 名：{hit['doc_id']} 《{hit['title']}》·{hit['section']}", "检索", "context")
            hits.append({"rank": rank, "doc_id": hit["doc_id"], "title": hit["title"], "section": hit["section"],
                         "score": hit["score"], "evidence": eid})
        return hits

    # ----- 5/6 候选与取证 -----

    async def _run(self, ctx: Ctx, name: str, subject: str | None, results: dict[str, Hyp], done: set[str]) -> Hyp | None:
        pre = f"{name}:{subject or '*'}"
        if pre in done:
            return None
        done.add(pre)
        h = await PLAYBOOKS[name].fn(ctx, subject)
        done.add(h.key)
        if h.key in results and results[h.key].status == "confirmed":
            return results[h.key]
        results[h.key] = h
        return h

    async def _evaluate_primary(self, ctx: Ctx, inp: DiagnosisInput, hits: list[dict[str, Any]],
                                results: dict[str, Hyp], notes: list[str]) -> list[Hyp]:
        self._done = set()
        names = list(RULE_HYPS.get(inp.rule, ()))
        if inp.rule in UNCOVERED_RULES:
            notes.append(f"告警规则 {inp.rule} 对应 {UNCOVERED_RULES[inp.rule]}，该篇的排查步骤尚未写成确定性流程")
        elif not names:
            notes.append(f"告警规则 {inp.rule!r} 不在规则表内，候选只来自 SOP 检索")
        for hit in hits[:3]:  # 检索补查：前 3 名命中的篇目
            for extra in SOP_HYPS.get(hit["doc_id"], ()):
                if extra not in names:
                    names.append(extra)
        subjects = ctx.subjects(inp.rule)[:_MAX_SUBJECTS] or self._subjects_from_alert(inp) or [None]
        out: list[Hyp] = []
        for name in names:
            native = name in RULE_HYPS.get(inp.rule, ())
            for subj in (subjects if native else [None]):
                h = await self._run(ctx, name, subj, results, self._done)
                if h is not None and h not in out:
                    out.append(h)
        return out

    @staticmethod
    def _subjects_from_alert(inp: DiagnosisInput) -> list[str]:
        out = []
        for item in inp.alert_items:
            ref = str(item.get("ref", ""))
            if ref.startswith(f"{inp.node_id}/"):
                out.append(ref.split("/", 1)[1])
        return out[:_MAX_SUBJECTS]

    async def _evaluate_related(self, ctx: Ctx, results: dict[str, Hyp]) -> None:
        """节点上其余症状：没被已确认的根因解释的，也按其规则取证（多故障并发判定要用）。"""
        explained = set().union(*[h.explains for h in results.values() if h.status == "confirmed"]) if results else set()
        for s in list(ctx.symptoms):
            if s.code in explained or s.code not in RULE_HYPS:
                continue
            for name in RULE_HYPS[s.code]:
                h = await self._run(ctx, name, s.subject, results, self._done)
                if h is not None and h.status == "confirmed":
                    explained |= h.explains
                    break

    # ----- 8 结论 -----

    async def _conclude(self, ctx: Ctx, inp: DiagnosisInput, diagnosis_id: str, started: datetime, primary: list[Hyp],
                        results: dict[str, Hyp], hits: list[dict[str, Any]], notes: list[str]) -> dict[str, Any]:
        confirmed_all = [h for h in results.values() if h.status == "confirmed"]
        # 本事故的根因必须能解释事故自己的告警规则；节点上别的已确认故障只作「另案」记录（规则表外的自定义规则不做此限制）
        own = [h for h in confirmed_all if inp.rule in h.explains] if inp.rule in RULE_HYPS else confirmed_all
        classes = list(dict.fromkeys(h.key.split(":", 1)[0] for h in confirmed_all))
        if own and len(classes) >= 2:
            confirmed = confirmed_all  # 不同类根因同时成立：多故障并发
        elif own:
            confirmed = [own[0]]
            notes = notes + [f"同类故障另见：{h.subject}（{h.name}）" for h in confirmed_all if h is not own[0]]
        else:
            confirmed = []
            notes = notes + [f"节点另有已确认故障（不解释本告警 {inp.rule}，另案处理）：{h.root_cause}" for h in confirmed_all]
        explained = set().union(*[h.explains for h in confirmed]) if confirmed else set()
        unexplained = [s for s in ctx.symptoms if s.code not in explained]
        rc: str | None = None
        fault_type: str | None = None
        excluded: list[str] = []
        missing: list[str] = []
        refs: list[tuple[str, list[str], str]] = []
        disp: dict[str, Any]
        for h in results.values():
            if h.status in ("ruled_out", "not_reproduced"):
                excluded += h.excluded
            elif h.status == "inconclusive":
                missing += h.missing
            if h in confirmed:
                excluded += h.excluded

        if ctx.aborted:
            verdict = "insufficient_evidence"
            missing.insert(0, f"诊断中止：{ctx.aborted}")
            if ctx.internal_error:
                disp = {"direction": "none", "sop": None, "sections": [], "handoff_trigger": None, "preconditions": [],
                        "suggested_actions": ["修复诊断引擎异常后重新诊断"],
                        "summary": "诊断引擎内部异常，未下结论；事故保持 diagnosing，可重新诊断（不是证据结论，不转人工）。"}
            else:
                trigger = ("SOP-14 适用症状：诊断工具连续 3 次调用失败（超时或返回异常），重试已达上限" if "连续" in ctx.aborted
                           else "SOP-14 适用症状：诊断证据不足（取不到该节点的现场数据）")
                disp = self._handoff_disp(trigger,
                                          ["检查 MCP 工具服务与节点状态读取后重新诊断", f"人工按告警 {inp.rule} 对应 SOP 的排查步骤核对 {inp.node_id}"])
                refs.append(("SOP-14", ["适用症状"], "转人工判定"))
        elif len(confirmed) >= 2:
            verdict, fault_type = "confirmed", "multi_fault"
            parts = "".join(f"{'①②③④⑤'[i]}{h.root_cause}" for i, h in enumerate(confirmed[:5]))
            groups = " / ".join("、".join(sorted(h.explains & {s.code for s in ctx.symptoms}) or [h.fault_type]) for h in confirmed)
            rc = (f"同节点多故障并发：{parts}这些根因各自证据成立、分别解释不同的告警（{groups}），彼此不能互相解释，"
                  "无法判定主因，超出单场景自动处置范围。")
            sops = "、".join(dict.fromkeys(h.sop for h in confirmed))
            disp = self._handoff_disp("SOP-14 适用症状：同节点多故障并发且根因互相矛盾", [
                f"核对 {inp.node_id} 上各故障的起始时刻（见证据链中各条日志时间），确认先后顺序",
                f"确认主因前不执行任何单场景自动处置（含 {sops} 的处置命令）",
                f"由值班人员分别按 {sops} 人工排查，形成证据包后决定处置顺序",
            ])
            for h in confirmed:
                refs += [r for r in h.refs if r[2].startswith("排查依据")]
            refs.append(("SOP-14", ["适用症状", "排查步骤"], "转人工判定"))
        elif confirmed:
            h = confirmed[0]
            verdict, fault_type, rc = "confirmed", h.fault_type, h.root_cause
            refs += h.refs
            if h.direction == "handoff":
                disp = self._handoff_disp(h.handoff_trigger or "", h.suggested_actions, h.disposition_summary)
            else:
                disp = {"direction": "auto_fix", "sop": h.disposition_sop, "sections": h.disposition_sections,
                        "summary": h.disposition_summary, "handoff_trigger": None, "preconditions": h.preconditions, "facts": h.facts,
                        "suggested_actions": []}
        else:
            reproduced = any(h.status not in ("not_reproduced", "ruled_out") for h in primary)
            if primary and not reproduced and not missing and inp.rule not in UNCOVERED_RULES:
                verdict = "no_anomaly"
                other = "" if ctx.node_status == "healthy" else f"节点当前为 {ctx.node_status}，另有异常见 notes，不归本告警。"
                disp = {"direction": "none", "sop": None, "sections": [], "handoff_trigger": None, "preconditions": [],
                        "suggested_actions": ["若该告警来自外部系统，人工核对告警源与阈值配置"] if inp.incident_id else [],
                        "summary": "未见异常：告警描述的现象在工具返回里未复现，不下根因、不做处置。" + other}
            else:
                verdict = "insufficient_evidence"
                if not primary:
                    missing.append(f"告警规则 {inp.rule!r} 没有可用的确定性排查流程，SOP 检索也没有给出可取证的篇目")
                if not missing:
                    missing.append(f"节点状态 {ctx.node_status}，但候选根因的 SOP 判定条件都不成立：" +
                                   "；".join(h.note for h in primary if h.note))
                disp = self._handoff_disp("SOP-14 适用症状：诊断证据不足（SOP 根因判定的条件未全部满足）", [
                    f"人工按缺失项补查 {inp.node_id}：" + "；".join(missing[:3]),
                    "补齐证据后重新诊断，或由值班人员直接判定",
                ])
            for h in primary:
                refs.append((h.sop, ["排查步骤"], "已核对（判定条件未成立）"))
            if disp["direction"] == "handoff":
                refs.append(("SOP-14", ["适用症状"], "转人工判定"))
        missing = list(dict.fromkeys(m for m in missing + [f"未得到解释的症状：{s.detail}" for s in unexplained if verdict == "confirmed"] if m))
        excluded = list(dict.fromkeys(x for x in excluded if x))
        notes = notes + [f"节点另有症状未得到解释：{s.detail}" for s in unexplained if verdict == "confirmed"]

        if not ctx.aborted:  # 引用的 SOP 篇目都要经 sop_get_doc 读到原文、核对章节存在
            try:
                for doc_id in dict.fromkeys(r[0] for r in refs):
                    await ctx.sop(doc_id)
            except DiagnosisAborted:
                pass
        sop_refs = self._sop_refs(ctx, refs, hits)
        confidence = self._confidence(verdict, confirmed, results, unexplained, sop_refs, ctx)
        diag = {
            "diagnosis_id": diagnosis_id, "engine": ENGINE_VERSION, "incident_id": inp.incident_id, "node_id": inp.node_id,
            "rule": inp.rule, "started_at": iso(started), "finished_at": iso(_now()),
            "input": {"title": inp.title, "level": inp.level, "first_seen": inp.first_seen, "alert_summary": inp.alert_summary},
            "node_status": ctx.node_status,
            "symptoms": [{"code": s.code, "subject": s.subject, "detail": s.detail, "evidence": s.evidence} for s in ctx.symptoms],
            "verdict": verdict, "verdict_cn": VERDICT_CN[verdict],
            "fault_type": fault_type, "root_cause": rc,
            "evidence": [e.to_json() for e in ctx.evidence],
            "hypotheses": [h.to_json() for h in results.values()],
            "excluded": excluded, "missing": [] if verdict == "confirmed" and not unexplained else missing,
            "sop_refs": sop_refs,
            "search": {"query": next((c.args.get("query") for c in ctx.calls if c.tool == "sop_search"), None), "hits": hits},
            "disposition": {**disp, "direction_cn": DIRECTION_CN[disp["direction"]], "plan": None,
                            "attempted_actions": "未执行（诊断阶段只读，不改动节点）"},
            "confidence": confidence, "notes": notes,
            "tool_calls": [c.brief() for c in ctx.calls],
            "aborted": ctx.aborted,
        }
        if disp["direction"] == "handoff":
            diag["handoff"] = self._handoff_pack(diag, results)
        return diag

    @staticmethod
    def _handoff_disp(trigger: str, actions: list[str], summary: str = "") -> dict[str, Any]:
        return {"direction": "handoff", "sop": "SOP-14", "sections": ["适用症状", "排查步骤", "处置命令"],
                "summary": summary or "转人工：按 SOP-14 落转人工记录（证据包），不执行任何自动动作。",
                "handoff_trigger": trigger, "preconditions": [], "suggested_actions": actions}

    @staticmethod
    def _sop_refs(ctx: Ctx, refs: list[tuple[str, list[str], str]], hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for doc_id, sections, role in refs:
            m = merged.setdefault(doc_id, {"doc_id": doc_id, "sections": [], "roles": []})
            m["sections"] += [s for s in sections if s not in m["sections"]]
            if role not in m["roles"]:
                m["roles"].append(role)
        out = []
        for doc_id, m in merged.items():
            doc = ctx.docs.get(doc_id)
            m["title"] = doc.title if doc else doc_id
            m["verified"] = bool(doc) and all(s in doc.sections for s in m["sections"])
            m["evidence"] = [ctx.ev(doc.call, [["data", "doc_id"], ["data", "content"]], f"sop_get_doc：{doc_id} 《{doc.title}》含 ## {s}",
                                    f"{doc_id} {s}", "context", contains={1: f"## {s}"})
                             for s in m["sections"] if s in doc.sections] if doc else []
            hit = next((h for h in hits if h["doc_id"] == doc_id), None)
            m["search_rank"] = hit["rank"] if hit else None
            out.append(m)
        return out

    @staticmethod
    def _confidence(verdict: str, confirmed: list[Hyp], results: dict[str, Hyp], unexplained: list[Symptom],
                    sop_refs: list[dict[str, Any]], ctx: Ctx) -> dict[str, Any]:
        checks = [c for h in confirmed for c in h.checks]
        passed = sum(c.result == "pass" for c in checks)
        gaps = list(dict.fromkeys(u for h in confirmed for u in h.unverifiable))
        gaps += [p for h in confirmed for p in h.preconditions]
        gaps += [f"节点另有症状未得到解释：{s.detail}" for s in unexplained] if verdict == "confirmed" else []
        main = [r for r in sop_refs if any(x.startswith("排查依据") for x in r["roles"])]
        if main and all(r["search_rank"] is None for r in main):
            gaps.append("sop_search 前 5 名没有召回诊断依据的篇目，篇目由告警规则表确定")
        basis = [f"{len(ctx.evidence)} 条工具证据，{len(ctx.calls)} 次工具调用"]
        if verdict == "confirmed":
            basis.insert(0, f"{passed}/{len(checks)} 项 SOP 排查判定通过；根因判定那一步列出的条件全部有工具证据")
            if len(confirmed) >= 2:
                level, stmt = "medium", "各根因分别有完整证据；哪一个是主因，现有证据无法判定，按 SOP-14 转人工。"
            elif gaps:
                level, stmt = "medium", "根因判定条件全部有证据；有 SOP 步骤或处置前提是现有只读工具查不到的，见 gaps。"
            else:
                level, stmt = "high", "根因判定条件全部有直接证据，节点其余症状都能由该根因解释。"
        elif verdict == "no_anomaly":
            level, stmt = "high", "告警现象在工具返回里未复现（各候选根因的症状闸门均不成立）；不下根因。"
        else:
            level, stmt = "low", "证据不足，未下根因；缺失项见 missing。"
            basis.append(f"{len(results)} 个候选根因均未满足 SOP 判定条件")
        return {"level": level, "statement": stmt, "basis": basis, "gaps": gaps}

    @staticmethod
    def _handoff_pack(diag: dict[str, Any], results: dict[str, Hyp]) -> dict[str, Any]:
        """转人工证据包，与 MCP EvidencePack 同形（summary / root_cause / evidence / excluded / suggested_actions）。"""
        inp = diag["input"]
        phen = "；".join(s["detail"] for s in diag["symptoms"]) or "节点探针未报异常"
        summary = (f"现象：{inp.get('first_seen') or diag['started_at']} {diag['node_id']} 告警 {diag['rule']}"
                   f"（{inp.get('level') or '—'}）：{phen}。诊断结论：{diag['verdict_cn']}。"
                   f"转人工依据：{diag['disposition']['handoff_trigger']}。已尝试的动作：未执行（诊断阶段只读）。")
        evidence = []
        for e in diag["evidence"]:
            if e["kind"] == "sop" and e["stance"] == "context" and e["step"] in ("检索",):
                continue
            target = e["args"].get("scope") or e["args"].get("key") or e["args"].get("keyword") or e["args"].get("metric") or e["args"].get("doc_id") or ""
            evidence.append({"kind": e["kind"], "ref": f"{e['tool']}#{e['call_id']}:{e['node_id'] or '-'}/{target}",
                             "summary": e["excerpt"][:500]})
        for h in results.values():
            for c in h.checks:
                evidence.append({"kind": "other", "ref": f"{c.sop} {c.section}" + (f" {c.step}" if c.step else ""),
                                 "summary": f"[{c.result}] {c.detail}"[:500]})
        return {
            "summary": summary,
            "root_cause": diag["root_cause"] or ("证据不足，未能确定根因。缺失：" + "；".join(diag["missing"][:5])),
            "evidence": evidence[:200],
            "excluded": diag["excluded"],
            "suggested_actions": diag["disposition"]["suggested_actions"] or ["人工复核本事故"],
        }


# ---------- 服务层 ----------


class DiagnosisError(Exception):
    """诊断请求不合规：事故不存在、事故状态不允许诊断等。"""


class _DeadClient:
    """MCP 服务起不来时的替身：每次调用都是传输失败，走与「工具连续失败」相同的中止与转人工口径。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise ToolTransportError(self.reason)


class DiagnosisService:
    """对事故号或「节点 + 规则」跑诊断并落库。client 可注入（自检用），默认每次诊断拉起一个 MCP stdio 子进程。"""

    def __init__(self, settings: Settings) -> None:
        from opsagent.store.diagnoses import DiagnosisStore

        self.settings = settings
        self.store = DiagnosisStore(settings)

    async def diagnose_incident(self, incident_id: str, client: ToolClient | None = None) -> dict[str, Any]:
        from opsagent.store.diagnoses import StoreError

        try:
            inc = self.store.load_incident(incident_id)
        except StoreError as exc:
            raise DiagnosisError(str(exc)) from exc
        if inc["status"] not in ("open", "diagnosing"):
            raise DiagnosisError(f"事故 {incident_id} 状态为 {inc['status']}，只有 open / diagnosing 的事故可以诊断"
                                 "（转人工后不再自动处理，见 SOP-14 风险提示）")
        diag_id = new_diagnosis_id()
        try:
            self.store.begin(incident_id, diag_id)
        except StoreError as exc:
            raise DiagnosisError(str(exc)) from exc
        inp = DiagnosisInput(node_id=inc["node_id"], rule=inc["rule"] or "", incident_id=incident_id, title=inc["title"] or "",
                             level=inc["level"], first_seen=inc["first_seen"], alert_summary=inc["summary"] or "",
                             alert_items=inc["items"])
        diag = await self._run(inp, diag_id, client)
        self.store.conclude(diag)
        return diag

    async def diagnose_node(self, node_id: str, rule: str, client: ToolClient | None = None) -> dict[str, Any]:
        diag_id = new_diagnosis_id()
        diag = await self._run(DiagnosisInput(node_id=node_id, rule=rule.strip().lower()), diag_id, client)
        self.store.conclude(diag)
        return diag

    async def _run(self, inp: DiagnosisInput, diag_id: str, client: ToolClient | None) -> dict[str, Any]:
        diag = await self._run_engine(inp, diag_id, client)
        # 三期（企业接口 #6 备接）：CMDB 资产信息喂进诊断上下文（演示台可见）。只作背景，不参与判定；未启用时不出现该字段
        from opsagent.integrations.cmdb import context_for  # noqa: PLC0415

        cmdb = context_for(self.settings, inp.node_id)
        if cmdb is not None:
            diag["context"] = {"cmdb": cmdb}
        return diag

    async def _run_engine(self, inp: DiagnosisInput, diag_id: str, client: ToolClient | None) -> dict[str, Any]:
        recorder = self.store.recorder(diag_id, inp.incident_id)
        if client is not None:
            return await DiagnosisEngine(client, recorder).run(inp, diag_id)
        try:
            async with McpToolClient(self.settings) as mcp:
                return await DiagnosisEngine(mcp, recorder).run(inp, diag_id)
        except ToolTransportError as exc:
            return await DiagnosisEngine(_DeadClient(str(exc)), recorder).run(inp, diag_id)


# ---------- 命令行 ----------


def _settings(data_dir: str | None) -> Settings:
    settings = load_settings()
    if data_dir:
        path = Path(data_dir).resolve()
        settings = replace(settings, data_dir=path, db_path=path / "ops-agent.db")
    return settings


def format_diagnosis(d: dict[str, Any]) -> str:
    disp = d["disposition"]
    out = [f"诊断 {d['diagnosis_id']}  事故 {d['incident_id'] or '（无，节点 + 规则）'}  节点 {d['node_id']}  规则 {d['rule']}",
           f"结论：{d['verdict_cn']}" + (f"（故障类型 {d['fault_type']}）" if d["fault_type"] else ""),
           f"根因：{d['root_cause'] or '—（不下结论）'}",
           f"建议方向：{disp['direction_cn']}" + (f" — {disp['handoff_trigger']}" if disp.get("handoff_trigger") else ""),
           f"  {disp['summary']}"]
    out += [f"  前提：{p}" for p in disp.get("preconditions", [])]
    out += [f"  建议人工动作：{a}" for a in disp.get("suggested_actions", [])]
    out.append("SOP 引用：" + "；".join(f"{r['doc_id']}《{r['title']}》{'/'.join(r['sections'])}（{'、'.join(r['roles'])}）" for r in d["sop_refs"]))
    c = d["confidence"]
    out.append(f"置信：{c['level']} — {c['statement']}")
    out += [f"  缺口：{g}" for g in c["gaps"]]
    if d["missing"]:
        out += [f"缺失证据：{m}" for m in d["missing"]]
    out.append(f"证据链（{len(d['evidence'])} 条）：")
    for e in d["evidence"]:
        if e["stance"] == "context" and e["kind"] == "sop":
            continue
        out.append(f"  {e['id']:>4} [{e['tool']}#{e['call_id']} {e['stance']}] {e['step']}：{e['excerpt']}")
    if d["excluded"]:
        out.append("已排除：")
        out += [f"  - {x}" for x in d["excluded"]]
    out.append(f"工具调用 {len(d['tool_calls'])} 次")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="诊断 Agent：对事故跑确定性诊断（根因 + 证据链），或查看诊断结论", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="跑诊断")
    p_run.add_argument("incident_id", nargs="?")
    p_run.add_argument("--node")
    p_run.add_argument("--rule")
    p_show = sub.add_parser("show", help="查看事故最近一次诊断")
    p_show.add_argument("incident_id")
    for p in (p_run, p_show):
        p.add_argument("--data-dir", help="数据目录（默认 OPSAGENT_DATA_DIR / 仓库 var/）")
        p.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = ap.parse_args(argv)
    settings = _settings(args.data_dir)

    if args.cmd == "show":
        from opsagent.store.diagnoses import latest_diagnosis

        d = latest_diagnosis(settings.db_path, args.incident_id)
        if d is None:
            print(f"错误：事故 {args.incident_id} 还没有诊断结论", file=sys.stderr)
            return 2
        print(json.dumps(d, ensure_ascii=False, indent=2) if args.json else format_diagnosis(d))
        return 0

    if bool(args.incident_id) == bool(args.node or args.rule) or (not args.incident_id and not (args.node and args.rule)):
        print("错误：给事故号，或同时给 --node 与 --rule（二选一）", file=sys.stderr)
        return 2
    service = DiagnosisService(settings)
    try:
        if args.incident_id:
            d = asyncio.run(service.diagnose_incident(args.incident_id))
        else:
            d = asyncio.run(service.diagnose_node(args.node, args.rule))
    except DiagnosisError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(d, ensure_ascii=False, indent=2) if args.json else format_diagnosis(d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
