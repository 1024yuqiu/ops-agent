"""事故/告警写入路径（二期第 1 单）：巡检与 Webhook 共用，落 incidents 与 audit_log 两张既有表。

不改 DDL。告警与事故的对应关系：
- 一个「告警」= 同一节点 + 同一规则（dedup_key = "<node_id>:<rule>"）的一串重复发现；它在库里就是一行 incidents，
  alert_count 记重复次数。DDL 的唯一索引 ux_incidents_open_dedup 保证同一去重键在未闭环期间只有一行。
- 首次/最近发现时间、规则名、标题、证据摘要存 evidence_json（见下），首次发现时间同时是 detected_at。
- 级别：对外 critical/warning；库内 severity 枚举为 critical/major/minor/info，映射 warning → major。
- 生命周期（不新增枚举，复用既有状态）：open = 新建；diagnosing = 已确认（值班已接手，后续诊断 Agent 从此态继续）；
  resolved / dismissed = 已关闭（本单只有人工关闭，落 dismissed；resolved 留给验收通过的自动修复）。

去重口径（时间窗 OPSAGENT_ALERT_DEDUP_WINDOW_S，默认 1800 秒）：
- 同一去重键有未闭环事故，且「新发现时刻 − 最近发现时刻 ≤ 时间窗」→ 合并：alert_count + 1，最近发现时间刷新，
  证据换成最新一次，级别只升不降。写 audit_log alert_deduped。
- 间隔超过时间窗（故障消失又复现，或巡检停过很久）→ 视为新一轮：旧事故保留原状态等人处理，其 dedup_key 改为
  "<原键>#retired:<事故号>" 退出去重，另开新事故。写 audit_log note。
- 已闭环的事故不参与合并，再次触发就是新事故。
- 查找与写入在同一个 BEGIN IMMEDIATE 事务里；跨进程并发时，后到的等锁（busy_timeout 10 秒）。

evidence_json 结构：
  {"kind": "alert", "rule", "level", "title", "summary", "first_seen", "last_seen",
   "items": [{"kind", "ref", "summary"}, ...]}      # items 与 MCP EvidencePack.evidence 同形
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from opsagent.config import Settings
from opsagent.notify import Notifier, NotifyMessage
from opsagent.nodes.model import iso, parse_iso
from opsagent.store.sql import Conn, Database, Row

LEVELS = ("critical", "warning")
SOURCES = ("patrol", "alert")
LEVEL_TO_DB = {"critical": "critical", "warning": "major"}
DB_TO_LEVEL = {"critical": "critical", "major": "warning", "minor": "warning", "info": "warning"}
CLOSED_STATUSES = ("resolved", "dismissed")  # 与 DDL 的去重索引、演示台同口径
_BUSY_STATUSES = ("executing", "verifying")  # 方案执行中 / 验收未通过待回滚：不许人工关闭（关了就回滚不了）
LIFECYCLE = {"open": "new", "diagnosing": "acknowledged", "resolved": "closed", "dismissed": "closed"}
LIFECYCLE_CN = {"new": "新建", "acknowledged": "已确认", "closed": "已关闭", "in_progress": "处置中"}
_BUSY_TIMEOUT_S = 10.0


def lifecycle(status: str) -> str:
    """库内状态 → 生命周期：new / acknowledged / closed；二期才有的中间状态统一为 in_progress。"""
    return LIFECYCLE.get(status, "in_progress")


def dedup_key(node_id: str, rule: str) -> str:
    return f"{node_id}:{rule}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class IncidentError(Exception):
    """调用不合规（未知事故号、状态不允许等）。"""


@dataclass(frozen=True)
class AlertInput:
    node_id: str
    rule: str
    level: str  # critical / warning
    title: str
    items: tuple[dict[str, str], ...] = ()  # [{kind, ref, summary}]，证据摘要
    source: str = "patrol"  # patrol / alert（Webhook）
    seen_at: datetime | None = None
    trace_id: str | None = None
    summary: str = ""

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise IncidentError(f"级别只能是 {'/'.join(LEVELS)}，收到 {self.level!r}")
        if self.source not in SOURCES:
            raise IncidentError(f"来源只能是 {'/'.join(SOURCES)}，收到 {self.source!r}")
        if not self.node_id.strip() or not self.rule.strip():
            raise IncidentError("节点与规则不能为空")


@dataclass(frozen=True)
class RaiseResult:
    incident_id: str
    created: bool  # True 新开事故；False 并入已有事故
    alert_count: int
    level: str
    status: str
    retired: str | None = None  # 本次因超时间窗而退出去重的旧事故号


class IncidentStore:
    def __init__(self, db_path: Path | str, window_s: int, clock: Callable[[], datetime] = _now,
                 settings: Settings | None = None, notifier: Notifier | None = None, db: Database | None = None) -> None:
        self.db_path = Path(db_path)
        # 库经适配层打开（三期：SQLite / MySQL / PostgreSQL 按 OPSAGENT_DB_ENGINE 切换；SQLite 时 db_path 即库文件）
        self.db = db or (Database(settings, db_path) if settings is not None else None)
        self.notifier = notifier  # 通知出口；None = 不通知。新事故建好后发一条，失败只记日志与审计
        self.window = timedelta(seconds=window_s)
        self.clock = clock
        self._settings = settings

    @classmethod
    def from_settings(cls, settings: Settings, clock: Callable[[], datetime] = _now) -> IncidentStore:
        return cls(settings.db_path, settings.alert_dedup_window_s, clock, settings, Notifier.from_settings(settings))

    # ----- 连接 -----

    def _connect(self) -> Conn:
        if self.db is None:
            raise IncidentError("未绑定 Settings，无法建库")
        return self.db.open()  # 首次打开时建表（幂等）

    # ----- 写：告警入库（去重） -----

    def raise_alert(self, alert: AlertInput) -> RaiseResult:
        seen = alert.seen_at or self.clock()
        seen_s = iso(seen)
        key = dedup_key(alert.node_id, alert.rule)
        conn = self._connect()
        try:
            with self.db.write_tx(conn):
                result = self._raise_locked(conn, alert, key, seen, seen_s)
        finally:
            conn.close()
        if result.created and self.notifier is not None:  # 事务已提交、连接已释放后再发，通知不占库锁
            self.notifier.notify(NotifyMessage("incident_opened", result.incident_id, alert.node_id, alert.rule, alert.level,
                                               alert.summary or alert.title), actor="patrol", trace_id=alert.trace_id)
        return result

    def _raise_locked(self, conn: Conn, alert: AlertInput, key: str, seen: datetime,
                      seen_s: str) -> RaiseResult:
        row = conn.execute(
            "SELECT incident_id, severity, status, alert_count, evidence_json, detected_at FROM incidents "
            "WHERE dedup_key = ? AND status NOT IN ('resolved', 'dismissed')", (key,)).fetchone()
        retired: str | None = None
        if row is not None:
            ev = json.loads(row["evidence_json"] or "{}")
            last_seen = parse_iso(ev.get("last_seen") or row["detected_at"])
            if seen - last_seen <= self.window:
                return self._merge(conn, alert, row, ev, seen_s)
            retired = row["incident_id"]
            conn.execute("UPDATE incidents SET dedup_key = ? WHERE incident_id = ?", (f"{key}#retired:{retired}", retired))
            self._audit(conn, retired, alert.trace_id, "note", seen_s, "超出去重时间窗，退出去重，同一规则再次出现按新事故处理",
                        {"event": "dedup_retired", "dedup_key": key, "last_seen": ev.get("last_seen"),
                         "window_s": int(self.window.total_seconds())})
        return self._create(conn, alert, key, seen, seen_s, retired)

    def _evidence(self, alert: AlertInput, first_seen: str, last_seen: str) -> str:
        return json.dumps({
            "kind": "alert", "rule": alert.rule, "level": alert.level, "title": alert.title, "summary": alert.summary,
            "first_seen": first_seen, "last_seen": last_seen, "items": list(alert.items),
        }, ensure_ascii=False)

    def _create(self, conn: Conn, alert: AlertInput, key: str, seen: datetime, seen_s: str,
                retired: str | None) -> RaiseResult:
        prefix = f"INC-{seen.astimezone(timezone.utc):%Y%m%d}-"
        last = conn.execute("SELECT MAX(incident_id) FROM incidents WHERE incident_id LIKE ?", (prefix + "%",)).fetchone()[0]
        incident_id = prefix + f"{(int(last[len(prefix):]) + 1) if last else 1:04d}"
        conn.execute(
            "INSERT INTO incidents (incident_id, node_id, source, severity, dedup_key, alert_count, status, "
            "evidence_json, detected_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 'open', ?, ?, ?, ?)",
            (incident_id, alert.node_id, alert.source, LEVEL_TO_DB[alert.level], key,
             self._evidence(alert, seen_s, seen_s), seen_s, seen_s, seen_s))
        self._audit(conn, incident_id, alert.trace_id, "alert_received", seen_s, None, self._payload(alert, 1))
        self._audit(conn, incident_id, alert.trace_id, "incident_opened", seen_s, None, self._payload(alert, 1))
        return RaiseResult(incident_id, True, 1, alert.level, "open", retired)

    def _merge(self, conn: Conn, alert: AlertInput, row: Row, ev: dict[str, Any],
               seen_s: str) -> RaiseResult:
        incident_id = row["incident_id"]
        count = row["alert_count"] + 1
        level = alert.level
        if DB_TO_LEVEL[row["severity"]] == "critical":  # 级别只升不降
            level = "critical"
        merged = AlertInput(alert.node_id, alert.rule, level, alert.title or ev.get("title", ""), alert.items,
                            alert.source, None, alert.trace_id, alert.summary)
        first_seen = ev.get("first_seen") or row["detected_at"]
        conn.execute(
            "UPDATE incidents SET alert_count = ?, severity = ?, evidence_json = ?, updated_at = ? WHERE incident_id = ?",
            (count, LEVEL_TO_DB[level], self._evidence(merged, first_seen, seen_s), seen_s, incident_id))
        self._audit(conn, incident_id, alert.trace_id, "alert_deduped", seen_s, None, self._payload(merged, count))
        return RaiseResult(incident_id, False, count, level, row["status"])

    @staticmethod
    def _payload(alert: AlertInput, count: int) -> dict[str, Any]:
        return {"node_id": alert.node_id, "rule": alert.rule, "level": alert.level, "title": alert.title,
                "source": alert.source, "alert_count": count, "items": list(alert.items)}

    @staticmethod
    def _audit(conn: Conn, incident_id: str | None, trace_id: str | None, event_type: str, ts: str,
               reason: str | None, payload: dict[str, Any], actor: str = "patrol") -> None:
        conn.execute(
            "INSERT INTO audit_log (ts, incident_id, trace_id, actor, event_type, reason, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, incident_id, trace_id, actor, event_type, reason, json.dumps(payload, ensure_ascii=False)))

    # ----- 写：生命周期（命令行用；演示台只读） -----

    def acknowledge(self, incident_id: str, who: str = "oncall") -> str:
        """新建 → 已确认（status = diagnosing）。已确认再确认视为幂等；已关闭不能确认。"""
        return self._transition(incident_id, "ack", who)

    def close(self, incident_id: str, reason: str, who: str = "oncall") -> str:
        """未关闭且不在执行/验收中 → 已关闭（status = dismissed，人工关闭）。已关闭再关闭报错；executing / verifying 不许关。必须写理由。"""
        if not reason.strip():
            raise IncidentError("关闭事故必须写理由")
        return self._transition(incident_id, "close", who, reason.strip())

    def _transition(self, incident_id: str, action: str, who: str, reason: str | None = None) -> str:
        now_s = iso(self.clock())
        conn = self._connect()
        try:
            with self.db.write_tx(conn):
                row = conn.execute("SELECT status FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
                if row is None:
                    raise IncidentError(f"没有这个事故：{incident_id}")
                status = row["status"]
                if status in CLOSED_STATUSES:
                    raise IncidentError(f"事故 {incident_id} 已关闭（{status}），不能再{'确认' if action == 'ack' else '关闭'}")
                if action == "close" and status in _BUSY_STATUSES:
                    raise IncidentError(f"事故 {incident_id} 正在{'执行方案' if status == 'executing' else '验收'}（{status}），"
                                        "不能人工关闭：等执行控制器验收关闭或自动回滚结束后再处理，避免节点停在改了一半的状态")
                if action == "ack":
                    if status == "open":
                        conn.execute("UPDATE incidents SET status = 'diagnosing', updated_at = ? WHERE incident_id = ?",
                                     (now_s, incident_id))
                        self._audit(conn, incident_id, None, "note", now_s, "值班确认事故", {"event": "acknowledged", "by": who},
                                    actor="oncall")
                    new = "diagnosing" if status == "open" else status
                else:
                    conn.execute("UPDATE incidents SET status = 'dismissed', closed_at = ?, updated_at = ? WHERE incident_id = ?",
                                 (now_s, now_s, incident_id))
                    self._audit(conn, incident_id, None, "incident_closed", now_s, reason, {"by": who, "from": status},
                                actor="oncall")
                    new = "dismissed"
            return new
        finally:
            conn.close()


# ----- 读（只读连接，库或表不存在时返回空） -----


def _list_sql(db: Database) -> str:
    return ("SELECT incident_id, node_id, source, severity, status, fault_type, root_cause, approval_state, alert_count, "
            "dedup_key, detected_at, closed_at, updated_at, evidence_json FROM incidents "
            f"ORDER BY {db.ts_order('detected_at')} DESC, incident_id DESC LIMIT ?")


def _shape(r: Row) -> dict[str, Any]:
    ev: dict[str, Any] = {}
    if r["evidence_json"]:
        try:
            ev = json.loads(r["evidence_json"])
        except ValueError:
            ev = {}
    d = {k: r[k] for k in r.keys() if k not in ("evidence_json", "dedup_key")}
    life = lifecycle(r["status"])
    d.update(
        open=r["status"] not in CLOSED_STATUSES,
        lifecycle=life, lifecycle_cn=LIFECYCLE_CN[life],
        level=DB_TO_LEVEL.get(r["severity"], r["severity"]),
        rule=ev.get("rule"), title=ev.get("title"),
        first_seen=ev.get("first_seen") or r["detected_at"], last_seen=ev.get("last_seen") or r["detected_at"],
        evidence_summary=[i.get("summary", "") for i in ev.get("items", []) if isinstance(i, dict)],
    )
    return d


def list_incidents(target: Database | Path | str, limit: int = 200) -> list[dict[str, Any]]:
    """target：Database（按配置的引擎）或 SQLite 库文件路径（旧调用方式）。"""
    db = Database.resolve(target)
    conn = db.open_ro()
    if conn is None:
        return []
    try:
        return [_shape(r) for r in conn.execute(_list_sql(db), (limit,)).fetchall()]
    except db.errors:  # 库在但还没建表
        return []
    finally:
        conn.close()
