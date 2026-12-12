"""四台模拟节点的健康基线（屿杉科技虚构设定集的服务器清单）。

基线只在「节点初始化」和「重置」时生成一次，之后状态以落盘的 state.json 为准。
同一节点同一时刻生成的基线完全一致（随机数种子固定为节点名），便于复现与自检。

服务名、指标名、配置键、日志关键词都取自 content/sop 与 content/scenarios：
- 服务：oa-web / expense-api / crm-api / log-rotate-job（hq-app-01）、internal-db / backup-agent（hq-db-01）、
  saas-api / saas-worker / scheduler（prod-app-01）、git-host / ci-runner / artifact-repo（ci-01）。
- 基线里不会出现任何故障关键词（No space left、Out of memory、certificate has expired、worker blocked、
  too many connections、Address already in use、permission denied 等），这些只由故障注入器写入。

数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from opsagent.nodes.model import (
    SCHEMA_VERSION,
    BackupState,
    CertState,
    CertStoreEntry,
    DependencyState,
    FileState,
    JobState,
    LogFileState,
    LogRecord,
    NodeState,
    ServiceState,
    VolumeState,
    iso,
)

NODE_IDS: tuple[str, ...] = ("hq-app-01", "hq-db-01", "prod-app-01", "ci-01")

_HISTORY_MIN = 120  # 指标与日志基线覆盖最近 2 小时
_STEP_MIN = 5
_STARTED_MIN = 20 * 60  # 服务 20 小时前启动


class _Builder:
    """基线构造器：按固定种子生成带轻微波动的指标事件与日志行。"""

    def __init__(self, node_id: str, now: datetime) -> None:
        self.node_id = node_id
        self.now = now
        self.rng = random.Random(f"opsagent-baseline:{node_id}")
        self.metrics: dict[str, list[tuple[str, float]]] = {}
        self.logs: list[LogRecord] = []

    def at(self, minutes_ago: float) -> datetime:
        return self.now - timedelta(minutes=minutes_ago)

    def flat(self, key: str, value: float) -> float:
        self.metrics[key] = [(iso(self.at(_STARTED_MIN)), float(value))]
        return float(value)

    def wobble(self, key: str, center: float, spread: float, *, lo: float = 0.0, hi: float | None = None,
               digits: int = 1) -> float:
        """围绕 center 小幅波动，每 5 分钟一个事件，最后一个事件在「现在」。返回当前值。"""
        events: list[tuple[str, float]] = []
        for m in range(_HISTORY_MIN, -1, -_STEP_MIN):
            v = center + self.rng.uniform(-spread, spread)
            v = max(lo, v if hi is None else min(hi, v))
            events.append((iso(self.at(m)), round(v, digits) if digits else float(round(v))))
        self.metrics[key] = events
        return events[-1][1]

    def ramp(self, key: str, start: float, per_min: float) -> float:
        """缓慢单调增长（日志文件大小）。返回当前值。"""
        events = [
            (iso(self.at(m)), round(start + per_min * (_HISTORY_MIN - m), 1))
            for m in range(_HISTORY_MIN, -1, -_STEP_MIN)
        ]
        self.metrics[key] = events
        return events[-1][1]

    def log(self, minutes_ago: float, level: str, source: str, message: str) -> None:
        self.logs.append(LogRecord(ts=iso(self.at(minutes_ago)), level=level, source=source, message=message))  # type: ignore[arg-type]

    # ---- 常用组合 ----

    def service(self, name: str, kind: str, *, port: int | None, run_as: str, pid: int, log_file: str | None,
                health: str | None = None, tls: bool = False, pool: int | None = None, mem_limit_mb: int | None = None,
                rt_ms: int = 50) -> ServiceState:
        return ServiceState(
            name=name, kind=kind, state="running", port=port, pid=pid, started_at=iso(self.at(_STARTED_MIN)),
            run_as=run_as, health_path=health, tls=tls, log_file=log_file, pool_size=pool,
            mem_limit_mb=mem_limit_mb, normal_response_ms=rt_ms,
        )

    def service_metrics(self, svc: ServiceState, *, cpu: float, rss: float, busy: float | None = None) -> None:
        n = svc.name
        self.flat(f"process_alive@{n}", 1)
        if svc.port is not None:
            self.flat(f"port_open@{n}", 1)
        if svc.health_path:
            self.flat(f"http_status@{n}", 200)
            self.wobble(f"response_ms@{n}", svc.normal_response_ms, svc.normal_response_ms * 0.2, lo=5, digits=0)
        self.wobble(f"cpu_pct@{n}", cpu, max(cpu * 0.2, 0.3), lo=0, hi=60)
        self.wobble(f"mem_rss_mb@{n}", rss, rss * 0.015, digits=0)
        if busy is not None and svc.pool_size:
            self.wobble(f"worker_busy@{n}", busy, max(busy * 0.4, 1), lo=0, hi=svc.pool_size * 0.5, digits=0)

    def service_logs(self, svc: ServiceState) -> None:
        """服务启动行 + 每 10 分钟一条健康检查 + 每 15 分钟一条业务行。"""
        if not svc.log_file:
            return
        port = f" port={svc.port}" if svc.port else ""
        self.log(_STARTED_MIN, "INFO", svc.log_file, f"service started pid={svc.pid}{port}")
        if svc.health_path:
            for m in range(8, _HISTORY_MIN, 10):
                ms = int(svc.normal_response_ms * self.rng.uniform(0.8, 1.2))
                self.log(m, "INFO", svc.log_file, f"GET {svc.health_path} 200 {ms}ms")

    def volume(self, name: str, mount: str, total_gb: int, used_pct: float) -> VolumeState:
        current = self.wobble(f"disk_used_pct@{name}", used_pct, 0.1, lo=0, hi=89)
        return VolumeState(name=name, mount=mount, total_gb=total_gb, used_pct=current)

    def log_file(self, path: str, owner: str, start_mb: float, rate_mb_min: float) -> LogFileState:
        """日志文件大小按每分钟 rate_mb_min 缓慢增长（log_bytes 单位是字节）。"""
        self.ramp(f"log_bytes@{path}", start_mb, rate_mb_min)
        self.metrics[f"log_bytes@{path}"] = [(ts, float(round(v * 1024 * 1024))) for ts, v in self.metrics[f"log_bytes@{path}"]]
        self.wobble(f"log_rate_mb_per_min@{path}", rate_mb_min, rate_mb_min * 0.1, lo=0, digits=3)
        return LogFileState(path=path, owner=owner, last_rotate_result="ok", last_rotate_at=iso(self.at(360)))

    def cert(self, name: str, subject: str, days_left: int, path: str) -> CertState:
        not_after = (self.now.astimezone(timezone.utc).date() + timedelta(days=days_left)).isoformat()
        return CertState(name=name, subject=subject, not_after=not_after, path=path)

    def last_daily(self, hour: int, minute: int = 0) -> datetime:
        """最近一次已经过去的每日 hour:minute（UTC）。"""
        t = self.now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return t if t <= self.now else t - timedelta(days=1)

    def job(self, name: str, schedule: str, period_h: int, last_run: datetime) -> JobState:
        return JobState(name=name, schedule=schedule, period_h=period_h, last_run=iso(last_run),
                        next_run=iso(last_run + timedelta(hours=period_h)))

    def finish(self, *, role: str, description: str, hosted: list[str], conn_limit: int | None,
               services: list[ServiceState], volumes: list[VolumeState], config: dict, aliases: dict[str, str],
               **extra) -> NodeState:
        self.logs.sort(key=lambda r: r.ts)
        return NodeState(
            schema_version=SCHEMA_VERSION, node_id=self.node_id, role=role, description=description,
            hosted_systems=hosted, created_at=iso(self.now), updated_at=iso(self.now), conn_limit=conn_limit,
            services={s.name: s for s in services}, volumes={v.name: v for v in volumes},
            config=config, config_aliases=aliases, metrics=self.metrics, logs=self.logs, **extra,
        )


def _node_metrics(b: _Builder, *, cpu: float, mem: float, conns: float) -> None:
    b.wobble("cpu_pct", cpu, 5, lo=3, hi=70)
    b.wobble("mem_used_pct", mem, 2, lo=10, hi=80)
    b.wobble("conn_count", conns, max(conns * 0.12, 2), lo=1, digits=0)


# ---------- hq-app-01：OA 协同、财务报销、CRM ----------


def _hq_app_01(b: _Builder) -> NodeState:
    oa = b.service("oa-web", "http", port=8080, run_as="oaweb", pid=2101, log_file="logs/oa-web.log",
                   health="/health", tls=True, pool=32, rt_ms=40)
    exp = b.service("expense-api", "http", port=8090, run_as="oaweb", pid=2188, log_file="logs/expense-api.log",
                    health="/health", pool=16, rt_ms=55)
    crm = b.service("crm-api", "http", port=8100, run_as="oaweb", pid=2260, log_file="logs/crm-api.log",
                    health="/health", pool=16, rt_ms=62)
    rot = b.service("log-rotate-job", "job", port=None, run_as="oaweb", pid=2310, log_file="logs/app.log")

    _node_metrics(b, cpu=34, mem=52, conns=86)
    b.service_metrics(oa, cpu=14, rss=820, busy=6)
    b.service_metrics(exp, cpu=6, rss=410, busy=2)
    b.service_metrics(crm, cpu=11, rss=690, busy=4)
    b.service_metrics(rot, cpu=0.5, rss=48)
    volumes = [b.volume("system", "/", 100, 31.0), b.volume("data", "/data", 200, 42.3)]
    log_files = {
        p: b.log_file(p, o, mb, r)
        for p, o, mb, r in [
            ("logs/app.log", "log-rotate-job", 96, 0.02),
            ("logs/oa-web.log", "oa-web", 180, 0.05),
            ("logs/expense-api.log", "expense-api", 74, 0.03),
            ("logs/crm-api.log", "crm-api", 120, 0.04),
        ]
    }

    for svc in (oa, exp, crm, rot):
        b.service_logs(svc)
    for m in range(5, _HISTORY_MIN, 15):
        b.log(m, "INFO", "logs/oa-web.log", f"GET /oa/todo 200 {int(oa.normal_response_ms * b.rng.uniform(0.7, 1.3))}ms")
        b.log(m + 3, "INFO", "logs/expense-api.log", "POST /expense/submit 201 88ms")
        b.log(m + 6, "INFO", "logs/crm-api.log", "GET /crm/customers 200 71ms")
    b.log(360, "INFO", "logs/app.log", "log rotate ok file=logs/oa-web.log archived=logs/oa-web.log.1.gz")
    b.log(720, "INFO", "logs/app.log", "cert check service=oa-web days_left=214 status=valid")
    data_pct = volumes[1].used_pct
    for m in (30, 60, 90, 120):
        b.log(m, "INFO", "logs/app.log", f"disk check volume=data used={data_pct}%")
    oa_sync_last = b.now.replace(minute=0, second=0, microsecond=0)
    b.log((b.now - oa_sync_last).total_seconds() / 60, "INFO", "logs/app.log", "cron job oa-sync finished status=ok duration=12s")

    return b.finish(
        role="app", description="总部应用服务器", hosted=["OA 协同", "财务报销", "CRM"], conn_limit=None,
        services=[oa, exp, crm, rot], volumes=volumes,
        certs={"oa-web": b.cert("oa-web", "oa-web.internal", 214, "conf/tls/oa-web.pem")},
        cert_store=[
            CertStoreEntry(store_id="cs-oa-2027", subject="oa-web.internal",
                           not_after=(b.now.date() + timedelta(days=365)).isoformat(), status="valid"),
        ],
        log_files=log_files,
        jobs={"oa-sync": b.job("oa-sync", "hourly :00", 1, oa_sync_last)},
        config={
            "log.rotate.enabled": True, "log.level": "info", "log.dir": "logs/",
            "fs.logs.owner": "oaweb", "fs.logs.group": "oaweb", "fs.logs.mode": "0750",
            "service.oa-web.port": 8080, "service.oa-web.pool.size": 32,
            "service.oa-web.tls.cert": "conf/tls/oa-web.pem", "service.oa-web.db.pool_max_idle": 20,
            "service.expense-api.port": 8090, "service.expense-api.pool.size": 16,
            "service.crm-api.port": 8100, "service.crm-api.pool.size": 16, "service.crm-api.timeout_ms": 3000,
            "scheduler.jobs.oa-sync.enabled": True,
        },
        aliases={"pool.size": "service.crm-api.pool.size", "timeout_ms": "service.crm-api.timeout_ms"},
    )


# ---------- hq-db-01：内部系统数据库（模拟库） ----------


def _hq_db_01(b: _Builder) -> NodeState:
    db = b.service("internal-db", "db", port=5432, run_as="dbsim", pid=1402, log_file="logs/internal-db.log", rt_ms=5)
    agent = b.service("backup-agent", "job", port=None, run_as="dbsim", pid=1455, log_file="logs/backup.log")

    _node_metrics(b, cpu=27, mem=68, conns=72)
    b.service_metrics(db, cpu=21, rss=5200)
    b.service_metrics(agent, cpu=0.8, rss=64)
    volumes = [b.volume("system", "/", 100, 36.0), b.volume("data", "/data", 500, 58.4),
               b.volume("backup", "/backup", 800, 61.2)]
    log_files = {
        p: b.log_file(p, o, mb, r)
        for p, o, mb, r in [("logs/internal-db.log", "internal-db", 210, 0.04), ("logs/backup.log", "backup-agent", 12, 0.002)]
    }

    for svc in (db, agent):
        b.service_logs(svc)
    conns = b.metrics["conn_count"][-1][1]
    for m in range(6, _HISTORY_MIN, 10):
        idle = int(conns * 0.72)
        b.log(m, "INFO", "logs/internal-db.log", f"connections active={int(conns) - idle} idle={idle} max=200")
    for m in (25, 55, 85, 115):
        b.log(m, "INFO", "logs/internal-db.log", "checkpoint complete")
    last = b.last_daily(1, 30)
    b.log((b.now - last).total_seconds() / 60, "INFO", "logs/backup.log",
          "backup finished job=db-nightly result=ok duration=412s target=backup-store:9000")

    return b.finish(
        role="db-sim", description="总部数据库服务器", hosted=["内部系统数据库（模拟库）"], conn_limit=200,
        services=[db, agent], volumes=volumes, log_files=log_files,
        jobs={"db-nightly": b.job("db-nightly", "daily 01:30", 24, last)},
        backups={"db-nightly": BackupState(name="db-nightly", target="backup-store:9000", last_result="ok",
                                           last_run_at=iso(last), last_success_at=iso(last))},
        dependencies={"backup-store": DependencyState(name="backup-store", host="backup-store.internal", port=9000)},
        config={
            "log.rotate.enabled": True, "log.level": "info", "log.dir": "logs/",
            "fs.logs.owner": "dbsim", "fs.logs.group": "dbsim", "fs.logs.mode": "0750",
            "service.internal-db.port": 5432, "service.internal-db.max_connections": 200,
            "backup.db-nightly.target": "backup-store:9000", "scheduler.jobs.db-nightly.enabled": True,
        },
        aliases={},
    )


# ---------- prod-app-01：对外 SaaS 平台生产实例（模拟） ----------


def _prod_app_01(b: _Builder) -> NodeState:
    api = b.service("saas-api", "http", port=8443, run_as="saasapi", pid=3120, log_file="logs/saas-api.log",
                    health="/health", tls=True, pool=64, rt_ms=52)
    worker = b.service("saas-worker", "worker", port=None, run_as="saasapi", pid=3188, log_file="logs/saas-worker.log",
                       mem_limit_mb=2048)
    sched = b.service("scheduler", "scheduler", port=None, run_as="saasapi", pid=3201, log_file="logs/scheduler.log")

    _node_metrics(b, cpu=41, mem=61, conns=140)
    b.service_metrics(api, cpu=22, rss=1450, busy=18)
    b.service_metrics(worker, cpu=12, rss=1100)
    b.service_metrics(sched, cpu=0.6, rss=90)
    volumes = [b.volume("system", "/", 100, 33.0), b.volume("data", "/data", 400, 47.1)]
    log_files = {
        p: b.log_file(p, o, mb, r)
        for p, o, mb, r in [
            ("logs/saas-api.log", "saas-api", 260, 0.06),
            ("logs/saas-worker.log", "saas-worker", 88, 0.03),
            ("logs/scheduler.log", "scheduler", 9, 0.002),
        ]
    }

    for svc in (api, worker, sched):
        b.service_logs(svc)
    for m in range(5, _HISTORY_MIN, 15):
        b.log(m, "INFO", "logs/saas-api.log", f"GET /api/v1/orders 200 {int(api.normal_response_ms * b.rng.uniform(0.7, 1.3))}ms")
        b.log(m + 4, "INFO", "logs/saas-worker.log", f"queue drained size={b.rng.randint(3, 40)}")
    nb = b.last_daily(2, 0)
    rp = b.last_daily(6, 0)
    b.log((b.now - nb).total_seconds() / 60, "INFO", "logs/scheduler.log", "cron job nightly-backup finished status=ok")
    b.log((b.now - rp).total_seconds() / 60, "INFO", "logs/scheduler.log", "cron job saas-report finished status=ok")
    b.log(720, "INFO", "logs/saas-api.log", "cert check service=saas-api days_left=163 status=valid")

    return b.finish(
        role="app", description="产品线应用服务器", hosted=["对外 SaaS 平台生产实例（模拟）"], conn_limit=None,
        services=[api, worker, sched], volumes=volumes,
        certs={"saas-api": b.cert("saas-api", "saas-api.internal", 163, "conf/tls/saas-api.pem")},
        cert_store=[
            CertStoreEntry(store_id="cs-saas-2027", subject="saas-api.internal",
                           not_after=(b.now.date() + timedelta(days=365)).isoformat(), status="valid"),
        ],
        log_files=log_files,
        jobs={"nightly-backup": b.job("nightly-backup", "daily 02:00", 24, nb),
              "saas-report": b.job("saas-report", "daily 06:00", 24, rp)},
        backups={"nightly-backup": BackupState(name="nightly-backup", target=None, last_result="ok",
                                               last_run_at=iso(nb), last_success_at=iso(nb))},
        config={
            "log.rotate.enabled": True, "log.level": "info", "log.dir": "logs/",
            "fs.logs.owner": "saasapi", "fs.logs.group": "saasapi", "fs.logs.mode": "0750",
            "service.saas-api.port": 8443, "service.saas-api.pool.size": 64, "service.saas-api.timeout_ms": 3000,
            "service.saas-api.tls.cert": "conf/tls/saas-api.pem", "service.saas-worker.mem_limit_mb": "2048M",
            "scheduler.jobs.nightly-backup.enabled": True, "scheduler.jobs.saas-report.enabled": True,
        },
        aliases={"pool.size": "service.saas-api.pool.size", "timeout_ms": "service.saas-api.timeout_ms"},
    )


# ---------- ci-01：代码托管、CI 构建、制品库 ----------


def _ci_01(b: _Builder) -> NodeState:
    git = b.service("git-host", "http", port=3000, run_as="ci", pid=4102, log_file="logs/git-host.log",
                    health="/health", pool=16, rt_ms=45)
    runner = b.service("ci-runner", "ci", port=None, run_as="ci", pid=4721, log_file="logs/ci-runner.log", pool=4)
    repo = b.service("artifact-repo", "http", port=8081, run_as="ci", pid=4190, log_file="logs/artifact-repo.log",
                     health="/health", pool=16, rt_ms=60)

    _node_metrics(b, cpu=38, mem=57, conns=40)
    b.service_metrics(git, cpu=7, rss=520, busy=2)
    b.service_metrics(runner, cpu=22, rss=1800)
    b.wobble("worker_busy@ci-runner", 2, 1, lo=0, hi=3, digits=0)  # 4 个并行构建位，平时占 1–3 个
    b.service_metrics(repo, cpu=5, rss=640, busy=3)
    volumes = [b.volume("system", "/", 100, 40.0), b.volume("data", "/data", 500, 52.3),
               b.volume("artifacts", "/artifacts", 1000, 63.5)]
    log_files = {
        p: b.log_file(p, o, mb, r)
        for p, o, mb, r in [
            ("logs/git-host.log", "git-host", 64, 0.02),
            ("logs/ci-runner.log", "ci-runner", 310, 0.08),
            ("logs/artifact-repo.log", "artifact-repo", 48, 0.02),
        ]
    }

    for svc in (git, runner, repo):
        b.service_logs(svc)
    for i, started in enumerate((50, 35, 20, 8)):
        build = 412 + i
        b.log(started, "INFO", "logs/ci-runner.log", f"job started id=build-{build} repo=saas-web branch=main")
        if started > 10:
            b.log(started - 6, "INFO", "logs/ci-runner.log", f"job finished id=build-{build} status=success duration=360s")
            b.log(started - 6, "INFO", "logs/artifact-repo.log", f"artifact stored id=build-{build} size=48MB")

    return b.finish(
        role="ci", description="代码与持续集成服务器", hosted=["代码托管", "CI 构建", "制品库"], conn_limit=None,
        services=[git, runner, repo], volumes=volumes, log_files=log_files,
        files={"artifacts.idx": FileState(path="artifacts.idx", size_kb=2048, checksum_ok=True)},
        config={
            "log.rotate.enabled": True, "log.level": "info", "log.dir": "logs/",
            "fs.logs.owner": "ci", "fs.logs.group": "ci", "fs.logs.mode": "0750",
            "service.git-host.port": 3000, "service.ci-runner.max_parallel_jobs": 4,
            "service.artifact-repo.port": 8081, "service.artifact-repo.index.path": "data/artifacts.idx",
        },
        aliases={},
    )


_BUILDERS = {"hq-app-01": _hq_app_01, "hq-db-01": _hq_db_01, "prod-app-01": _prod_app_01, "ci-01": _ci_01}


def build_baseline(node_id: str, now: datetime) -> NodeState:
    """生成某节点的健康基线状态。node_id 不在四台节点内时抛 KeyError。"""
    if node_id not in _BUILDERS:
        raise KeyError(node_id)
    return _BUILDERS[node_id](_Builder(node_id, now.astimezone(timezone.utc)))
