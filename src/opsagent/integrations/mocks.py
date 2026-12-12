"""Zabbix / 夜莺 / CMDB 的本地 mock 服务（契约测试与演示用，只绑 127.0.0.1）。

每个 mock 读 contracts/ 下对应的契约文件，按契约校验收到的请求（方法、路径、鉴权头、JSON-RPC 方法与必需参数、查询参数），
不合契约就返回 400 并把原因记进 violations；合契约就回放屿杉科技设定集里的虚构数据（4 台节点）。
响应本身也按契约的必需字段生成，契约测试会再从适配器一侧校验一遍。

    uv run python -m opsagent.integrations.mocks cmdb --port 8790        # 演示时起一个 CMDB mock
    uv run python -m opsagent.integrations.mocks zabbix --port 8791
    uv run python -m opsagent.integrations.mocks nightingale --port 8792
令牌固定为 mock-token（只在 mock 里有效，不是任何真实凭据）。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
MOCK_TOKEN = "mock-token"

# ---------- 虚构数据（屿杉科技设定集：4 台节点、技术中心运维部人员） ----------

ASSETS = [
    {"hostname": "hq-app-01", "asset_id": "YS-SRV-0101", "env": "总部-生产", "owner": "周屿", "department": "技术中心运维部",
     "business": ["OA 协同", "财务报销", "CRM"], "criticality": "重要", "ip": "192.0.2.11", "os": "Linux（模拟）",
     "location": "总部机房 A 区", "maintenance_window": "每周三 22:00–24:00", "tags": ["approver=陈默"]},
    {"hostname": "hq-db-01", "asset_id": "YS-SRV-0102", "env": "总部-生产", "owner": "林晚", "department": "技术中心运维部",
     "business": ["内部系统数据库（模拟库）"], "criticality": "核心", "ip": "192.0.2.12", "os": "Linux（模拟）",
     "location": "总部机房 A 区", "maintenance_window": "每周日 01:00–03:00", "tags": ["approver=陈默"]},
    {"hostname": "prod-app-01", "asset_id": "YS-SRV-0201", "env": "产品线-生产", "owner": "周屿", "department": "技术中心运维部",
     "business": ["对外 SaaS 平台生产实例（模拟）"], "criticality": "核心", "ip": "192.0.2.21", "os": "Linux（模拟）",
     "location": "总部机房 B 区", "maintenance_window": "每周六 02:00–04:00", "tags": ["approver=陈默"]},
    {"hostname": "ci-01", "asset_id": "YS-SRV-0301", "env": "总部-研发", "owner": "林晚", "department": "技术中心运维部",
     "business": ["代码托管", "CI 构建", "制品库"], "criticality": "一般", "ip": "192.0.2.31", "os": "Linux（模拟）",
     "location": "总部机房 B 区", "maintenance_window": "每周五 20:00–22:00", "tags": ["approver=陈默"]},
]

ZBX_HOSTS = [{"hostid": str(10101 + i), "host": a["hostname"], "name": a["hostname"], "status": "0",
              "interfaces": [{"ip": a["ip"]}], "tags": [{"tag": "owner", "value": a["owner"]}]} for i, a in enumerate(ASSETS)]
ZBX_PROBLEMS = [
    {"eventid": "880101", "objectid": "20101", "clock": "1765440000", "name": "数据卷 data 使用率超过 90%", "severity": "4",
     "tags": [{"tag": "opsagent_rule", "value": "disk_high"}]},
    {"eventid": "880102", "objectid": "20201", "clock": "1765440060", "name": "日志轮转失败", "severity": "2",
     "tags": [{"tag": "opsagent_rule", "value": "log_rotate_failed"}]},
    {"eventid": "880103", "objectid": "20301", "clock": "1765440120", "name": "构建队列偏长", "severity": "1", "tags": []},
]
ZBX_TRIGGERS = {"20101": "hq-app-01", "20201": "prod-app-01", "20301": "ci-01"}
N9E_EVENTS = [
    {"id": 5501, "rule_name": "服务进程不在运行", "severity": 1, "target_ident": "prod-app-01", "trigger_time": 1765440000,
     "tags": ["opsagent_rule=service_not_running", "service=saas-api"], "rule_note": "saas-api 进程存活为 0"},
    {"id": 5502, "rule_name": "证书将在 7 天内到期", "severity": 3, "target_ident": "hq-app-01", "trigger_time": 1765440100, "tags": []},
]
N9E_TARGETS = [{"ident": a["hostname"], "host_ip": a["ip"], "tags": [f"owner={a['owner']}"], "note": a["asset_id"]} for a in ASSETS]


def contract(name: str) -> dict[str, Any]:
    return json.loads((CONTRACTS / f"{name}-api.json").read_text(encoding="utf-8"))


class _Base(BaseHTTPRequestHandler):
    kind = "base"
    violations: list[str]
    requests: list[dict[str, Any]]
    extra: dict[str, Any]

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bad(self, why: str, status: int = 400) -> None:
        self.violations.append(f"{self.command} {self.path}：{why}")
        self._send(status, {"error": why})

    def _body(self) -> Any:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            return "__invalid__"


class ZabbixMock(_Base):
    kind = "zabbix"

    def do_POST(self) -> None:  # noqa: N802
        c = contract("zabbix")
        t = c["transport"]
        body = self._body()
        self.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if self.path != t["path"]:
            return self._bad(f"路径应为 {t['path']}", 404)
        if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
            return self._bad("Content-Type 应为 application/json")
        if self.headers.get("Authorization") != f"Bearer {MOCK_TOKEN}":
            return self._send(200, {"jsonrpc": "2.0", "error": {"code": -32602, "message": "Invalid params.", "data": "Not authorized."},
                                    "id": (body or {}).get("id") if isinstance(body, dict) else None})
        if not isinstance(body, dict) or any(k not in body for k in t["request_required"]) or body.get("jsonrpc") != t["jsonrpc"]:
            return self._bad(f"请求体须是 JSON-RPC 2.0，含 {t['request_required']}")
        method = body["method"]
        spec = c["methods"].get(method)
        if spec is None:
            return self._send(200, {"jsonrpc": "2.0", "error": {"code": -32601, "message": "Method not found.", "data": method}, "id": body["id"]})
        missing = [p for p in spec["params_required"] if p not in (body.get("params") or {})]
        if missing:
            return self._bad(f"{method} 缺参数 {missing}")
        params = body["params"]
        if method == "problem.get":
            result = ZBX_PROBLEMS + self.extra.get("problems", [])
        elif method == "trigger.get":
            ids = set(params["triggerids"])
            triggers = {**ZBX_TRIGGERS, **self.extra.get("triggers", {})}
            result = [{"triggerid": tid, "description": "", "hosts": [{"host": h}]} for tid, h in triggers.items() if tid in ids]
        else:
            result = ZBX_HOSTS
        self._send(200, {"jsonrpc": "2.0", "result": result, "id": body["id"]})


class NightingaleMock(_Base):
    kind = "nightingale"

    def do_GET(self) -> None:  # noqa: N802
        c = contract("nightingale")
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        self.requests.append({"path": self.path, "headers": dict(self.headers)})
        ep = next((e for e in c["endpoints"].values() if e["path"] == u.path), None)
        if ep is None:
            return self._bad("路径不在契约内", 404)
        if self.headers.get("X-User-Token") != MOCK_TOKEN:
            return self._send(401, {"dat": None, "err": "unauthorized"})
        missing = [k for k in ep["query_required"] if k not in q]
        if missing:
            return self._bad(f"缺查询参数 {missing}")
        items = (N9E_EVENTS + self.extra.get("events", [])) if "alert-cur-events" in u.path else N9E_TARGETS
        self._send(200, {"dat": {"list": items, "total": len(items)}, "err": ""})


class CmdbMock(_Base):
    kind = "cmdb"

    def do_GET(self) -> None:  # noqa: N802
        c = contract("cmdb")
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        self.requests.append({"path": self.path, "headers": dict(self.headers)})
        if u.path != c["endpoint"]["path"]:
            return self._bad("路径不在契约内", 404)
        if self.headers.get("Authorization") != f"Bearer {MOCK_TOKEN}":
            return self._send(401, {"error": "unauthorized"})
        missing = [k for k in c["endpoint"]["query_required"] if k not in q]
        if missing:
            return self._bad(f"缺查询参数 {missing}")
        host = q["hostname"][0]
        rows = [a for a in ASSETS if a["hostname"] == host]
        self._send(200, {"data": rows, "total": len(rows)})


KINDS = {"zabbix": ZabbixMock, "nightingale": NightingaleMock, "cmdb": CmdbMock}


class MockServer:
    """后台线程跑的 mock：.url、.violations（不合契约的请求）、.requests（收到的请求）。"""

    def __init__(self, kind: str, port: int = 0, extra: dict[str, Any] | None = None) -> None:
        base = KINDS[kind]
        self.violations: list[str] = []
        self.requests: list[dict[str, Any]] = []
        handler = type(f"{base.__name__}Bound", (base,), {"violations": self.violations, "requests": self.requests, "extra": extra or {}})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._t = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> MockServer:
        self._t.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Zabbix / 夜莺 / CMDB 本地 mock（只绑 127.0.0.1）")
    ap.add_argument("kind", choices=sorted(KINDS))
    ap.add_argument("--port", type=int, default=8790)
    args = ap.parse_args(argv)
    srv = MockServer(args.kind, args.port)
    print(f"{args.kind} mock {srv.url}（令牌 {MOCK_TOKEN}；数据均为虚构，仅做演示用途）", flush=True)
    try:
        srv.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
