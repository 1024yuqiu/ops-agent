"""模拟节点指标暴露器（二期第 4 单）：把节点状态文件里的指标按 Prometheus 文本格式暴露在 /metrics，供 Prometheus 抓取。

选型：模拟节点只是状态文件、没有进程可挂端点，所以做一个本机小暴露器（标准库 http.server），一个进程暴露全部节点；
Prometheus 侧看到的是 node 标签区分的多台节点。暴露器只读，每次抓取现读状态文件，不缓存、不写任何状态。

指标口径与 metrics_query 对齐：
- 名字：opsagent_<指标名>，指标名取 mcp_server.models.MetricName（disk_used_pct、cpu_pct、process_alive……），单位不改写。
- 标签：node=<节点号>；对象级序列（状态文件里 "指标@对象"）多一个 scope=<对象>，节点级序列没有 scope 标签。
- 值：抓取时刻的当前值，与 metrics_query 本地模式序列最后一点同一来源（series.value_at）。
- 另有 opsagent_exporter_node_readable{node}：1 读到状态，0 状态文件缺失/损坏（该节点的指标本次不输出）。

命令行：
    uv run python -m opsagent.nodes.exporter                     # 按 OPSAGENT_EXPORTER_HOST/PORT 监听（默认 127.0.0.1:9108）
    uv run python -m opsagent.nodes.exporter --port 9200
数据目录取 OPSAGENT_DATA_DIR（默认仓库 var/）。
"""

from __future__ import annotations

import argparse
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opsagent.config import Settings, load_settings
from opsagent.nodes.model import iso
from opsagent.nodes.series import METRIC_UNITS, value_at
from opsagent.nodes.store import NodeStateError, NodeStore

METRIC_PREFIX = "opsagent_"
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def metric_name(metric: str) -> str:
    return METRIC_PREFIX + metric


def _esc(value: str) -> str:
    """标签值转义（文本格式：反斜杠、双引号、换行）。"""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(value: float) -> str:
    return repr(float(value))


def render_metrics(store: NodeStore) -> str:
    """渲染全部节点的 /metrics 正文。"""
    now_s = iso(store.clock())
    samples: dict[str, list[str]] = {}
    readable: list[str] = []
    for node_id in store.node_ids:
        try:
            state = store.load(node_id)
        except NodeStateError:
            readable.append(f'opsagent_exporter_node_readable{{node="{_esc(node_id)}"}} 0')
            continue
        readable.append(f'opsagent_exporter_node_readable{{node="{_esc(node_id)}"}} 1')
        for key, events in state.metrics.items():
            metric, _, scope = key.partition("@")
            if not events:
                continue
            labels = f'node="{_esc(node_id)}"' + (f',scope="{_esc(scope)}"' if scope else "")
            samples.setdefault(metric, []).append(f"{metric_name(metric)}{{{labels}}} {_fmt(value_at(events, now_s))}")
    out: list[str] = []
    for metric in sorted(samples):
        unit = METRIC_UNITS.get(metric, "")
        out.append(f"# HELP {metric_name(metric)} 模拟节点指标 {metric}（单位 {unit or '无'}），数据均为虚构")
        out.append(f"# TYPE {metric_name(metric)} gauge")
        out.extend(sorted(samples[metric]))
    out.append("# HELP opsagent_exporter_node_readable 节点状态文件是否读取成功")
    out.append("# TYPE opsagent_exporter_node_readable gauge")
    out.extend(readable)
    return "\n".join(out) + "\n"


def make_server(store: NodeStore, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/metrics":
                body, status, ctype = "只有 /metrics\n".encode("utf-8"), 404, "text/plain; charset=utf-8"
            else:
                try:
                    body, status, ctype = render_metrics(store).encode("utf-8"), 200, CONTENT_TYPE
                except Exception as exc:  # noqa: BLE001  渲染失败回 500，让 Prometheus 记 up=0，不静默给空数据
                    body, status, ctype = f"渲染失败：{type(exc).__name__}\n".encode("utf-8"), 500, "text/plain; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:  # 不刷屏
            pass

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="模拟节点指标暴露器（Prometheus /metrics）", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", help="监听地址，默认 OPSAGENT_EXPORTER_HOST（127.0.0.1）")
    ap.add_argument("--port", type=int, help="监听端口，默认 OPSAGENT_EXPORTER_PORT（9108）")
    args = ap.parse_args(argv)
    settings: Settings = load_settings()
    store = NodeStore.from_settings(settings)
    if not store.is_initialized():
        print("错误：节点状态尚未初始化，先运行 uv run python scripts/inject_fault.py --reset", file=sys.stderr)
        return 2
    host, port = args.host or settings.exporter_host, args.port or settings.exporter_port
    server = make_server(store, host, port)
    print(f"exporter 监听 http://{host}:{port}/metrics（{len(store.node_ids)} 台节点，只读）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
