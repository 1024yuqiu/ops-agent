"""诊断结论落库与查询（二期第 3 单）：只用既有两张表与既有枚举，不改 DDL。

写入口径：
- 每次工具调用（含重试的每一次尝试）一行 audit_log：event_type=tool_call，actor=diagnosis_agent，trace_id=诊断号，
  tool_name / tool_args_json / tool_status / tool_result_json（工具返回原文）/ duration_ms，payload_json 记调用序号与第几次尝试。
- 诊断开始：事故 open → diagnosing（生命周期「已确认」，诊断 Agent 从此态接手），写 audit_log note（event=diagnosis_started）。
- 诊断结论：一行 audit_log diagnosis_concluded，payload_json 是完整结论（根因、证据链、SOP 引用、处置方向、置信说明）。
  这是诊断结论的正本：审计表只追加，多次诊断各留一版，取最新一版展示。
- 事故表只写摘要列：fault_type、root_cause、sop_refs_json、auto_fixable。evidence_json 不动——它是巡检/告警写的告警证据，
  同源告警合并时会被整体刷新，诊断证据链放进去会被冲掉。
- 处置方向为转人工：事故状态推进到 handoff，handoff_json 写证据包（与 MCP EvidencePack 同形），closed_at 记落档时间，
  另写一行 audit_log handoff。其余结论事故保持 diagnosing（等三期方案生成；未见异常的由人工关闭）。
- 事故在诊断期间被人工关闭或改了状态：结论照样写审计，事故表不动。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from opsagent.config import Settings
from opsagent.notify import Notifier, NotifyMessage
from opsagent.store.sql import Conn, Database

_BUSY_TIMEOUT_S = 10.0
_IN_FLIGHT_S = 600  # 同一事故已有诊断开始、10 分钟内未出结论，视为在进行中，拒绝并发诊断；超过视为中断的残留
_DB_TO_LEVEL = {"critical": "critical", "major": "warning", "minor": "warning", "info": "warning"}


class StoreError(Exception):
    pass


def _iso(dt: datetime | None = None) -> str:
    dt = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


class DiagnosisStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db_path = Path(settings.db_path)
        self.db = Database(settings)  # 三期：经适配层按 OPSAGENT_DB_ENGINE 选 SQLite / MySQL / PostgreSQL
        self.notifier = Notifier.from_settings(settings)  # 转人工结论落库后发一条；None = 不通知

    def _connect(self) -> Conn:
        return self.db.open()

    @staticmethod
    def _audit(conn: Conn, **cols: Any) -> int:
        cols.setdefault("ts", _iso())
        cols.setdefault("actor", "diagnosis_agent")
        return int(conn.insert("audit_log", cols, "audit_id"))

    # ----- 读事故 -----

    def load_incident(self, incident_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise StoreError(f"没有这个事故：{incident_id}")
        ev = json.loads(row["evidence_json"] or "{}")
        return {"incident_id": row["incident_id"], "node_id": row["node_id"], "status": row["status"],
                "rule": ev.get("rule"), "title": ev.get("title"), "summary": ev.get("summary"),
                "level": _DB_TO_LEVEL.get(row["severity"], row["severity"]),
                "first_seen": ev.get("first_seen") or row["detected_at"],
                "items": [i for i in ev.get("items", []) if isinstance(i, dict)]}

    # ----- 写 -----

    def begin(self, incident_id: str, diagnosis_id: str) -> str:
        """诊断接手：open → diagnosing；已是 diagnosing 不变。返回接手前的状态。"""
        conn = self._connect()
        db = self.db
        try:
            with db.write_tx(conn):
                row = conn.execute("SELECT status FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
                if row is None:
                    raise StoreError(f"没有这个事故：{incident_id}")
                status = row["status"]
                if status not in ("open", "diagnosing"):
                    raise StoreError(f"事故 {incident_id} 状态为 {status}，不能诊断")
                cutoff = _iso(datetime.now(timezone.utc) - timedelta(seconds=_IN_FLIGHT_S))
                running = conn.execute(
                    "SELECT s.trace_id FROM audit_log s WHERE s.incident_id = ? AND s.event_type = 'note' AND s.actor = 'diagnosis_agent' "
                    f"AND {db.json_text('s.payload_json', 'event')} = 'diagnosis_started' "
                    f"AND {db.ts_order('s.ts')} > {db.ts_order('?')} AND NOT EXISTS (SELECT 1 FROM audit_log c WHERE c.trace_id = s.trace_id "
                    "AND c.event_type = 'diagnosis_concluded') ORDER BY s.audit_id DESC LIMIT 1",
                    (incident_id, cutoff)).fetchone()
                if running:
                    raise StoreError(f"事故 {incident_id} 已有诊断 {running['trace_id']} 在进行中（{_IN_FLIGHT_S // 60} 分钟内未出结论），不并发诊断")
                now = _iso()
                if status == "open":
                    conn.execute("UPDATE incidents SET status = 'diagnosing', updated_at = ? WHERE incident_id = ?", (now, incident_id))
                self._audit(conn, ts=now, incident_id=incident_id, trace_id=diagnosis_id, event_type="note",
                            reason="诊断 Agent 接手", payload_json=_dumps({"event": "diagnosis_started", "diagnosis_id": diagnosis_id,
                                                                         "from": status, "to": "diagnosing"}))
            return status
        finally:
            conn.close()

    def recorder(self, diagnosis_id: str, incident_id: str | None):
        """返回给 Ctx 用的回调：每次工具调用尝试写一行 tool_call 审计，返回 audit_id。"""

        def record(call: Any, attempt: int, result: dict[str, Any], status: str, duration_ms: int) -> int:
            conn = self._connect()
            try:
                return self._audit(conn, incident_id=incident_id, trace_id=diagnosis_id, event_type="tool_call",
                                   tool_name=call.tool, tool_args_json=_dumps(call.args),
                                   tool_status=status if status in ("ok", "not_implemented", "rejected", "error") else "error",
                                   tool_result_json=_dumps(result), duration_ms=max(0, duration_ms),
                                   payload_json=_dumps({"call_id": call.call_id, "attempt": attempt}))
            finally:
                conn.close()

        return record

    def conclude(self, diag: dict[str, Any]) -> str | None:
        """写诊断结论；有事故时更新事故摘要列与状态。返回事故的新状态（无事故为 None）。"""
        incident_id = diag.get("incident_id")
        direction = diag["disposition"]["direction"]
        handoff_notice: NotifyMessage | None = None
        conn = self._connect()
        try:
            with self.db.write_tx(conn):
                now = _iso()
                new_status = None
                if incident_id:
                    row = conn.execute("SELECT status, severity FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
                    current = row["status"] if row else None
                    if current == "diagnosing":
                        refs = [r["doc_id"] for r in diag["sop_refs"]]
                        auto = 1 if direction == "auto_fix" else 0 if direction == "handoff" else None
                        if direction == "handoff":
                            conn.execute(
                                "UPDATE incidents SET status = 'handoff', fault_type = ?, root_cause = ?, sop_refs_json = ?, auto_fixable = ?, "
                                "handoff_json = ?, closed_at = ?, updated_at = ? WHERE incident_id = ?",
                                (diag["fault_type"], diag["handoff"]["root_cause"], _dumps(refs), auto, _dumps(diag["handoff"]),
                                 now, now, incident_id))
                            self._audit(conn, ts=now, incident_id=incident_id, trace_id=diag["diagnosis_id"], event_type="handoff",
                                        reason=diag["disposition"].get("handoff_trigger"), payload_json=_dumps(diag["handoff"]))
                            new_status = "handoff"
                            handoff_notice = NotifyMessage("handoff", incident_id, diag["node_id"], diag["rule"],
                                                           _DB_TO_LEVEL.get(row["severity"], "warning"), diag["handoff"]["summary"],
                                                           diag["handoff"]["root_cause"])
                        else:
                            conn.execute(
                                "UPDATE incidents SET fault_type = ?, root_cause = ?, sop_refs_json = ?, auto_fixable = ?, updated_at = ? "
                                "WHERE incident_id = ?",
                                (diag["fault_type"], diag["root_cause"], _dumps(refs), auto, now, incident_id))
                            new_status = "diagnosing"
                    else:
                        new_status = current
                        self._audit(conn, ts=now, incident_id=incident_id if row else None, trace_id=diag["diagnosis_id"],
                                    event_type="note", reason=f"诊断期间事故状态已变为 {current}，结论只记审计、不改事故",
                                    payload_json=_dumps({"event": "diagnosis_not_applied", "status": current}))
                diag["incident_status_after"] = new_status
                self._audit(conn, ts=now, incident_id=incident_id, trace_id=diag["diagnosis_id"], event_type="diagnosis_concluded",
                            reason=f"{diag['verdict_cn']}；{diag['disposition']['direction_cn']}", payload_json=_dumps(diag))
        finally:
            conn.close()
        if handoff_notice is not None and self.notifier is not None:  # 提交后再发；失败只记日志与审计
            self.notifier.notify(handoff_notice, actor="diagnosis_agent", trace_id=diag["diagnosis_id"])
        return new_status


# ----- 读（只读连接，库或表不存在时返回空） -----
# target：Database（按配置的引擎）或 SQLite 库文件路径（旧调用方式）。


def _query(target: Database | Path | str, sql: str, params: tuple = (), one: bool = False) -> Any:
    db = Database.resolve(target)
    conn = db.open_ro()
    if conn is None:
        return None if one else []
    try:
        cur = conn.execute(sql, params)
        return cur.fetchone() if one else cur.fetchall()
    except db.errors:
        return None if one else []
    finally:
        conn.close()


def latest_diagnosis(target: Database | Path | str, incident_id: str) -> dict[str, Any] | None:
    row = _query(target, "SELECT payload_json FROM audit_log WHERE incident_id = ? AND event_type = 'diagnosis_concluded' "
                         "ORDER BY audit_id DESC LIMIT 1", (incident_id,), one=True)
    return json.loads(row["payload_json"]) if row else None


def diagnosis_by_id(target: Database | Path | str, diagnosis_id: str) -> dict[str, Any] | None:
    row = _query(target, "SELECT payload_json FROM audit_log WHERE trace_id = ? AND event_type = 'diagnosis_concluded' "
                         "ORDER BY audit_id DESC LIMIT 1", (diagnosis_id,), one=True)
    return json.loads(row["payload_json"]) if row else None


def diagnosis_briefs(target: Database | Path | str) -> dict[str, dict[str, Any]]:
    """每个事故最近一次诊断的摘要（演示台事故列表用）。"""
    rows = _query(target,
                  "SELECT a.incident_id, a.payload_json, (SELECT COUNT(*) FROM audit_log b WHERE b.incident_id = a.incident_id "
                  "AND b.event_type = 'diagnosis_concluded') AS n FROM audit_log a WHERE a.audit_id IN ("
                  "SELECT MAX(audit_id) FROM audit_log WHERE event_type = 'diagnosis_concluded' AND incident_id IS NOT NULL GROUP BY incident_id)")
    out = {}
    for r in rows or []:
        d = json.loads(r["payload_json"])
        out[r["incident_id"]] = {"diagnosis_id": d["diagnosis_id"], "verdict": d["verdict"], "verdict_cn": d["verdict_cn"],
                                 "fault_type": d["fault_type"], "root_cause": d["root_cause"],
                                 "direction": d["disposition"]["direction"], "direction_cn": d["disposition"]["direction_cn"],
                                 "confidence": d["confidence"]["level"], "finished_at": d["finished_at"], "count": int(r["n"])}
    return out


def tool_call_rows(target: Database | Path | str, diagnosis_id: str) -> list[dict[str, Any]]:
    """某次诊断的全部工具调用审计行（含工具返回原文），按写入顺序。"""
    rows = _query(target, "SELECT audit_id, ts, incident_id, tool_name, tool_args_json, tool_status, tool_result_json, duration_ms, "
                          "payload_json FROM audit_log WHERE trace_id = ? AND event_type = 'tool_call' ORDER BY audit_id", (diagnosis_id,))
    return [dict(r) for r in rows or []]


def incident_row(target: Database | Path | str, incident_id: str) -> dict[str, Any] | None:
    row = _query(target, "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,), one=True)
    if row is None:
        return None
    d = {k: v for k, v in dict(row).items() if not k.startswith("ux_")}  # MySQL 译本的去重辅助生成列不外露
    for k in ("evidence_json", "sop_refs_json", "handoff_json", "plan_json", "verify_result_json"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d
