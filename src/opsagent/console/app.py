"""演示台后端：标准库 http.server 提供静态页与 JSON 接口（单机演示，不引 Web 框架）。

启动：`uv run ops-agent-web`（或 `uv run python -m opsagent.console.app`），默认 http://127.0.0.1:8780/

页面（static/ 下的静态壳，数据全部由前端调接口取，页面里不含任何写死的节点数据）：
  /                 节点总览        /node/<id>   单节点详情
  /scenarios        场景控制区      /incidents   事故列表
  /report           成绩单（四期：读 results/eval-report.json，与评测报告、README 同源）

只读接口：
  GET /healthz                  存活检查
  GET /api/nodes                4 台节点的探针结论、服务数、卷使用率、未闭环事故数
  GET /api/nodes/<id>           单节点详情
  GET /api/scenarios            12 个场景与未复位的注入记录
  GET /api/incidents            事故库现有事故，含巡检/Webhook 产生的事故与告警计数、首次/最近发现时间、证据摘要、生命周期，
                                以及最近一次诊断摘要（diagnosis：结论、故障类型、根因、建议方向；没诊断过为 null）
                                （库或表不存在时为空列表；事故页只读，状态流转走命令行 opsagent.agent.incident_cli）
  GET /api/incidents/<事故号>   单个事故 + 最近一次诊断全文（根因、证据链、SOP 引用、建议方向、置信说明）+ 工具调用清单
                                （诊断走命令行 opsagent.agent.diagnosis，页面只读展示）
写接口（场景控制区与审批页用）：
  POST /api/scenarios/<Sxx>/inject    注入（请求体可带 {"variant": "<演示变体>"}，变体在 content/demo/demo-script.json）
  POST /api/reset                     一键复位
  POST /api/incidents/<事故号>/propose  对「可自动修」的诊断结论生成修复方案并提交审批（三期）
  POST /api/plans/<方案号>/approve     审批人批准（{"approver": "陈默"}）；批准后后台跑执行控制器（经 MCP，过审批门禁与安全过滤）
  POST /api/plans/<方案号>/reject      审批人驳回（{"approver": "陈默", "reason": "必填"}）
三期只读接口：GET /api/plans（方案列表）、GET /api/plans/<方案号>（方案全文、事故状态、执行与回滚审计）；页面 /approvals。
  例外说明：这两个 GET 会先把已超时的待批方案作废并留痕（系统动作，与 MCP approval_status 同口径），除此之外不写库。
四期只读接口：GET /api/scorecard（正式评测报告的指标、样本量、口径、逐场景汇总与各轮对照；无报告时 available=false）。
写接口要求请求头 X-Demo-Action: 1（浏览器跨站表单带不上），且服务只绑回环地址时才开放。

告警入口（企业接口 #4，给外部监控系统用，不走 X-Demo-Action）：
  POST /api/webhook/alert       接收告警 JSON，校验后生成事故并落库（同节点同规则在去重时间窗内合并），返回事故号
    载荷与状态码见 opsagent.agent.alerts 与 docs/architecture.md「告警入口」；
    要求 Content-Type: application/json（浏览器跨站表单发不出）；设了 OPSAGENT_WEBHOOK_TOKEN 就必须带 Bearer 令牌，
    没设令牌时只在服务绑回环地址时开放。

数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import hmac
import json
import re
import sys
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from opsagent.agent.alerts import PayloadError, parse_webhook
from opsagent.config import Settings, load_settings
from opsagent.nodes.injector import AlreadyInjected, Injector, InjectorError
from opsagent.nodes.model import NodeState
from opsagent.nodes.probe import HealthReport, evaluate
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError
from opsagent.store.diagnoses import diagnosis_briefs, incident_row, latest_diagnosis, tool_call_rows
from opsagent.store.incidents import LIFECYCLE_CN, IncidentError, IncidentStore, lifecycle, list_incidents
from opsagent.store.sql import Database

DISCLAIMER = "数据均为虚构，仅做演示用途"
STATIC_DIR = Path(__file__).resolve().parent / "static"
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_MAX_WEBHOOK_BYTES = 65536
_PAGES = {"/": "index.html", "/scenarios": "scenarios.html", "/incidents": "incidents.html", "/report": "report.html",
          "/approvals": "approvals.html"}
_ASSETS = {"/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
           "/static/style.css": ("style.css", "text/css; charset=utf-8")}
_NODE_PAGE = re.compile(r"^/node/([A-Za-z0-9_.-]+)$")
_API_NODE = re.compile(r"^/api/nodes/([A-Za-z0-9_.-]+)$")
_API_INJECT = re.compile(r"^/api/scenarios/([A-Za-z0-9_.-]+)/inject$")
_API_INCIDENT = re.compile(r"^/api/incidents/([A-Za-z0-9_.-]+)$")
_API_PROPOSE = re.compile(r"^/api/incidents/([A-Za-z0-9_.-]+)/propose$")
_API_PLAN = re.compile(r"^/api/plans/(PLAN-[A-Za-z0-9-]+)$")
_API_DECIDE = re.compile(r"^/api/plans/(PLAN-[A-Za-z0-9-]+)/(approve|reject)$")
APPROVERS = ("陈默",)  # 审批人演示角色（设定集：技术中心运维部负责人）


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- 数据层（只读，直接读节点状态文件与事故库） ----------


class DemoData:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = NodeStore.from_settings(settings)
        self.injector = Injector.from_settings(settings)
        self.incident_store = IncidentStore.from_settings(settings)
        self.db = Database(settings)  # 读事故/审计：按 OPSAGENT_DB_ENGINE 选引擎（三期，企业接口 #1）
        self._running: set[str] = set()  # 后台执行中的方案

    # 事故库只读打开：不存在就是空态，不替它建库（只有 Webhook 入口写库，且经 IncidentStore）
    def incidents(self) -> list[dict[str, Any]]:
        rows = list_incidents(self.db)
        briefs = diagnosis_briefs(self.db)
        for r in rows:
            r["diagnosis"] = briefs.get(r["incident_id"])
        return rows

    def incident(self, incident_id: str) -> dict[str, Any]:
        """单个事故 + 最近一次诊断结论（根因、证据链、SOP 引用、建议方向、置信说明）+ 该次诊断的工具调用清单。只读。"""
        row = incident_row(self.db, incident_id)
        if row is None:
            raise HttpError(404, f"没有这个事故：{incident_id}")
        ev = row.get("evidence_json") if isinstance(row.get("evidence_json"), dict) else {}
        life = lifecycle(row["status"])
        incident = {k: row.get(k) for k in ("incident_id", "node_id", "source", "severity", "status", "fault_type", "root_cause",
                                            "auto_fixable", "alert_count", "detected_at", "closed_at", "updated_at",
                                            "plan_id", "approval_state", "rolled_back", "rollback_restored")}
        incident.update(lifecycle=life, lifecycle_cn=LIFECYCLE_CN[life], rule=ev.get("rule"), title=ev.get("title"),
                        sop_refs=row.get("sop_refs_json"), handoff=row.get("handoff_json"),
                        alert_evidence=[i.get("summary", "") for i in ev.get("items", []) if isinstance(i, dict)])
        diag = latest_diagnosis(self.db, incident_id)
        calls = []
        if diag:
            for c in tool_call_rows(self.db, diag["diagnosis_id"]):
                calls.append({"audit_id": c["audit_id"], "ts": c["ts"], "tool": c["tool_name"],
                              "args": json.loads(c["tool_args_json"] or "{}"), "status": c["tool_status"], "duration_ms": c["duration_ms"]})
        return {"disclaimer": DISCLAIMER, "incident": incident, "diagnosis": diag, "tool_calls": calls}

    def _open_by_node(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for inc in self.incidents():
            if inc["open"]:
                counts[inc["node_id"]] = counts.get(inc["node_id"], 0) + 1
        return counts

    def _load_all(self) -> dict[str, tuple[NodeState, HealthReport]]:
        if not self.store.is_initialized():
            raise HttpError(HTTPStatus.SERVICE_UNAVAILABLE,
                            "节点状态尚未初始化：先运行 uv run python scripts/inject_fault.py --reset")
        now = self.store.clock()
        out = {}
        for node_id in self.store.node_ids:
            state = self.store.load(node_id)
            out[node_id] = (state, evaluate(state, now))
        return out

    @staticmethod
    def _report_json(rep: HealthReport) -> dict[str, Any]:
        return {
            "status": rep.status,
            "summary": rep.summary(),
            "lit_rules": sorted({r.code for r in rep.blocking()}),
            "reasons": [{"code": r.code, "severity": r.severity, "subject": r.subject, "detail": r.detail}
                        for r in rep.reasons],
        }

    def nodes(self) -> dict[str, Any]:
        open_counts = self._open_by_node()
        nodes = []
        for node_id, (state, rep) in self._load_all().items():
            running = sum(1 for s in state.services.values() if s.state == "running")
            nodes.append({
                "node_id": node_id, "role": state.role, "description": state.description,
                "hosted_systems": state.hosted_systems,
                "status": rep.status,
                "services_total": len(state.services), "services_running": running,
                "volumes": [{"name": v.name, "mount": v.mount, "used_pct": v.used_pct} for v in state.volumes.values()],
                "max_volume_pct": max((v.used_pct for v in state.volumes.values()), default=0),
                "lit_rules": sorted({r.code for r in rep.blocking()}),
                "open_incidents": open_counts.get(node_id, 0),
                "updated_at": state.updated_at,
            })
        counts = {s: sum(1 for n in nodes if n["status"] == s) for s in ("healthy", "degraded", "down")}
        return {"disclaimer": DISCLAIMER, "nodes": nodes, "counts": counts, "active_injections": self.injector.active()}

    def node(self, node_id: str) -> dict[str, Any]:
        everything = self._load_all()
        if node_id not in everything:
            raise UnknownNodeError(node_id, self.store.node_ids)
        state, rep = everything[node_id]
        now = self.store.clock()
        services = []
        for s in state.services.values():
            services.append({
                "name": s.name, "kind": s.kind, "state": s.state, "port": s.port, "pid": s.pid,
                "run_as": s.run_as, "started_at": s.started_at,
                "http_status": state.current(f"http_status@{s.name}") if s.health_path else None,
                "response_ms": state.current(f"response_ms@{s.name}") if s.health_path else None,
                "last_exit": s.last_exit.model_dump() if s.last_exit else None,
            })
        node_metrics = {k: state.current(k) for k in ("cpu_pct", "mem_used_pct", "conn_count") if k in state.metrics}
        return {
            "disclaimer": DISCLAIMER,
            "node_id": node_id, "role": state.role, "description": state.description,
            "hosted_systems": state.hosted_systems, "updated_at": state.updated_at,
            "open_incidents": self._open_by_node().get(node_id, 0),
            "probe": self._report_json(rep),
            "services": services,
            "metrics": {
                "node": node_metrics, "conn_limit": state.conn_limit,
                "volumes": [{"name": v.name, "mount": v.mount, "total_gb": v.total_gb, "used_pct": v.used_pct,
                             "smart": v.smart.status} for v in state.volumes.values()],
                "certs": [{"name": c.name, "not_after": c.not_after, "days_left": state.cert_days_left(c.name, now)}
                          for c in state.certs.values()],
                "backups": [{"name": b.name, "last_result": b.last_result, "last_success_at": b.last_success_at}
                            for b in state.backups.values()],
                "dependencies": [{"name": d.name, "host": d.host, "port": d.port, "reachable": d.reachable}
                                 for d in state.dependencies.values()],
            },
            "logs": [r.model_dump() for r in state.logs[-20:]][::-1],
            "config": [{"key": k, "value": v} for k, v in state.config.items()],
        }

    def scenarios(self) -> dict[str, Any]:
        active = self.injector.active()
        items = []
        for sid, sc in self.injector.scenarios().items():
            items.append({
                "scenario_id": sid, "title": sc.title, "fault_type": sc.fault_type, "target_node": sc.target_node,
                "auto_fixable": sc.auto_fixable, "injected": sid in active,
                "injected_at": active.get(sid, {}).get("injected_at"),
            })
        return {"disclaimer": DISCLAIMER, "scenarios": items, "active": active, "demo": self.injector.demo_script(),
                "writable": self.writable, "cli_hint": "uv run python scripts/inject_fault.py --scenario <Sxx>"}

    @property
    def writable(self) -> bool:
        return self.settings.web_host in _LOOPBACK

    # ----- 写：只转调第 6 单注入器 -----

    def inject(self, scenario_id: str, variant: str | None = None) -> dict[str, Any]:
        self.store.ensure_initialized()
        res = self.injector.inject(scenario_id, variant)
        return {"disclaimer": DISCLAIMER, "scenario_id": scenario_id, "variant": variant, "node_id": res.scenario.target_node, "injected_at": res.injected_at,
                "status": res.report.status, "lit_rules": sorted({r.code for r in res.report.blocking()}),
                "mismatches": res.mismatches()}

    def reset(self) -> dict[str, Any]:
        self.store.ensure_initialized()
        reports = self.injector.reset()
        return {"disclaimer": DISCLAIMER, "statuses": {n: r.status for n, r in reports.items()}, "all_green": all(r.healthy for r in reports.values())}

    # ----- 四期：成绩单（与 results/eval-report.json 同源） -----

    def scorecard(self) -> dict[str, Any]:
        from opsagent.eval.report import RESULTS, scorecard_payload  # noqa: PLC0415

        path = RESULTS / "eval-report.json"  # 与 run_eval.py 写入的是同一个文件（按仓库根目录定位）
        if not path.exists():
            return {"disclaimer": DISCLAIMER, "available": False,
                    "message": "还没有正式评测结果：先运行 uv run python scripts/run_eval.py（全量一轮）"}
        try:
            return scorecard_payload(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HttpError(500, f"评测报告读取失败：{type(exc).__name__}: {exc}") from None

    # ----- 三期：方案、审批、执行 -----

    def plans(self) -> dict[str, Any]:
        from opsagent.store.remediation import RemediationError, RemediationStore, list_plans  # noqa: PLC0415

        items = list_plans(self.db)
        pending = [p["plan_id"] for p in items if p.get("approval_state") == "pending"]
        if pending:  # 系统动作（与 MCP approval_status 同口径）：待批超时的方案先作废留痕，列表不再把它显示成「待审批」
            store = RemediationStore(self.settings, self.db)
            for pid in pending:
                try:
                    store.expire_if_due(pid)
                except RemediationError as exc:
                    sys.stderr.write(f"方案列表刷新审批超时失败 {pid}：{exc}\n")
            items = list_plans(self.db)
        return {"disclaimer": DISCLAIMER, "plans": items, "approvers": list(APPROVERS), "writable": self.writable,
                "running": sorted(self._running)}

    def plan(self, plan_id: str) -> dict[str, Any]:
        from opsagent.store.remediation import RemediationError, RemediationStore  # noqa: PLC0415

        store = RemediationStore(self.settings, self.db)
        try:
            v = store.expire_if_due(plan_id)  # 与列表同口径：超时的待批方案先作废再展示
        except RemediationError as exc:
            raise HttpError(404, str(exc)) from None
        row = incident_row(self.db, v.incident_id) or {}
        return {"disclaimer": DISCLAIMER, "plan_id": plan_id, "plan": v.plan, "incident": {
                    k: row.get(k) for k in ("incident_id", "node_id", "status", "fault_type", "root_cause", "approval_state", "approver",
                                            "approval_reason", "approval_requested_at", "approval_decided_at", "snapshot_id", "executed_at",
                                            "verify_passed", "verify_result_json", "rolled_back", "rollback_restored", "handoff_json",
                                            "detected_at", "closed_at")},
                "events": store.events(plan_id), "approvers": list(APPROVERS), "writable": self.writable,
                "running": plan_id in self._running}

    def decide(self, plan_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """审批只在这里发生（MCP 层没有批准工具）。批准后在后台线程跑执行控制器（经 MCP 执行，过审批门禁与安全过滤）。"""
        from opsagent.store.remediation import RemediationError, RemediationStore  # noqa: PLC0415

        approver = str(body.get("approver") or "").strip()
        if approver not in APPROVERS:
            raise HttpError(422, f"审批人只能是演示角色：{'、'.join(APPROVERS)}")
        reason = str(body.get("reason") or "").strip() or None
        store = RemediationStore(self.settings, self.db)
        try:
            v = store.decide(plan_id, "approved" if action == "approve" else "rejected", approver, reason)
        except RemediationError as exc:
            raise HttpError(409, str(exc)) from None
        if v.approval_state == "approved":
            self._start_execution(plan_id)
        return {"disclaimer": DISCLAIMER, "plan_id": plan_id, "approval_state": v.approval_state, "incident_status": v.incident_status,
                "executing": plan_id in self._running}

    def _start_execution(self, plan_id: str) -> None:
        import asyncio  # noqa: PLC0415
        import threading  # noqa: PLC0415

        from opsagent.agent.remediation import RemediationService  # noqa: PLC0415

        def work() -> None:
            try:
                asyncio.run(RemediationService(self.settings).execute(plan_id))
            except Exception as exc:  # noqa: BLE001  后台执行失败只写日志，状态以审计与事故表为准
                sys.stderr.write(f"执行控制器异常 {plan_id}：{type(exc).__name__}: {exc}\n")
            finally:
                self._running.discard(plan_id)

        self._running.add(plan_id)
        threading.Thread(target=work, name=f"controller-{plan_id}", daemon=True).start()

    def propose(self, incident_id: str) -> dict[str, Any]:
        import asyncio  # noqa: PLC0415

        from opsagent.agent.planner import PlanError  # noqa: PLC0415
        from opsagent.agent.remediation import RemediationService  # noqa: PLC0415
        from opsagent.store.remediation import RemediationError  # noqa: PLC0415

        try:
            out = asyncio.run(RemediationService(self.settings).propose(incident_id))
        except (RemediationError, PlanError) as exc:
            raise HttpError(409, str(exc)) from None
        res = out["result"]
        if res.get("status") != "ok":
            raise HttpError(409, f"方案未提交：{res.get('message')}")
        return {"disclaimer": DISCLAIMER, "plan_id": res["data"]["plan_id"], "message": res.get("message")}


# ---------- HTTP ----------


def make_handler(data: DemoData) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "ops-agent-console"

        def log_message(self, fmt: str, *args: Any) -> None:  # 访问日志写 stderr，别吵到命令行输出
            sys.stderr.write(f"[{datetime.now():%H:%M:%S}] {self.address_string()} {fmt % args}\n")

        # ----- 输出 -----

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'")  # 页面只许加载同源资源
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, payload: Any, status: int = 200) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _file(self, name: str, ctype: str) -> None:
            self._send(200, (STATIC_DIR / name).read_bytes(), ctype)

        def _fail(self, err: HttpError) -> None:
            self._json({"error": err.message}, err.status)

        # ----- 路由 -----

        def _dispatch(self, method: str) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                if method in ("GET", "HEAD"):
                    self._get(path)
                else:
                    self._post(path)
            except HttpError as err:
                self._fail(err)
            except UnknownNodeError as exc:
                self._fail(HttpError(404, str(exc)))
            except NodeStateError as exc:
                self._fail(HttpError(500, f"节点状态读取失败：{exc}"))
            except AlreadyInjected as exc:
                self._fail(HttpError(409, str(exc)))
            except InjectorError as exc:
                self._fail(HttpError(400, str(exc)))
            except (*data.db.errors, IncidentError) as exc:
                self._fail(HttpError(500, f"事故库写入失败：{exc}"))

        def _get(self, path: str) -> None:
            if path == "/healthz":
                return self._json({"status": "ok", "disclaimer": DISCLAIMER})
            if path in _PAGES:
                return self._file(_PAGES[path], "text/html; charset=utf-8")
            m = _NODE_PAGE.match(path)
            if m:
                if m.group(1) not in data.store.node_ids:
                    raise UnknownNodeError(m.group(1), data.store.node_ids)
                return self._file("node.html", "text/html; charset=utf-8")
            if path in _ASSETS:
                name, ctype = _ASSETS[path]
                return self._file(name, ctype)
            if path == "/api/nodes":
                return self._json(data.nodes())
            m = _API_NODE.match(path)
            if m:
                return self._json(data.node(m.group(1)))
            if path == "/api/scenarios":
                return self._json(data.scenarios())
            if path == "/api/incidents":
                return self._json({"disclaimer": DISCLAIMER, "incidents": data.incidents()})
            m = _API_INCIDENT.match(path)
            if m:
                return self._json(data.incident(m.group(1)))
            if path == "/api/plans":
                return self._json(data.plans())
            if path == "/api/scorecard":
                return self._json(data.scorecard())
            m = _API_PLAN.match(path)
            if m:
                return self._json(data.plan(m.group(1)))
            raise HttpError(404, "没有这个路径")

        def _webhook(self) -> None:
            # 先把请求体读掉（至多 64KB），再做鉴权/类型校验：提前拒绝而不读体，Windows 下客户端可能收到 TCP RST 而非状态码
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(min(length, _MAX_WEBHOOK_BYTES)) if length > 0 else b""
            token = data.settings.webhook_token
            if token:
                auth = self.headers.get("Authorization") or ""
                given = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not hmac.compare_digest(given.encode(), token.encode()):
                    raise HttpError(401, "缺少或错误的 Bearer 令牌")
            elif not data.writable:
                raise HttpError(403, "服务未绑回环地址且未设置 OPSAGENT_WEBHOOK_TOKEN，告警入口已关闭")
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise HttpError(415, "Content-Type 必须是 application/json")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise HttpError(400, "Content-Length 不是整数") from None
            if length <= 0:
                raise HttpError(400, "请求体为空")
            if length > _MAX_WEBHOOK_BYTES:
                raise HttpError(413, f"请求体超过 {_MAX_WEBHOOK_BYTES} 字节")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise HttpError(400, "请求体不是合法 JSON（UTF-8）") from None
            try:
                alert = parse_webhook(payload, data.store.node_ids, seen_at=data.incident_store.clock())
            except PayloadError as exc:
                self._json({"error": "载荷校验失败：" + "；".join(exc.errors), "errors": exc.errors}, 422)
                return
            res = data.incident_store.raise_alert(alert)
            self._json({"incident_id": res.incident_id, "created": res.created, "deduped": not res.created,
                        "alert_count": res.alert_count, "node_id": alert.node_id, "rule": alert.rule,
                        "level": res.level, "status": res.status}, 201 if res.created else 200)

        def _post(self, path: str) -> None:
            if path == "/api/webhook/alert":
                return self._webhook()
            # 先把请求体读掉（至多 64KB）再做任何拒绝：不读体就回 4xx，Windows 下客户端可能收到 TCP RST 而不是状态码（与 Webhook 入口同一处理）
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            raw = self.rfile.read(min(length, 65536)) if length > 0 else b""
            inject = _API_INJECT.match(path)
            decide = _API_DECIDE.match(path)
            propose = _API_PROPOSE.match(path)
            if not (inject or decide or propose or path == "/api/reset"):
                raise HttpError(404, "没有这个路径")
            if not data.writable:
                raise HttpError(403, "服务未绑回环地址，演示台的写接口已关闭；请用命令行")
            if self.headers.get("X-Demo-Action") != "1":
                raise HttpError(403, "缺少 X-Demo-Action 请求头")
            if length < 0:
                raise HttpError(400, "Content-Length 不是整数")
            if decide:
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, ValueError):
                    raise HttpError(400, "请求体不是合法 JSON") from None
                if not isinstance(body, dict):
                    raise HttpError(400, "请求体须是 JSON 对象")
                return self._json(data.decide(decide.group(1), decide.group(2), body))
            if propose:
                return self._json(data.propose(propose.group(1)))
            if inject:
                variant = None
                if raw:
                    try:
                        variant = (json.loads(raw.decode("utf-8")) or {}).get("variant")
                    except (UnicodeDecodeError, ValueError, AttributeError):
                        raise HttpError(400, "请求体不是合法 JSON 对象") from None
                return self._json(data.inject(inject.group(1), variant))
            self._json(data.reset())

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_HEAD(self) -> None:
            self._dispatch("HEAD")

        def do_POST(self) -> None:
            self._dispatch("POST")

    return Handler


def build_server(settings: Settings | None = None) -> ThreadingHTTPServer:
    settings = settings or load_settings()
    return ThreadingHTTPServer((settings.web_host, settings.web_port), make_handler(DemoData(settings)))


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    settings = load_settings()
    NodeStore.from_settings(settings).ensure_initialized()
    server = build_server(settings)
    host, port = server.server_address[:2]
    print(f"演示台 http://{host}:{port}/  （{DISCLAIMER}；Ctrl+C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
