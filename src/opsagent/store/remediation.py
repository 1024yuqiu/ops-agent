"""处置闭环落库（三期）：方案、审批、快照、逐步执行、验收、回滚。只用既有两张表与既有枚举，不改 DDL。

一事故一行 incidents；方案写在这一行的方案/审批/执行列里（DDL 一期就预留好的列），每个动作一行 audit_log：

| 动作 | incidents 列 | audit_log |
|---|---|---|
| 提交方案 | plan_id、plan_json、approval_state=pending、approval_requested_at；status → awaiting_approval | plan_submitted（payload = 方案全文） |
| 审批 | approval_state、approver、approval_reason、approval_decided_at；拒绝 status → approval_rejected | approval_decided（actor=approver） |
| 审批超时 | approval_state=expired、approval_reason；status → approval_expired | approval_expired |
| 执行前快照 | snapshot_id | snapshot_saved（payload = 快照全文） |
| 执行一步 | 首步写 executed_at；status → executing | exec_step（命令、退出码、stdout/stderr 原文、耗时） |
| 未批执行 / 状态不允许 | — | exec_denied（decision=denied） |
| 过滤拦截 | — | filter_blocked（命令、命中规则，decision=blocked） |
| 执行异常中止 | — | exec_aborted |
| 验收 | verify_passed、verify_result_json；通过 status → resolved 并写 closed_at | verify（decision=passed/failed） |
| 回滚 | rolled_back=1、rollback_restored、handoff_json（证据包）、closed_at；status → rolled_back（已回滚，转人工复核） | rollback（每条回滚命令一行，最后一行 event=rollback_done） |

同一事故被拒或作废后可以重提方案：plan_id 换新、旧方案全文留在审计里（plan_submitted），事故表只保留最新一版。
幂等：同一 plan_id + step_no 的 exec_step 只许一行（DDL 唯一索引兜底），执行器先查后写。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from opsagent.config import Settings
from opsagent.store.sql import Conn, Database

PROPOSABLE = ("diagnosing", "approval_rejected", "approval_expired")


class RemediationError(Exception):
    """调用不合规：事故不存在、状态不允许、方案不存在等。"""


def _iso(dt: datetime | None = None) -> str:
    dt = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _loads(text: Any) -> Any:
    if text is None or isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return None


@dataclass
class PlanView:
    """一个方案及其所属事故的当前状态（从 incidents 一行读出）。"""

    plan_id: str
    incident_id: str
    node_id: str
    incident_status: str
    approval_state: str | None
    approver: str | None
    approval_reason: str | None
    requested_at: str | None
    decided_at: str | None
    snapshot_id: str | None
    executed_at: str | None
    verify_passed: int | None
    rolled_back: int
    rollback_restored: int | None
    plan: dict[str, Any]

    @property
    def steps(self) -> list[dict[str, Any]]:
        return self.plan.get("steps", [])


class RemediationStore:
    def __init__(self, settings: Settings, db: Database | None = None) -> None:
        self.settings = settings
        self.db = db or Database(settings)

    def _open(self) -> Conn:
        return self.db.open()

    @staticmethod
    def audit(conn: Conn, **cols: Any) -> int:
        cols.setdefault("ts", _iso())
        for k in ("payload_json", "tool_args_json", "tool_result_json"):
            if k in cols and not isinstance(cols[k], (str, type(None))):
                cols[k] = _dumps(cols[k])
        return int(conn.insert("audit_log", cols, "audit_id"))

    # ----- 读 -----

    def incident(self, conn: Conn, incident_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
        if row is None:
            raise RemediationError(f"没有这个事故：{incident_id}")
        return dict(row)

    def plan(self, plan_id: str, conn: Conn | None = None) -> PlanView:
        own = conn is None
        conn = conn or self._open()
        try:
            row = conn.execute("SELECT * FROM incidents WHERE plan_id = ?", (plan_id,)).fetchone()
            if row is None:
                old = conn.execute("SELECT incident_id FROM audit_log WHERE plan_id = ? AND event_type = 'plan_submitted' "
                                   "ORDER BY audit_id DESC LIMIT 1", (plan_id,)).fetchone()
                if old is not None:
                    raise RemediationError(f"方案 {plan_id} 已被同一事故 {old['incident_id']} 的新方案取代，不能再操作")
                raise RemediationError(f"没有这个方案：{plan_id}")
        finally:
            if own:
                conn.close()
        return PlanView(row["plan_id"], row["incident_id"], row["node_id"], row["status"], row["approval_state"], row["approver"],
                        row["approval_reason"], row["approval_requested_at"], row["approval_decided_at"], row["snapshot_id"],
                        row["executed_at"], row["verify_passed"], int(row["rolled_back"] or 0), row["rollback_restored"],
                        _loads(row["plan_json"]) or {})

    def events(self, plan_id: str, conn: Conn | None = None) -> list[dict[str, Any]]:
        own = conn is None
        conn = conn or self._open()
        try:
            rows = conn.execute(
                "SELECT audit_id, ts, actor, event_type, step_no, command, exit_code, stdout, stderr, filter_rule, snapshot_id, "
                "decision, reason, duration_ms, payload_json FROM audit_log WHERE plan_id = ? ORDER BY audit_id", (plan_id,)).fetchall()
        finally:
            if own:
                conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = _loads(d.pop("payload_json"))
            out.append(d)
        return out

    # ----- 方案 -----

    def new_plan_id(self, conn: Conn, now: datetime) -> str:
        prefix = f"PLAN-{now:%Y%m%d}-"
        rows = conn.execute("SELECT plan_id FROM audit_log WHERE plan_id LIKE ? AND event_type = 'plan_submitted'",
                            (prefix + "%",)).fetchall()
        nums = [int(r["plan_id"][len(prefix):]) for r in rows if r["plan_id"][len(prefix):].isdigit()]
        return prefix + f"{(max(nums) + 1) if nums else 1:04d}"

    def submit(self, incident_id: str, plan: dict[str, Any], actor: str = "diagnosis_agent") -> str:
        """提交方案（调用方已校验每步都有回滚命令、命令已过安全过滤）。返回 plan_id。"""
        now = datetime.now(timezone.utc)
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                inc = self.incident(conn, incident_id)
                if inc["status"] not in PROPOSABLE:
                    raise RemediationError(f"事故 {incident_id} 状态为 {inc['status']}，只有 {'/'.join(PROPOSABLE)} 的事故能提交方案")
                if inc["auto_fixable"] != 1:
                    raise RemediationError(f"事故 {incident_id} 的诊断结论不是「可自动修」（auto_fixable={inc['auto_fixable']}），不生成方案")
                plan_id = self.new_plan_id(conn, now)
                stamp = _iso(now)
                plan = {**plan, "plan_id": plan_id, "incident_id": incident_id, "node_id": inc["node_id"], "submitted_at": stamp}
                conn.execute(
                    "UPDATE incidents SET plan_id = ?, plan_json = ?, approval_state = 'pending', approver = NULL, approval_reason = NULL, "
                    "approval_requested_at = ?, approval_decided_at = NULL, snapshot_id = NULL, executed_at = NULL, verify_passed = NULL, "
                    "verify_result_json = NULL, status = 'awaiting_approval', updated_at = ? WHERE incident_id = ?",
                    (plan_id, _dumps(plan), stamp, stamp, incident_id))
                self.audit(conn, ts=stamp, incident_id=incident_id, trace_id=plan_id, actor=actor, event_type="plan_submitted",
                           plan_id=plan_id, reason=f"方案提交审批：{len(plan.get('steps', []))} 步，每步带回滚命令",
                           payload_json={"event": "plan_submitted", "previous_plan_id": inc["plan_id"], "plan": plan})
            return plan_id
        finally:
            conn.close()

    # ----- 审批 -----

    def expire_if_due(self, plan_id: str) -> PlanView:
        """待批超过 OPSAGENT_APPROVAL_TIMEOUT_S 自动作废并留痕。返回最新状态。"""
        view = self.plan(plan_id)
        if view.approval_state != "pending" or not view.requested_at:
            return view
        timeout = timedelta(seconds=self.settings.approval_timeout_s)
        now = datetime.now(timezone.utc)
        if now - _parse(view.requested_at) <= timeout:
            return view
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                cur = conn.execute("SELECT approval_state FROM incidents WHERE plan_id = ?", (plan_id,)).fetchone()
                if cur and cur["approval_state"] == "pending":
                    stamp = _iso(now)
                    reason = f"审批超时作废：提交后 {self.settings.approval_timeout_s} 秒内无人审批"
                    conn.execute("UPDATE incidents SET approval_state = 'expired', approval_reason = ?, approval_decided_at = ?, "
                                 "status = 'approval_expired', updated_at = ? WHERE plan_id = ?", (reason, stamp, stamp, plan_id))
                    self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=plan_id, actor="system", event_type="approval_expired",
                               plan_id=plan_id, decision="expired", reason=reason, payload_json={"timeout_s": self.settings.approval_timeout_s})
        finally:
            conn.close()
        return self.plan(plan_id)

    def decide(self, plan_id: str, decision: str, approver: str, reason: str | None, via: str = "console") -> PlanView:
        """审批决定。只在演示台审批页调用（MCP 层没有批准工具）。拒绝必须写理由。"""
        if decision not in ("approved", "rejected"):
            raise RemediationError("审批决定只能是 approved / rejected")
        reason = (reason or "").strip() or None
        if decision == "rejected" and not reason:
            raise RemediationError("驳回必须填写理由")
        if not approver.strip():
            raise RemediationError("缺少审批人")
        view = self.expire_if_due(plan_id)
        if view.approval_state != "pending":
            raise RemediationError(f"方案 {plan_id} 当前审批状态为 {view.approval_state}，不能再审批")
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                cur = conn.execute("SELECT approval_state FROM incidents WHERE plan_id = ?", (plan_id,)).fetchone()
                if not cur or cur["approval_state"] != "pending":
                    raise RemediationError(f"方案 {plan_id} 已被审批或作废")
                stamp = _iso()
                status = "approval_rejected" if decision == "rejected" else "awaiting_approval"
                conn.execute("UPDATE incidents SET approval_state = ?, approver = ?, approval_reason = ?, approval_decided_at = ?, "
                             "status = ?, updated_at = ? WHERE plan_id = ?", (decision, approver, reason, stamp, status, stamp, plan_id))
                self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=plan_id, actor="approver", event_type="approval_decided",
                           plan_id=plan_id, decision=decision, reason=reason or "批准", payload_json={"approver": approver, "via": via})
                if decision == "rejected":  # 拒绝理由回流到事故记录（approval_reason 列 + 审计）
                    self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=plan_id, actor="approver", event_type="note",
                               plan_id=plan_id, reason=f"方案被驳回：{reason}", payload_json={"event": "plan_rejected", "approver": approver})
        finally:
            conn.close()
        return self.plan(plan_id)

    # ----- 执行侧记录（由执行安全层调用） -----

    def record_denied(self, view: PlanView | None, plan_id: str, step_no: int | None, reason: str, command: str | None = None) -> None:
        conn = self._open()
        try:
            self.audit(conn, incident_id=view.incident_id if view else None, trace_id=plan_id, actor="safety", event_type="exec_denied",
                       plan_id=plan_id, step_no=step_no, command=command, decision="denied", reason=reason,
                       payload_json={"approval_state": view.approval_state if view else None,
                                     "incident_status": view.incident_status if view else None})
        finally:
            conn.close()

    def record_blocked(self, view: PlanView | None, plan_id: str | None, step_no: int | None, command: str, rule: str, reason: str,
                       incident_id: str | None = None, stage: str = "exec") -> None:
        conn = self._open()
        try:
            self.audit(conn, incident_id=(view.incident_id if view else incident_id), trace_id=plan_id, actor="safety",
                       event_type="filter_blocked", plan_id=plan_id, step_no=step_no, command=command, filter_rule=rule,
                       decision="blocked", reason=reason, payload_json={"stage": stage})
        finally:
            conn.close()

    def save_snapshot(self, view: PlanView, snapshot: dict[str, Any]) -> None:
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                conn.execute("UPDATE incidents SET snapshot_id = ?, updated_at = ? WHERE plan_id = ?",
                             (snapshot["snapshot_id"], _iso(), view.plan_id))
                self.audit(conn, incident_id=view.incident_id, trace_id=view.plan_id, actor="safety", event_type="snapshot_saved",
                           plan_id=view.plan_id, snapshot_id=snapshot["snapshot_id"],
                           reason=f"执行前快照：{len(snapshot['config'])} 个配置项 + 节点状态指纹", payload_json=snapshot)
        finally:
            conn.close()

    def snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        conn = self._open()
        try:
            row = conn.execute("SELECT payload_json FROM audit_log WHERE snapshot_id = ? AND event_type = 'snapshot_saved' "
                               "ORDER BY audit_id DESC LIMIT 1", (snapshot_id,)).fetchone()
        finally:
            conn.close()
        return _loads(row["payload_json"]) if row else None

    def executed_steps(self, plan_id: str) -> dict[int, dict[str, Any]]:
        conn = self._open()
        try:
            rows = conn.execute("SELECT step_no, command, exit_code, stdout, stderr FROM audit_log WHERE plan_id = ? AND event_type = 'exec_step'",
                                (plan_id,)).fetchall()
        finally:
            conn.close()
        return {int(r["step_no"]): dict(r) for r in rows}

    def has_event(self, plan_id: str, event_type: str, payload_event: str | None = None) -> bool:
        conn = self._open()
        try:
            rows = conn.execute("SELECT payload_json FROM audit_log WHERE plan_id = ? AND event_type = ?", (plan_id, event_type)).fetchall()
        finally:
            conn.close()
        if payload_event is None:
            return bool(rows)
        return any((_loads(r["payload_json"]) or {}).get("event") == payload_event for r in rows)

    def record_step(self, view: PlanView, step_no: int, command: str, exit_code: int, stdout: str, stderr: str,
                    duration_ms: int, channel: str) -> None:
        """写一步执行记录。唯一索引保证同一方案同一步只有一行；撞上就抛 integrity 错误，由调用方转成幂等拒绝。"""
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                stamp = _iso()
                self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=view.plan_id, actor="controller", event_type="exec_step",
                           plan_id=view.plan_id, step_no=step_no, command=command, exit_code=exit_code, stdout=stdout, stderr=stderr,
                           duration_ms=duration_ms, snapshot_id=view.snapshot_id, payload_json={"channel": channel})
                conn.execute("UPDATE incidents SET status = 'executing', executed_at = COALESCE(executed_at, ?), updated_at = ? "
                             "WHERE plan_id = ?", (stamp, stamp, view.plan_id))
        finally:
            conn.close()

    def claim_step(self, view: PlanView, step_no: int, command: str) -> bool:
        """动手前在库里占位（审计 note，event=exec_claimed），整库写锁内先查后写，跨进程、跨主机都只有一个调用能占到。
        占到返回 True；已被占（执行过、正在执行、或上次执行中断未落结果）返回 False。"""
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                rows = conn.execute("SELECT event_type, payload_json FROM audit_log WHERE plan_id = ? AND step_no = ? "
                                    "AND event_type IN ('note', 'exec_step')", (view.plan_id, step_no)).fetchall()
                if any(r["event_type"] == "exec_step" or (_loads(r["payload_json"]) or {}).get("event") == "exec_claimed" for r in rows):
                    return False
                self.audit(conn, incident_id=view.incident_id, trace_id=view.plan_id, actor="safety", event_type="note",
                           plan_id=view.plan_id, step_no=step_no, command=command, reason=f"第 {step_no} 步开始执行（占位，防重复执行）",
                           payload_json={"event": "exec_claimed"})
                return True
        finally:
            conn.close()

    def record_aborted(self, view: PlanView, step_no: int, reason: str) -> None:
        conn = self._open()
        try:
            self.audit(conn, incident_id=view.incident_id, trace_id=view.plan_id, actor="controller", event_type="exec_aborted",
                       plan_id=view.plan_id, step_no=step_no, reason=reason, payload_json={"event": "exec_aborted"})
        finally:
            conn.close()

    def record_verify(self, view: PlanView, result: dict[str, Any]) -> None:
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                stamp = _iso()
                passed = bool(result["all_passed"])
                self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=view.plan_id, actor="controller", event_type="verify",
                           plan_id=view.plan_id, decision="passed" if passed else "failed",
                           reason="验收通过" if passed else "验收未通过：" + "、".join(r["probe_id"] for r in result["results"] if not r["passed"]),
                           payload_json=result)
                if passed:
                    conn.execute("UPDATE incidents SET verify_passed = 1, verify_result_json = ?, status = 'resolved', closed_at = ?, "
                                 "updated_at = ? WHERE plan_id = ?", (_dumps(result), stamp, stamp, view.plan_id))
                    self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=view.plan_id, actor="controller",
                               event_type="incident_closed", plan_id=view.plan_id, reason="验收通过，自动修复完成，事故关闭",
                               payload_json={"event": "resolved"})
                    self._close_related(conn, view, result, stamp)
                else:
                    conn.execute("UPDATE incidents SET verify_passed = 0, verify_result_json = ?, status = 'verifying', updated_at = ? "
                                 "WHERE plan_id = ?", (_dumps(result), stamp, view.plan_id))
        finally:
            conn.close()

    def _close_related(self, conn: Conn, view: PlanView, result: dict[str, Any], stamp: str) -> None:
        """同一节点、同一故障类型、还没出方案的关联事故（同一根因点亮的别的告警规则）：验收复跑探针确认其规则已不再点亮的，
        随本方案一并关闭（resolved），审计写明依据。规则没被验收覆盖或仍点亮的，不动。"""
        cleared = {r["target"].split("@", 1)[0] for r in result["results"] if r.get("type") == "node_rule_clear" and r["passed"]}
        me = conn.execute("SELECT fault_type FROM incidents WHERE plan_id = ?", (view.plan_id,)).fetchone()
        rows = conn.execute("SELECT incident_id, fault_type, evidence_json FROM incidents WHERE node_id = ? AND plan_id IS NULL "
                            "AND status IN ('open', 'diagnosing')", (view.node_id,)).fetchall()
        for r in rows:
            rule = (_loads(r["evidence_json"]) or {}).get("rule")
            if not me or r["fault_type"] != me["fault_type"] or rule not in cleared:
                continue
            conn.execute("UPDATE incidents SET status = 'resolved', closed_at = ?, updated_at = ? WHERE incident_id = ?",
                         (stamp, stamp, r["incident_id"]))
            self.audit(conn, ts=stamp, incident_id=r["incident_id"], trace_id=view.plan_id, actor="controller", event_type="incident_closed",
                       plan_id=view.plan_id, reason=f"同一根因（{r['fault_type']}）已由 {view.incident_id} 的方案 {view.plan_id} 修复，"
                                                   f"验收复跑探针确认规则 {rule} 不再点亮，一并关闭",
                       payload_json={"event": "resolved_with_plan", "by_incident": view.incident_id, "rule": rule})

    def record_rollback_step(self, view: PlanView, step_no: int | None, command: str, exit_code: int, stdout: str, stderr: str,
                             duration_ms: int, kind: str) -> None:
        conn = self._open()
        try:
            self.audit(conn, incident_id=view.incident_id, trace_id=view.plan_id, actor="safety", event_type="rollback",
                       plan_id=view.plan_id, step_no=step_no, command=command, exit_code=exit_code, stdout=stdout, stderr=stderr,
                       duration_ms=duration_ms, snapshot_id=view.snapshot_id, payload_json={"event": kind})
        finally:
            conn.close()

    def finish_rollback(self, view: PlanView, restored: bool, diff: list[str], trigger: str, pack: dict[str, Any]) -> None:
        conn = self._open()
        try:
            with self.db.write_tx(conn):
                stamp = _iso()
                conn.execute("UPDATE incidents SET rolled_back = 1, rollback_restored = ?, handoff_json = ?, status = 'rolled_back', "
                             "closed_at = ?, updated_at = ? WHERE plan_id = ?", (1 if restored else 0, _dumps(pack), stamp, stamp, view.plan_id))
                self.audit(conn, ts=stamp, incident_id=view.incident_id, trace_id=view.plan_id, actor="safety", event_type="rollback",
                           plan_id=view.plan_id, snapshot_id=view.snapshot_id,
                           decision="passed" if restored else "failed",
                           reason=("已回滚到执行前快照，转人工复核" if restored else "已回滚，但与执行前快照仍有差异，转人工复核") + f"（触发：{trigger}）",
                           payload_json={"event": "rollback_done", "restored": restored, "diff": diff, "trigger": trigger})
        finally:
            conn.close()

    def note(self, view: PlanView, reason: str, payload: dict[str, Any], actor: str = "controller") -> None:
        conn = self._open()
        try:
            self.audit(conn, incident_id=view.incident_id, trace_id=view.plan_id, actor=actor, event_type="note",
                       plan_id=view.plan_id, reason=reason, payload_json=payload)
        finally:
            conn.close()


# ----- 演示台只读 -----


def list_plans(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    conn = db.open_ro()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT incident_id, node_id, status, fault_type, root_cause, plan_id, plan_json, approval_state, approver, approval_reason, "
            "approval_requested_at, approval_decided_at, snapshot_id, executed_at, verify_passed, rolled_back, rollback_restored, closed_at "
            f"FROM incidents WHERE plan_id IS NOT NULL ORDER BY {db.ts_order('approval_requested_at')} DESC LIMIT ?", (limit,)).fetchall()
    except db.errors:
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["plan"] = _loads(d.pop("plan_json")) or {}
        out.append(d)
    return out
