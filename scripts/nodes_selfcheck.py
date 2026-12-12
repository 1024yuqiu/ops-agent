"""模拟节点与观测面自检：全部在临时目录里跑，不写仓库文件，可重复执行。

    uv run python scripts/nodes_selfcheck.py

检查项：
1. 初始化：4 台节点写出状态文件，探针全绿（healthy、无 warning/critical 原因），服务清单与设定集一致。
2. 查询：metrics / logs / config 三类查询按 SOP 与场景里的用法查到预期值（服务状态、pool.size、
   mem_limit_mb、timeout_ms、日志关键词、各卷使用率等），查不到的写明原因。
3. 探针规则：逐条改状态，验证每条规则能变红且原因清楚（服务退出、磁盘到线、线程池占满、证书过期、
   SMART、连接数、备份失败、依赖不可达、文件损坏、任务停用、轮转失败），复位后回到全绿。
4. 落盘与重启：状态文件内容与模型往返一致；换新的存储对象、换新进程重读，结果一致；
   已有状态不被 ensure_initialized 覆盖；坏文件报错而不是悄悄重建；并发更新不丢写。
5. 时间序列：用可控时钟验证「磁盘从 42% 在 10 分钟前跳到 98%」的曲线、窗口采样、节点数量配置。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.config import load_settings  # noqa: E402
from opsagent.nodes.baseline import NODE_IDS  # noqa: E402
from opsagent.nodes.model import LastExit, iso  # noqa: E402
from opsagent.nodes.simulator import MetricNotFound, NodeSimulator  # noqa: E402
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError, render  # noqa: E402
from opsagent.services.observe import ObserveService  # noqa: E402
from opsagent.store.db import init_db  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


class Clock:
    """可控时钟，让时间相关的断言不依赖运行快慢。"""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 15, 9, 30, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


# ---------------- 1. 初始化与探针全绿 ----------------

EXPECTED_SERVICES = {
    "hq-app-01": {"oa-web", "expense-api", "crm-api", "log-rotate-job"},
    "hq-db-01": {"internal-db", "backup-agent"},
    "prod-app-01": {"saas-api", "saas-worker", "scheduler"},
    "ci-01": {"git-host", "ci-runner", "artifact-repo"},
}


def check_init(root: Path, clock: Clock) -> tuple[NodeStore, NodeSimulator, ObserveService]:
    print("\n== 1. 初始化与健康探针 ==")
    store = NodeStore(root / "nodes", clock=clock)
    sim = NodeSimulator(store)
    obs = ObserveService(sim)
    check("初始化前没有状态文件", not any(store.path(n).exists() for n in NODE_IDS))
    created = sim.ensure_initialized()
    check("首次初始化写出 4 台节点", sorted(created) == sorted(NODE_IDS) and all(store.path(n).exists() for n in NODE_IDS),
          ", ".join(created))
    check("再次初始化不重复创建", sim.ensure_initialized() == [])

    for node_id in NODE_IDS:
        report = sim.probe(node_id)
        check(f"{node_id} 探针 healthy", report.healthy and not report.blocking(), report.summary())
    for node_id, names in EXPECTED_SERVICES.items():
        st = sim.state(node_id)
        check(f"{node_id} 服务清单与设定集一致且全部 running",
              set(st.services) == names and all(s.state == "running" for s in st.services.values()),
              ", ".join(f"{s.name}:{s.port or '-'}" for s in st.services.values()))

    res = obs.node_list()
    check("node_list 返回 4 台、全 healthy、无未闭环事故",
          res.status == "ok" and [n.node_id for n in res.data.nodes] == list(NODE_IDS)
          and all(n.status == "healthy" and n.open_incident_id is None for n in res.data.nodes), res.message)
    check("每台节点都带 last_checked_at 与角色", all(n.last_checked_at and n.role for n in res.data.nodes))
    return store, sim, obs


# ---------------- 2. 三类查询 ----------------


def last(res) -> float:
    return res.data.points[-1].value


def check_queries(sim: NodeSimulator, obs: ObserveService) -> None:
    print("\n== 2. metrics / logs / config 查询 ==")

    # config：SOP 与场景里出现过的键
    expected_config = [
        ("hq-app-01", "log.rotate.enabled", True),  # SOP-01 / S01
        ("hq-app-01", "service.oa-web.port", 8080),  # SOP-06 / S06
        ("hq-app-01", "service.crm-api.pool.size", 16),  # SOP-03 / S04
        ("hq-app-01", "pool.size", 16),  # SOP-03 的简写
        ("hq-app-01", "service.oa-web.db.pool_max_idle", 20),  # SOP-10
        ("hq-app-01", "log.level", "info"),  # SOP-13
        ("hq-app-01", "fs.logs.owner", "oaweb"),  # SOP-13 / S08 的快照键
        ("hq-app-01", "scheduler.jobs.oa-sync.enabled", True),
        ("prod-app-01", "service.saas-api.port", 8443),  # SOP-02
        ("prod-app-01", "saas-api.timeout_ms", 3000),  # S05 / SOP-07 的写法
        ("prod-app-01", "timeout_ms", 3000),
        ("prod-app-01", "service.saas-worker.mem_limit_mb", "2048M"),  # SOP-05 / S03
        ("prod-app-01", "scheduler.jobs.nightly-backup.enabled", True),  # SOP-09
        ("prod-app-01", "service.saas-api.tls.cert", "conf/tls/saas-api.pem"),
        ("hq-db-01", "service.internal-db.max_connections", 200),  # SOP-10
        ("hq-db-01", "backup.db-nightly.target", "backup-store:9000"),  # SOP-12
        ("ci-01", "service.ci-runner.max_parallel_jobs", 4),
    ]
    bad = []
    for node_id, key, want in expected_config:
        got = obs.config_get(node_id, key)
        if got.status != "ok" or got.data.value != want or got.data.key != key:
            bad.append(f"{node_id} {key}: {got.data.value if got.data else got.message!r} != {want!r}")
    check(f"config_get 按 SOP 用法读到预期值（{len(expected_config)} 项）", not bad, "; ".join(bad))
    missing = obs.config_get("hq-app-01", "no.such.key")
    check("config_get 查不到的配置项：ok + value=null + 说明", missing.status == "ok" and missing.data.value is None
          and "没有配置项" in missing.message)
    check("config_get 带来源文件", obs.config_get("hq-app-01", "service.crm-api.pool.size").data.source == "conf/crm-api.yaml")
    unknown = obs.config_get("node-2", "log.rotate.enabled")
    check("未知节点返回 status=error 并列出可用节点", unknown.status == "error" and "hq-app-01" in unknown.message, unknown.message)

    # 服务状态：crm-api（题面示例）
    crm = sim.state("hq-app-01").services["crm-api"]
    check("hq-app-01 的 crm-api 服务 running、端口 8100、线程池 16、有 pid",
          crm.state == "running" and crm.port == 8100 and crm.pool_size == 16 and crm.pid is not None,
          f"state={crm.state} port={crm.port} pool={crm.pool_size} pid={crm.pid}")
    alive = obs.metrics_query("hq-app-01", "process_alive", 15, "crm-api")
    check("process_alive@crm-api = 1", alive.status == "ok" and last(alive) == 1 and alive.data.unit == "flag")

    # metrics：SOP 里出现过的指标名
    cases = [
        ("hq-app-01", "disk_used_pct", "data", 40, 45, "%"),  # SOP-01 --volume data
        ("hq-app-01", "worker_busy", "crm-api", 0, 15, "count"),  # SOP-03，必须低于 pool.size=16
        ("hq-app-01", "cpu_pct", "crm-api", 0, 60, "%"),  # SOP-03 --service
        ("hq-app-01", "log_bytes", "logs/oa-web.log", 1e8, 4e8, "bytes"),  # SOP-01 --file
        ("hq-app-01", "log_rate_mb_per_min", "logs/oa-web.log", 0.01, 0.2, "MB/min"),  # SOP-13
        ("hq-app-01", "http_status", "oa-web", 200, 200, "code"),
        ("prod-app-01", "mem_rss_mb", "saas-worker", 500, 2048, "MB"),  # SOP-05：低于 2048 限额
        ("prod-app-01", "response_ms", "saas-api", 5, 500, "ms"),
        ("hq-db-01", "conn_count", None, 20, 179, "count"),  # SOP-10：低于 180
        ("hq-db-01", "disk_used_pct", "backup", 55, 70, "%"),  # SOP-12 --volume backup
        ("ci-01", "cpu_pct", None, 5, 84, "%"),  # SOP-04
        ("ci-01", "disk_used_pct", "artifacts", 55, 70, "%"),
        ("ci-01", "worker_busy", "ci-runner", 0, 3, "count"),
    ]
    bad = []
    for node_id, metric, scope, lo, hi, unit in cases:
        res = obs.metrics_query(node_id, metric, 15, scope)
        if res.status != "ok" or not (lo <= last(res) <= hi) or res.data.unit != unit:
            bad.append(f"{node_id} {metric}@{scope}: {res.message or last(res)} 不在 [{lo},{hi}] {unit}")
    check(f"metrics_query 按 SOP 用法读到预期值（{len(cases)} 项）", not bad, "; ".join(bad))

    # 汇总规则
    pts = obs.metrics_query("hq-app-01", "disk_used_pct", 15).data.points
    data_v = last(obs.metrics_query("hq-app-01", "disk_used_pct", 15, "data"))
    check("不带对象的 disk_used_pct 汇总为最满的卷", pts[-1].value == data_v, f"{pts[-1].value} == data {data_v}")
    web = obs.metrics_query("hq-app-01", "http_status", 15)
    check("不带对象的 http_status 汇总各服务（全 200）", web.status == "ok" and last(web) == 200)
    ts = [p.ts for p in pts]
    check("points 按时间升序且无重复时刻", ts == sorted(ts) and len(ts) == len(set(ts)), f"{len(ts)} 点")
    check("指标不存在返回 error 并列出可用对象",
          obs.metrics_query("hq-app-01", "cpu_pct", 15, "no-such").status == "error"
          and "crm-api" in obs.metrics_query("hq-app-01", "cpu_pct", 15, "no-such").message)
    check("节点没有的指标返回 error", obs.metrics_query("hq-db-01", "worker_busy", 15).status == "error")
    check("未知节点指标查询返回 error", obs.metrics_query("node-9", "cpu_pct", 15).status == "error")

    # logs：SOP 里的关键词
    started = obs.logs_query("hq-app-01", "service started", 1440, 200)
    check("logs_query 查到各服务的 service started（SOP-02）",
          started.status == "ok" and {l.source for l in started.data.lines} >= {"logs/oa-web.log", "logs/crm-api.log"},
          f"{len(started.data.lines)} 行")
    job = obs.logs_query("ci-01", "job started", 30, 200)
    check("ci-01 近 30 分钟有构建任务 job started（SOP-04）", len(job.data.lines) >= 1, f"{len(job.data.lines)} 行")
    case = obs.logs_query("ci-01", "JOB STARTED", 30, 200)
    check("关键字不区分大小写", len(case.data.lines) == len(job.data.lines))
    health = obs.logs_query("hq-app-01", "GET /health", 120, 5)
    check("limit 生效、截断时保留最近的行并标 truncated",
          health.data.truncated and len(health.data.lines) == 5
          and health.data.lines == sorted(health.data.lines, key=lambda l: l.ts)
          and health.data.lines[-1].ts == obs.logs_query("hq-app-01", "GET /health", 120, 1000).data.lines[-1].ts)
    check("日志行含 ts/level/source/message", all(l.ts and l.level and l.source and l.message for l in health.data.lines))
    fault_words = ["No space left", "Out of memory", "certificate has expired", "worker blocked", "too many connections",
                   "Address already in use", "permission denied", "terminated by signal", "stop requested",
                   "skipped job", "checksum mismatch", "connection reset"]
    leaked = [(n, w) for n in NODE_IDS for w in fault_words if obs.logs_query(n, w, 1440, 10).data.lines]
    check("健康基线日志里没有任何故障关键词", not leaked, str(leaked))
    check("未知节点日志查询返回 error", obs.logs_query("node-9", None, 15, 10).status == "error")


# ---------------- 3. 探针规则 ----------------


def check_probe_rules(store: NodeStore, sim: NodeSimulator, clock: Clock) -> None:
    print("\n== 3. 探针规则逐条触发 ==")

    def reset_all() -> None:
        store.reset()

    def case(name: str, node_id: str, change, want_status: str, want_code: str) -> None:
        reset_all()
        store.update(node_id, change)
        report = sim.probe(node_id)
        codes = {r.code for r in report.reasons}
        check(f"{name} → {want_status}（{want_code}）", report.status == want_status and want_code in codes,
              f"status={report.status} codes={sorted(codes)}")
        others = [n for n in NODE_IDS if n != node_id and not sim.probe(n).healthy]
        if others:
            check(f"{name}：不波及其他节点", False, str(others))

    case("进程被终止（SIGTERM）", "prod-app-01",
         lambda s, t: s.set_service_state("saas-api", "exited", t, last_exit=LastExit(at=iso(t), signal="SIGTERM")),
         "down", "service_not_running")
    case("磁盘写满 98%", "hq-app-01", lambda s, t: s.set_metric("disk_used_pct@data", 98.0, t), "down", "disk_high")
    case("磁盘 92%（告警未到严重）", "hq-app-01", lambda s, t: s.set_metric("disk_used_pct@data", 92.0, t),
         "degraded", "disk_high")

    def hang(s, t):
        s.set_metric("http_status@crm-api", 0, t)
        s.set_metric("response_ms@crm-api", 5000, t)
        s.set_metric("worker_busy@crm-api", 16, t)

    case("进程假死：健康检查超时 + 线程池占满", "hq-app-01", hang, "down", "health_no_response")
    case("线程池占满但 /health 仍通", "hq-app-01", lambda s, t: s.set_metric("worker_busy@crm-api", 16, t),
         "degraded", "pool_saturated")
    case("/health 返回 500", "prod-app-01", lambda s, t: s.set_metric("http_status@saas-api", 500, t), "down",
         "health_bad_status")
    case("/health 响应慢 3s", "prod-app-01", lambda s, t: s.set_metric("response_ms@saas-api", 3000, t),
         "degraded", "health_slow")
    case("端口不可连", "hq-app-01", lambda s, t: s.set_metric("port_open@oa-web", 0, t), "down", "port_closed")
    case("CPU 90%", "ci-01", lambda s, t: s.set_metric("cpu_pct", 90, t), "degraded", "cpu_pct_high")
    case("内存 96%", "prod-app-01", lambda s, t: s.set_metric("mem_used_pct", 96, t), "down", "mem_used_pct_high")
    case("证书过期 3 天", "hq-app-01", lambda s, t: s.certs["oa-web"].__setattr__(
        "not_after", (t.date() - timedelta(days=3)).isoformat()), "down", "cert_expired")
    case("SMART 异常", "hq-db-01", lambda s, t: s.volumes["data"].smart.__setattr__("status", "FAILING"),
         "down", "smart_failing")
    case("连接数 185/200", "hq-db-01", lambda s, t: s.set_metric("conn_count", 185, t), "degraded", "conn_high")
    case("连接数用满", "hq-db-01", lambda s, t: s.set_metric("conn_count", 200, t), "down", "conn_exhausted")
    case("备份失败", "hq-db-01", lambda s, t: s.backups["db-nightly"].__setattr__("last_result", "failed"),
         "degraded", "backup_failed")
    case("依赖 backup-store 不可达", "hq-db-01", lambda s, t: s.dependencies["backup-store"].__setattr__("reachable", False),
         "degraded", "dependency_down")
    case("制品索引校验和不一致", "ci-01", lambda s, t: s.files["artifacts.idx"].__setattr__("checksum_ok", False),
         "down", "file_corrupted")
    case("计划任务被停用", "prod-app-01", lambda s, t: s.set_config("scheduler.jobs.nightly-backup.enabled", False),
         "degraded", "job_disabled")
    case("日志轮转 permission denied", "prod-app-01",
         lambda s, t: s.log_files["logs/saas-api.log"].__setattr__("last_rotate_result", "permission denied"),
         "degraded", "log_rotate_failed")

    reset_all()
    store.update("hq-app-01", lambda s, t: s.certs["oa-web"].__setattr__(
        "not_after", (t.date() + timedelta(days=10)).isoformat()))
    rep = sim.probe("hq-app-01")
    check("证书剩 10 天只记 info 预警，不影响 healthy", rep.healthy and any(r.code == "cert_expiring" for r in rep.reasons))

    reset_all()
    check("重置后 4 台全部回到 healthy", all(sim.probe(n).healthy for n in NODE_IDS))

    # 服务恢复后派生指标一并恢复
    store.update("prod-app-01", lambda s, t: s.set_service_state("saas-api", "exited", t))
    store.update("prod-app-01", lambda s, t: s.set_service_state("saas-api", "running", t))
    st = sim.state("prod-app-01")
    check("服务退出再拉起后探针回绿、存活/端口/健康码恢复",
          sim.probe("prod-app-01").healthy and st.current("process_alive@saas-api") == 1
          and st.current("http_status@saas-api") == 200 and st.services["saas-api"].pid is not None)
    reset_all()


# ---------------- 4. 落盘与重启 ----------------


def check_persistence(root: Path, store: NodeStore, clock: Clock) -> None:
    print("\n== 4. 落盘与重启 ==")
    store.reset()

    on_disk = store.path("hq-app-01").read_text(encoding="utf-8")
    check("状态文件是合法 JSON、UTF-8 无 BOM、LF 换行",
          json.loads(on_disk)["node_id"] == "hq-app-01" and not on_disk.startswith("\ufeff") and "\r" not in on_disk)
    check("读回再渲染与文件逐字一致（无损往返）", render(store.load("hq-app-01")) == on_disk)

    # 模拟故障后的状态，再「重启」
    def damage(s, t):
        s.set_metric("disk_used_pct@data", 98.4, t)
        s.set_config("log.rotate.enabled", False)
        s.add_log("ERROR", "logs/oa-web.log", "write failed: No space left on device", t)
        s.set_service_state("crm-api", "exited", t, last_exit=LastExit(at=iso(t), signal="SIGTERM"))

    store.update("hq-app-01", damage)
    clock.advance(minutes=1)
    before = store.path("hq-app-01").read_text(encoding="utf-8")

    store2 = NodeStore(root / "nodes", clock=clock)  # 新的存储对象 = 进程重启后的样子
    sim2 = NodeSimulator(store2)
    obs2 = ObserveService(sim2)
    check("重启后 ensure_initialized 不覆盖已有状态", store2.ensure_initialized() == []
          and store2.path("hq-app-01").read_text(encoding="utf-8") == before)
    check("重启后配置读回一致", obs2.config_get("hq-app-01", "log.rotate.enabled").data.value is False)
    check("重启后指标读回一致", last(obs2.metrics_query("hq-app-01", "disk_used_pct", 15, "data")) == 98.4
          and sim2.state("hq-app-01").volumes["data"].used_pct == 98.4)
    check("重启后日志读回一致", len(obs2.logs_query("hq-app-01", "No space left", 15, 10).data.lines) == 1)
    check("重启后服务状态与探针结论一致", sim2.state("hq-app-01").services["crm-api"].state == "exited"
          and sim2.probe("hq-app-01").status == "down")
    nl = obs2.node_list()
    check("node_list 在节点异常时标出 down 并在 message 写原因",
          [n.status for n in nl.data.nodes] == ["down", "healthy", "healthy", "healthy"]
          and "hq-app-01" in nl.message and "crm-api" in nl.message, nl.message)

    # 真正换一个新进程读
    code = (
        "import sys, json; from pathlib import Path; from opsagent.nodes.simulator import NodeSimulator; "
        "from opsagent.nodes.store import NodeStore; "
        "sim = NodeSimulator(NodeStore(Path(sys.argv[1]))); "
        "st = sim.state('hq-app-01'); "
        "print(json.dumps({'cfg': st.config['log.rotate.enabled'], 'disk': st.volumes['data'].used_pct, "
        "'crm': st.services['crm-api'].state, 'probe': sim.probe('hq-app-01').status}))"
    )
    out = subprocess.run([sys.executable, "-c", code, str(root / "nodes")], capture_output=True, text=True,
                         encoding="utf-8", cwd=str(ROOT), check=False)
    try:
        child = json.loads(out.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        child = {"error": out.stderr[-300:]}
    check("新进程读到同样的状态", child == {"cfg": False, "disk": 98.4, "crm": "exited", "probe": "down"}, str(child))

    # 重置
    store2.reset("hq-app-01")
    check("单台重置回健康基线且不动其他节点", sim2.probe("hq-app-01").healthy
          and sim2.state("hq-app-01").config["log.rotate.enabled"] is True)

    # 坏文件
    path = store2.path("hq-db-01")
    path.write_text("{ 这不是合法的状态文件", encoding="utf-8")
    try:
        store2.load("hq-db-01")
        raised = False
    except NodeStateError:
        raised = True
    check("状态文件损坏：读取抛 NodeStateError，不悄悄重建", raised and "这不是合法" in path.read_text(encoding="utf-8"))
    res = obs2.metrics_query("hq-db-01", "cpu_pct", 15)
    check("损坏的节点在工具层返回 status=error", res.status == "error" and "损坏" in res.message, res.message[:60])
    nl = obs2.node_list()
    check("node_list 把损坏节点标 unknown，其余照常",
          nl.data.nodes[1].status == "unknown" and nl.data.nodes[0].status == "healthy" and "hq-db-01" in nl.message)
    store2.reset("hq-db-01")

    # 字段不合模型（半截状态）
    broken = json.loads(path.read_text(encoding="utf-8"))
    broken["services"]["internal-db"]["state"] = "melting"
    path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
    try:
        store2.load("hq-db-01")
        raised = False
    except NodeStateError:
        raised = True
    check("字段取值不合模型也被拒", raised)
    store2.reset("hq-db-01")

    try:
        store2.path("node-2")
        raised = False
    except UnknownNodeError:
        raised = True
    check("未知节点名被拒（路径不会拼出节点目录之外）", raised)

    # 并发：6 线程 × 10 次，各自 +1，一个都不能丢
    store2.update("ci-01", lambda s, t: s.set_config("selfcheck.counter", 0))

    def bump() -> None:
        for _ in range(10):
            store2.update("ci-01", lambda s, t: s.set_config("selfcheck.counter", s.config["selfcheck.counter"] + 1))

    threads = [threading.Thread(target=bump) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    total = store2.load("ci-01").config["selfcheck.counter"]
    check("6 线程并发更新不丢写（加锁读改写）", total == 60 and not (root / "nodes" / ".lock").exists(), f"counter={total}")
    store2.reset("ci-01")


# ---------------- 5. 时间序列、配置、事故库 ----------------


def check_time_series(root: Path) -> None:
    print("\n== 5. 时间序列、节点数量、事故库 ==")
    clock = Clock()
    store = NodeStore(root / "series", clock=clock)
    sim = NodeSimulator(store)
    obs = ObserveService(sim)
    sim.ensure_initialized()

    ten_ago = clock.now  # 基线最后一个事件的时刻；跳变写在这一刻，再让时钟走 10 分钟
    store.update("hq-app-01", lambda s, t: s.set_metric("disk_used_pct@data", 98.0, ten_ago))
    clock.advance(minutes=10)
    pts = obs.metrics_query("hq-app-01", "disk_used_pct", 30, "data").data.points
    before = [p.value for p in pts if p.ts < iso(ten_ago)]
    after = [p.value for p in pts if p.ts >= iso(ten_ago)]
    check("磁盘 10 分钟前由 42% 跳到 98%：窗口内前半段旧值、后半段新值",
          before and after and set(before) <= {42.1, 42.2, 42.3, 42.4, 42.5} and set(after) == {98.0},
          f"前 {len(before)} 点 {sorted(set(before))}，后 {len(after)} 点 {sorted(set(after))}")
    check("跳变时刻本身出现在序列里（不被步长漏掉）", iso(ten_ago) in [p.ts for p in pts])
    short = obs.metrics_query("hq-app-01", "disk_used_pct", 5, "data").data.points
    check("5 分钟窗口只含新值，终点是当前时刻", {p.value for p in short} == {98.0} and short[-1].ts == iso(clock.now))
    long = obs.metrics_query("hq-app-01", "cpu_pct", 1440).data.points
    check("1440 分钟窗口点数受控（≤ 步长采样 + 事件）", 40 < len(long) < 140, f"{len(long)} 点")
    check("窗口比序列历史长时起点取最早值（不报错）", long[0].value > 0)

    # 日志时间窗
    store.update("hq-app-01", lambda s, t: s.add_log("ERROR", "logs/oa-web.log", "write failed: No space left on device",
                                                    clock.now - timedelta(minutes=20)))
    in_win = obs.logs_query("hq-app-01", "no space left", 30, 10).data.lines
    out_win = obs.logs_query("hq-app-01", "no space left", 10, 10).data.lines
    check("日志按时间窗过滤（20 分钟前的行：30 分钟窗内、10 分钟窗外）", len(in_win) == 1 and len(out_win) == 0)

    # 证书到期日随时钟变化
    left0 = sim.state("hq-app-01").cert_days_left("oa-web", clock.now)
    clock.advance(days=2)
    check("证书剩余天数随时间减少", sim.state("hq-app-01").cert_days_left("oa-web", clock.now) == left0 - 2)

    # 同一时钟下基线完全可复现
    a = NodeStore(root / "a", clock=Clock())
    b = NodeStore(root / "b", clock=Clock())
    a.ensure_initialized()
    b.ensure_initialized()
    check("同一时刻生成的基线逐字相同（种子固定）",
          all(a.path(n).read_text(encoding="utf-8") == b.path(n).read_text(encoding="utf-8") for n in NODE_IDS))

    # 节点数量配置
    s3 = load_settings({"OPSAGENT_DATA_DIR": str(root / "three"), "OPSAGENT_NODE_COUNT": "3"})
    sim3 = NodeSimulator.from_settings(s3)
    sim3.ensure_initialized()
    nl3 = ObserveService(sim3).node_list()
    check("OPSAGENT_NODE_COUNT=3 时只有前 3 台、全部健康、不生成 ci-01",
          [n.node_id for n in nl3.data.nodes] == list(NODE_IDS[:3]) and all(n.status == "healthy" for n in nl3.data.nodes)
          and not (root / "three" / "nodes" / "ci-01").exists())

    # 事故库：未闭环事故号随 node_list 返回
    db = root / "incidents.db"
    conn = init_db(load_settings({}), db)
    ins = ("INSERT INTO incidents (incident_id, node_id, source, severity, dedup_key, detected_at) "
           "VALUES (?, ?, 'alert', 'major', ?, '2026-12-15T09:00:00.000Z')")
    conn.execute(ins, ("INC-SELF-1", "hq-app-01", "hq-app-01:disk"))
    conn.execute(ins, ("INC-SELF-2", "ci-01", "ci-01:disk"))
    conn.execute("UPDATE incidents SET status = 'resolved', closed_at = '2026-12-15T09:05:00.000Z' WHERE incident_id = 'INC-SELF-2'")
    conn.commit()
    conn.close()
    nl = ObserveService(sim, db).node_list()
    ids = {n.node_id: n.open_incident_id for n in nl.data.nodes}
    check("node_list 带出未闭环事故号，已闭环的不算",
          ids["hq-app-01"] == "INC-SELF-1" and ids["ci-01"] is None and ids["hq-db-01"] is None, str(ids))
    empty = root / "empty.db"
    side = sqlite3.connect(empty)
    side.execute("CREATE TABLE unrelated (x)")
    side.commit()
    side.close()
    check("事故库存在但没建表时不报错", ObserveService(sim, empty).node_list().status == "ok")

    try:
        sim.metric_series("hq-app-01", "cpu_pct", 15, "no-such")
        raised = False
    except MetricNotFound:
        raised = True
    check("门面对不存在的对象抛 MetricNotFound", raised)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="opsagent-nodes-") as tmp:
        root = Path(tmp)
        clock = Clock()
        store, sim, obs = check_init(root, clock)
        check_queries(sim, obs)
        check_probe_rules(store, sim, clock)
        check_persistence(root, store, clock)
        check_time_series(root)
    print()
    if _failures:
        print(f"节点自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("节点自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
