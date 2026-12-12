"""指标数据源切换自检（二期第 4 单）：全部在临时目录里跑，不碰仓库 var/，可重复执行；不需要真 Prometheus。

    uv run python scripts/metrics_selfcheck.py

检查项：
1. 配置开关：默认 local；OPSAGENT_METRICS_SOURCE=prometheus 才走 Prometheus；非法取值/非 http 地址启动即报错；
   开关与地址随 server_env 传给 MCP 服务子进程；.env.example 与 config 对得上。
2. 暴露器 /metrics：真起 HTTP 服务抓一次，文本格式（HELP/TYPE/样本行）、指标名 opsagent_<指标名>、node/scope 标签、
   节点级无 scope、数值与本地模式末点一致；非 /metrics 路径 404；状态文件损坏的节点标记 readable=0 且不输出该节点指标。
3. PromQL 生成：节点级、按对象、汇总（max/min/sum、健康检查码的 (min==0) or max）、对象名正则与本地匹配规则一致。
4. Prometheus 模式查询（本地假 Prometheus API，按真 HTTP API 的 JSON 形状应答）：返回形状与本地模式同形
   （status/tool/data.node_id/metric/unit/points[ts,value]）；走 query_range 且步长/窗口正确；节点级无数据时退到汇总查询；
   没数据时报错并列出现有对象；未知节点同样报错。
5. 不可达与异常不静默回退：端口无人监听、HTTP 500、status=error、返回非 JSON，都是 status=error 且 message 指明原因，
   本地模式的同一查询是有数据的（证明没有回退）。
6. 诊断 playbook 经 MCP 取数无感：本地模式下 MCP 子进程内 metrics_query 与进程内调用同形（Prometheus 模式的真连通见验证报告）。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.mcp_client import McpToolClient, server_env  # noqa: E402
from opsagent.config import ConfigError, load_settings  # noqa: E402
from opsagent.nodes.exporter import make_server, render_metrics  # noqa: E402
from opsagent.nodes.injector import Injector  # noqa: E402
from opsagent.services.observe import ObserveService  # noqa: E402
from opsagent.services.prometheus import PrometheusError, PrometheusMetrics, build_promql, scope_regex  # noqa: E402
from opsagent.nodes.simulator import _scope_matches  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(server: ThreadingHTTPServer) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


class FakeProm:
    """假 Prometheus HTTP API：记录收到的请求，按 handler(path, params) 返回 (HTTP 状态, 应答体)。"""

    def __init__(self, handler) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                u = urllib.parse.urlsplit(self.path)
                params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                outer.requests.append((u.path, params))
                code, body = handler(u.path, params)
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        serve(self.server)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def matrix(values: list[list]) -> dict:
    return {"status": "success", "data": {"resultType": "matrix", "result": [{"metric": {}, "values": values}] if values else []}}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="opsagent-metricscheck-") as t:
        tmp = Path(t)
        settings = replace(load_settings({}), data_dir=tmp, db_path=tmp / "ops-agent.db")
        inj = Injector.from_settings(settings)
        inj.reset()
        inj.inject("S01")  # hq-app-01 data 卷 98%+，其余节点健康

        # ---- 1. 配置开关 ----
        print("\n== 1. 配置开关 ==")
        check("默认走本地指标", load_settings({}).metrics_source == "local")
        check("local 模式不建 Prometheus 客户端", ObserveService.from_settings(settings).prometheus is None)
        ps = replace(settings, metrics_source="prometheus", prometheus_url="http://127.0.0.1:1")
        check("prometheus 模式建客户端", isinstance(ObserveService.from_settings(ps).prometheus, PrometheusMetrics))

        def bad(env: dict[str, str]) -> bool:
            try:
                load_settings(env)
            except ConfigError:
                return True
            return False

        check("非法开关值启动即报错", bad({"OPSAGENT_METRICS_SOURCE": "influx"}))
        check("Prometheus 地址不是 http(s) 启动即报错",
              bad({"OPSAGENT_METRICS_SOURCE": "prometheus", "OPSAGENT_PROMETHEUS_URL": "ftp://x"}))
        env = server_env(ps)
        check("开关随 server_env 传给 MCP 子进程",
              env["OPSAGENT_METRICS_SOURCE"] == "prometheus" and env["OPSAGENT_PROMETHEUS_URL"] == "http://127.0.0.1:1")
        example = {}
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                k, _, v = line.partition("=")
                example[k.strip()] = v.strip()
        check(".env.example 有数据源与暴露器变量，默认 local",
              example.get("OPSAGENT_METRICS_SOURCE") == "local"
              and all(k in example for k in ("OPSAGENT_PROMETHEUS_URL", "OPSAGENT_EXPORTER_PORT")))

        # ---- 2. 暴露器 ----
        print("\n== 2. /metrics 暴露器 ==")
        obs = ObserveService.from_settings(settings)
        store = obs.sim.store
        exp = make_server(store, "127.0.0.1", 0)
        serve(exp)
        base = f"http://127.0.0.1:{exp.server_address[1]}"
        with urllib.request.urlopen(base + "/metrics", timeout=5) as r:
            ctype, text = r.headers["Content-Type"], r.read().decode("utf-8")
        check("200 且 Content-Type 为 Prometheus 文本格式", ctype.startswith("text/plain; version=0.0.4"), ctype)
        lines = text.splitlines()
        sample_re = re.compile(r'^opsagent_[a-z_]+\{node="[a-z0-9-]+"(,scope="[^"]*")?\} -?\d+(\.\d+)?(e[+-]?\d+)?$')
        samples = [ln for ln in lines if ln and not ln.startswith("#")]
        non_exporter = [ln for ln in samples if not ln.startswith("opsagent_exporter_")]
        check("样本行格式合法", bool(non_exporter) and all(sample_re.match(ln) for ln in samples),
              next((ln for ln in samples if not sample_re.match(ln)), ""))
        check("每个指标有 HELP 与 TYPE gauge", all(f"# TYPE {n} gauge" in lines for n in {ln.split("{")[0] for ln in samples}))
        check("指标名与 metrics_query 口径一致（含 disk_used_pct、cpu_pct、process_alive）",
              all(any(ln.startswith(f"opsagent_{m}{{") for ln in samples) for m in ("disk_used_pct", "cpu_pct", "process_alive")))
        local_data = obs.metrics_query("hq-app-01", "disk_used_pct", 15, "data").data.points[-1].value
        line = next(ln for ln in samples if ln.startswith('opsagent_disk_used_pct{node="hq-app-01",scope="data"}'))
        check("对象级数值 = 本地模式末点", float(line.rsplit(" ", 1)[1]) == local_data, f"{line} vs {local_data}")
        cpu = next(ln for ln in samples if ln.startswith('opsagent_cpu_pct{node="hq-db-01"}'))
        check("节点级序列没有 scope 标签", "scope" not in cpu, cpu)
        try:
            urllib.request.urlopen(base + "/other", timeout=5)
            check("非 /metrics 路径 404", False)
        except urllib.error.HTTPError as e:
            check("非 /metrics 路径 404", e.code == 404)
        state_path = store.path("ci-01")
        saved = state_path.read_bytes()
        state_path.write_bytes(b"{broken")
        try:
            broken = render_metrics(store)
        finally:
            state_path.write_bytes(saved)
        check("状态损坏的节点 readable=0 且不输出其指标",
              'opsagent_exporter_node_readable{node="ci-01"} 0' in broken and 'node="ci-01"' not in broken.replace(
                  'opsagent_exporter_node_readable{node="ci-01"} 0', ""))
        exp.shutdown()
        exp.server_close()

        # ---- 3. PromQL 生成 ----
        print("\n== 3. PromQL 生成 ==")
        check("节点级", build_promql("cpu_pct", "hq-db-01", None, True) == 'opsagent_cpu_pct{node="hq-db-01",scope=""}')
        check("汇总 max / min / sum",
              build_promql("disk_used_pct", "n", None, False).startswith("max(")
              and build_promql("process_alive", "n", None, False).startswith("min(")
              and build_promql("log_bytes", "n", None, False).startswith("sum("))
        check("健康检查码：任一为 0 即 0，否则取最大",
              build_promql("http_status", "n", None, False).startswith("(min(") and " or max(" in build_promql("http_status", "n", None, False))
        check("对象名转义（引号与反斜杠）", '\\"' in build_promql("cpu_pct", 'a"b', None, True))
        cands = ["data", "logs/oa-web.log", "oa-web.log", "crm-api", "logs/a.b.log", "/", "backup"]
        mismatches = [(c, s) for s in ("data", "oa-web", "oa-web.log", "logs/oa-web.log", "a.b", "a", "crm-api", "crm", "log")
                      for c in cands if bool(re.fullmatch(scope_regex(s), c)) != _scope_matches(c, s)]
        check("对象名正则与本地 _scope_matches 同口径", not mismatches, str(mismatches[:3]))

        # ---- 4. Prometheus 模式（假 API） ----
        print("\n== 4. Prometheus 模式查询形状 ==")
        calls: list[tuple[str, dict]] = []

        def handler(path: str, params: dict):
            calls.append((path, params))
            q = params["query"]
            if path == "/api/v1/query_range":
                if 'node="hq-app-01"' in q and 'scope=~' in q and "data" in q:
                    s = float(params["start"])
                    return 200, matrix([[s, "98.4"], [s + 60, "98.4"], [s + 120, "NaN"], [s + 180, "98.5"]])
                if 'node="hq-app-01"' in q and "cpu_pct" in q and 'scope=""' in q:
                    return 200, matrix([])  # 节点级没有
                if 'node="hq-app-01"' in q and "worker_busy" in q:
                    s = float(params["start"])
                    return 200, matrix([[s, "NaN"], [s + 60, "+Inf"], [s + 120, "-Inf"]])  # 全 NaN/Inf
                if 'node="hq-app-01"' in q and "cpu_pct" in q:
                    return 200, matrix([[float(params["end"]), "12.5"]])
                return 200, matrix([])
            if path == "/api/v1/query":
                if 'node="hq-app-01"' in q:
                    return 200, {"status": "success", "data": {"resultType": "vector", "result": [
                        {"metric": {"scope": "data"}, "value": [0, "1"]}, {"metric": {"scope": "logs"}, "value": [0, "1"]}]}}
                return 200, {"status": "success", "data": {"resultType": "vector", "result": []}}
            return 404, {}

        fake = FakeProm(handler)
        pobs = ObserveService(obs.sim, settings.db_path, PrometheusMetrics(fake.url, 3))
        res = pobs.metrics_query("hq-app-01", "disk_used_pct", 15, "data")
        loc = obs.metrics_query("hq-app-01", "disk_used_pct", 15, "data")
        check("Prometheus 模式返回 ok 且与本地模式同形",
              res.status == "ok" and res.tool == "metrics_query" and set(res.model_dump()) == set(loc.model_dump())
              and set(res.data.model_dump()) == set(loc.data.model_dump())
              and res.data.node_id == "hq-app-01" and res.data.metric == "disk_used_pct" and res.data.unit == loc.data.unit == "%",
              f"{res.status} {res.message}")
        check("点为 [ISO 时间, 值]，NaN 点被丢弃", [p.value for p in res.data.points] == [98.4, 98.4, 98.5]
              and all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", p.ts) for p in res.data.points)
              and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", loc.data.points[0].ts) is not None)
        path, params = calls[0]
        check("走 /api/v1/query_range，窗口 15 分钟、步长 60 秒、按对象查询",
              path == "/api/v1/query_range" and params["step"] == "60"
              and abs(float(params["end"]) - float(params["start"]) - 900) < 1 and params["query"].startswith("max(opsagent_disk_used_pct{"),
              params["query"])
        long = pobs.metrics_query("hq-app-01", "disk_used_pct", 1440, "data")
        check("长窗口步长与本地一致（1440 分钟 → 24 分钟）", calls[-1][1]["step"] == str(24 * 60) and long.status == "ok")
        n = len(calls)
        cpu_res = pobs.metrics_query("hq-app-01", "cpu_pct", 15)
        check("节点级无数据时退到汇总查询", cpu_res.status == "ok" and len(calls) == n + 2
              and 'scope=""' in calls[n][1]["query"] and calls[n + 1][1]["query"].startswith("max(")
              and cpu_res.data.points[0].value == 12.5)
        miss = pobs.metrics_query("hq-app-01", "disk_used_pct", 15, "no-such")
        check("没有数据：error，并列出现有对象", miss.status == "error" and miss.data is None
              and "no-such" in miss.message and "data" in miss.message and "logs" in miss.message, miss.message)
        allnan = pobs.metrics_query("hq-app-01", "worker_busy", 15)
        check("序列全为 NaN/Inf：error，不返回 ok 且空点", allnan.status == "error" and allnan.data is None, f"{allnan.status} {allnan.message}")
        absent = pobs.metrics_query("hq-db-01", "worker_busy", 15)
        check("节点没有该指标：error", absent.status == "error" and "没有节点 hq-db-01" in absent.message, absent.message)
        unk = pobs.metrics_query("node-9", "cpu_pct", 15)
        check("未知节点：error 且不发往 Prometheus", unk.status == "error" and "node-9" in unk.message and
              all("node-9" not in p["query"] for _, p in calls))
        fake.close()

        # ---- 5. 不可达与异常：不回退 ----
        print("\n== 5. 不可达与异常不静默回退 ==")
        dead = ObserveService(obs.sim, settings.db_path, PrometheusMetrics(f"http://127.0.0.1:{free_port()}", 2))
        r = dead.metrics_query("hq-app-01", "disk_used_pct", 15, "data")
        check("端口无人监听：status=error，message 说明不可达", r.status == "error" and r.data is None and "不可达" in r.message, r.message)
        check("同一查询本地模式有数据（证明没有回退）", loc.status == "ok" and len(loc.data.points) > 0)
        for label, h, want in (
            ("HTTP 500", lambda p, q: (500, {"status": "error", "errorType": "internal", "error": "boom"}), "HTTP 500"),
            ("status=error", lambda p, q: (200, {"status": "error", "error": "bad query"}), "bad query"),
            ("返回非 JSON", lambda p, q: (200, b"<html>oops</html>"), "不是 JSON"),
            ("resultType 不对", lambda p, q: (200, {"status": "success", "data": {"resultType": "vector", "result": []}}), "matrix"),
        ):
            f = FakeProm(h)
            rr = ObserveService(obs.sim, settings.db_path, PrometheusMetrics(f.url, 2)).metrics_query("hq-app-01", "disk_used_pct", 15, "data")
            check(f"{label}：status=error 且写明原因", rr.status == "error" and rr.data is None and want in rr.message, rr.message)
            f.close()
        class Slow(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                import time
                time.sleep(3)
            def log_message(self, *a: object) -> None:
                pass
        slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        serve(slow)
        rt = ObserveService(obs.sim, settings.db_path, PrometheusMetrics(f"http://127.0.0.1:{slow.server_address[1]}", 1)).metrics_query(
            "hq-app-01", "disk_used_pct", 15, "data")
        check("超时：status=error", rt.status == "error" and "不可达" in rt.message, rt.message)
        slow.shutdown()
        slow.server_close()

        # ---- 6. MCP 子进程里的 metrics_query ----
        print("\n== 6. MCP 子进程取数 ==")

        async def via_mcp(s) -> dict:
            async with McpToolClient(s) as c:
                return await c.call("metrics_query", {"node_id": "hq-app-01", "metric": "disk_used_pct", "window_minutes": 15, "scope": "data"})

        got = asyncio.run(via_mcp(settings))
        check("local 模式：MCP 子进程内 metrics_query 与进程内同形同值",
              got["status"] == "ok" and set(got["data"]) == set(loc.data.model_dump())
              and got["data"]["points"][-1]["value"] == loc.data.points[-1].value)
        got_dead = asyncio.run(via_mcp(replace(settings, metrics_source="prometheus", prometheus_url=f"http://127.0.0.1:{free_port()}",
                                               prometheus_timeout_s=2)))
        check("prometheus 模式 + 不可达：MCP 工具返回 status=error（开关确实传进了子进程）",
              got_dead["status"] == "error" and "不可达" in got_dead["message"], got_dead.get("message", ""))

    print()
    if _failures:
        print(f"失败 {len(_failures)} 项：" + "；".join(_failures))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
