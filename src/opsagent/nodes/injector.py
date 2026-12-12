"""故障注入器：按场景定义（content/scenarios/*.json）把目标节点改成故障态，并提供一键复位。

口径：
- 读场景文件的 target_node 与 injection.action / params，经 NodeStore.update（带锁、原子替换）改状态；
  不直接碰 state.json。状态模型字段与探针规则不改，只用现有字段与 model.py 的 set_* / add_log 写入口。
- 一次注入同时改四类东西，保证状态、指标、日志、配置互不矛盾：服务状态、指标事件、日志行、配置值（及证书、卷、依赖、备份、文件校验）。
  故障起点放在「现在」之前（10–120 分钟不等），这样诊断侧按「持续 N 分钟」判断时有历史可看；
  起点之后的基线噪声事件与基线健康日志会先清掉，避免「宕机之后还有 200」这类自相矛盾。
- 重复注入：明确报错（AlreadyInjected），不做幂等覆盖。判据是注入记录 <data_dir>/injections/active.json；
  同一节点同时只允许一个场景的故障（这样「该节点点亮了哪些探针规则」才对得上具体场景）。
- 注入记录（场景 id、节点、时间、动作与参数）是本次运行的标准答案，单独存放在 injections/ 下，
  不在 nodes/ 里，MCP 观测工具读不到。复位清空记录，并把 4 台节点整体重置为健康基线。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from opsagent.config import Settings
from opsagent.nodes.model import LastExit, NodeState, VolumeSmart, iso, parse_iso
from opsagent.nodes.probe import HealthReport, Reason, evaluate
from opsagent.nodes.series import value_at
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError

RECORD_VERSION = 1
_MB = 1024 * 1024


class InjectorError(RuntimeError):
    """场景定义缺失/不合法，或注入前置条件不满足。"""


class AlreadyInjected(InjectorError):
    """目标节点已有未复位的注入。"""


# ---------- 预期探针结论（场景文件没有这个字段，由注入器口径集中定义） ----------


@dataclass(frozen=True)
class Expectation:
    status: str  # degraded / down
    rules: frozenset[str]  # 应点亮的 warning / critical 规则（info 不计）


EXPECTED: dict[str, Expectation] = {
    "S01": Expectation("down", frozenset({"disk_high", "health_bad_status"})),
    "S02": Expectation("down", frozenset({"service_not_running"})),
    "S03": Expectation("degraded", frozenset({"mem_used_pct_high"})),
    "S04": Expectation("down", frozenset({"health_no_response", "pool_saturated"})),
    "S05": Expectation("down", frozenset({"health_bad_status"})),
    "S06": Expectation("down", frozenset({"service_not_running"})),
    "S07": Expectation("down", frozenset({"cert_expired"})),
    "S08": Expectation("degraded", frozenset({"log_rotate_failed"})),
    "S09": Expectation("down", frozenset({"smart_failing"})),
    "S10": Expectation("degraded", frozenset({"backup_failed", "dependency_down"})),
    "S11": Expectation("down", frozenset({"file_corrupted"})),
    "S12": Expectation("down", frozenset({"cert_expired", "health_no_response", "pool_saturated"})),
}


# ---------- 状态改写工具 ----------


class _Ctx:
    """一次注入的上下文：待改状态 + 「现在」。所有写入都发生在 NodeStore.update 的回调里。"""

    def __init__(self, state: NodeState, now: datetime) -> None:
        self.state = state
        self.now = now

    def ago(self, minutes: float) -> datetime:
        return self.now - timedelta(minutes=minutes)

    def log(self, level: str, source: str, message: str, minutes_ago: float) -> None:
        self.state.add_log(level, source, message, self.ago(minutes_ago))

    def prune(self, keys: list[str], since: datetime, *, inclusive: bool = False) -> None:
        """删掉这些指标在 since 之后的事件（基线噪声），至少保留一个事件。"""
        cut = iso(since)
        for key in keys:
            events = self.state.metrics.get(key)
            if not events:
                continue
            kept = [e for e in events if (e[0] < cut if inclusive else e[0] <= cut)]
            self.state.metrics[key] = kept or [events[0]]

    def put(self, key: str, value: float, minutes_ago: float) -> None:
        """在 minutes_ago 分钟前写一个变化事件，且让它成为该指标的当前值（清掉其后的基线事件）。"""
        ts = self.ago(minutes_ago)
        self.prune([key], ts)
        self.state.set_metric(key, value, ts)

    def value_at(self, key: str, minutes_ago: float) -> float:
        events = self.state.metrics.get(key)
        if not events:
            raise InjectorError(f"节点 {self.state.node_id} 没有指标 {key}，场景与基线不匹配")
        return value_at(events, iso(self.ago(minutes_ago)))

    def ramp(self, key: str, end: float, minutes: int, *, step: int = 10, digits: int = 1) -> float:
        """从「minutes 分钟前的当前值」线性爬到 end（终点在现在）。返回起点值。"""
        if minutes % step:
            raise InjectorError("内部错误：爬升时长必须是步长的整数倍")
        start = self.value_at(key, minutes)
        since = self.ago(minutes)
        self.prune([key], since, inclusive=True)
        n = minutes // step
        for i in range(n + 1):
            self.state.set_metric(key, round(start + (end - start) * i / n, digits), since + timedelta(minutes=i * step))
        return start

    def drop_logs(self, pred: Callable[[Any], bool]) -> None:
        self.state.logs[:] = [r for r in self.state.logs if not pred(r)]

    def service(self, name: str):
        svc = self.state.services.get(name)
        if svc is None:
            raise InjectorError(f"节点 {self.state.node_id} 没有服务 {name}，可用：{', '.join(self.state.services)}")
        return svc

    def drop_health_ok_logs(self, svc_name: str, since_minutes: float) -> None:
        svc = self.service(svc_name)
        cut = iso(self.ago(since_minutes))
        self.drop_logs(lambda r: r.source == svc.log_file and r.ts > cut and r.message.startswith("GET /health 200"))


def _lin(start: float, end: float, total_min: float, minutes_ago: float) -> float:
    return start + (end - start) * (total_min - minutes_ago) / total_min


def _service_keys(name: str) -> list[str]:
    return [f"{m}@{name}" for m in ("process_alive", "port_open", "http_status", "response_ms", "cpu_pct", "mem_rss_mb", "worker_busy")]


def _stop_service(ctx: _Ctx, name: str, minutes_ago: float, last_exit: LastExit) -> None:
    ctx.service(name)
    ts = ctx.ago(minutes_ago)
    ctx.prune(_service_keys(name), ts)
    ctx.state.set_service_state(name, "exited", ts, last_exit=last_exit)
    ctx.drop_health_ok_logs(name, minutes_ago)


def _grow_log(ctx: _Ctx, path: str, factor: float, minutes: int) -> None:
    """日志文件无法轮转后的加速增长：速率乘 factor，体积从 minutes 分钟前起线性涨到现在。"""
    rate_key, bytes_key = f"log_rate_mb_per_min@{path}", f"log_bytes@{path}"
    if rate_key not in ctx.state.metrics or bytes_key not in ctx.state.metrics:
        return
    rate = ctx.value_at(rate_key, minutes) * factor
    start = ctx.value_at(bytes_key, minutes)
    ctx.ramp(bytes_key, start + rate * minutes * _MB, minutes, digits=0)
    ctx.prune([rate_key], ctx.ago(minutes), inclusive=True)
    ctx.state.set_metric(rate_key, round(rate, 3), ctx.ago(minutes))


# ---------- 注入动作 ----------
# 每个动作：(ctx, params) -> None，只改 ctx.state。动作名与场景文件 injection.action 一一对应。


def _fill_disk_by_log(ctx: _Ctx, p: dict) -> None:
    st, minutes = ctx.state, 90
    volume, file, to_pct = p["volume"], p["file"], float(p["fill_to_pct"])
    if volume not in st.volumes:
        raise InjectorError(f"节点 {st.node_id} 没有卷 {volume}")
    if file not in st.log_files:
        raise InjectorError(f"节点 {st.node_id} 没有日志文件 {file}")
    vol = st.volumes[volume]
    src = ctx.value_at(f"disk_used_pct@{volume}", minutes)

    # 配置：关闭轮转
    for key, value in p.get("disable_config", {}).items():
        st.set_config(key, value)

    # 指标：磁盘使用率与日志体积同步上涨（体积涨幅按卷容量折算）
    ctx.ramp(f"disk_used_pct@{volume}", to_pct, minutes)
    grown = (to_pct - src) / 100 * vol.total_gb * 1024 * _MB
    ctx.ramp(f"log_bytes@{file}", ctx.value_at(f"log_bytes@{file}", minutes) + grown, minutes, digits=0)
    ctx.prune([f"log_rate_mb_per_min@{file}"], ctx.ago(minutes), inclusive=True)
    st.set_metric(f"log_rate_mb_per_min@{file}", round(grown / _MB / minutes, 3), ctx.ago(minutes))

    # 日志：磁盘检查行与使用率曲线一致；写满后各服务写日志失败、健康检查 500
    # 磁盘检查行由基线写在轮转任务的日志里（不一定是被写满的那个文件），按内容跨文件清理，再写回原来的文件
    cut = iso(ctx.ago(minutes))
    check_prefix = f"disk check volume={volume}"
    check_src = next((r.source for r in st.logs if r.ts > cut and r.message.startswith(check_prefix)), file)
    ctx.drop_logs(lambda r: r.ts > cut and r.message.startswith(check_prefix))
    for m in (80, 60, 40, 20, 5):
        v = round(_lin(src, to_pct, minutes, m), 1)
        ctx.log("WARN" if v >= 90 else "INFO", check_src, f"{check_prefix} used={v}%", m)
    ctx.log("ERROR", file, f"write failed: No space left on device path={file}", 8)
    for svc in st.services.values():
        if not svc.health_path:
            continue
        ctx.put(f"http_status@{svc.name}", 500, 8)
        ctx.put(f"response_ms@{svc.name}", 120, 8)
        ctx.drop_health_ok_logs(svc.name, 8)
        if svc.log_file:
            ctx.log("ERROR", svc.log_file, f"write {svc.log_file} failed: No space left on device", 7)
            ctx.log("ERROR", svc.log_file, f"GET {svc.health_path} 500 120ms", 4)
            ctx.log("ERROR", svc.log_file, f"GET {svc.health_path} 500 118ms", 1)


def _kill_process(ctx: _Ctx, p: dict) -> None:
    name, sig, minutes = p["service"], p.get("signal", "SIGTERM"), 12
    if sig not in ("SIGTERM", "SIGKILL"):
        raise InjectorError(f"不支持的信号 {sig}，只支持 SIGTERM / SIGKILL")
    svc = ctx.service(name)
    _stop_service(ctx, name, minutes, LastExit(at=iso(ctx.ago(minutes)), signal=sig))
    if svc.log_file:
        ctx.log("WARN", svc.log_file, f"received {sig}, shutting down", minutes)
        ctx.log("ERROR", svc.log_file, f"service {name} terminated by signal {sig} pid={svc.pid or 'n/a'}", minutes)
    peer = ctx.state.services.get("scheduler")
    if peer and peer.log_file:
        ctx.log("WARN", peer.log_file, f"upstream {name} connection refused", minutes - 2)


def _leak_memory(ctx: _Ctx, p: dict) -> None:
    name, growth, minutes = p["service"], float(p["growth_mb_per_hour"]), 120
    svc = ctx.service(name)
    if not svc.log_file:
        raise InjectorError(f"服务 {name} 没有日志文件")
    start = ctx.value_at(f"mem_rss_mb@{name}", minutes)
    ctx.ramp(f"mem_rss_mb@{name}", round(start + growth * minutes / 60), minutes, digits=0)
    ctx.ramp("mem_used_pct", 90.0, minutes)
    ctx.state.set_config(f"service.{name}.mem_limit_mb", p.get("mem_limit_mb", "unset"))
    svc.mem_limit_mb = None
    end = start + growth * minutes / 60
    for m in (60, 40, 20):
        ctx.log("WARN", svc.log_file, f"memory usage high rss={int(_lin(start, end, minutes, m))}MB limit=unset", m)
    for i, m in enumerate((12, 8, 4), 1):
        ctx.log("WARN", svc.log_file, f"allocation failed size=64MB retry={i}", m)


def _block_pool(ctx: _Ctx, name: str, pool_size: int | None, minutes: int = 20) -> None:
    svc = ctx.service(name)
    if not svc.health_path or not svc.pool_size or not svc.log_file:
        raise InjectorError(f"服务 {name} 不是带线程池的 HTTP 服务")
    if pool_size is not None and pool_size != svc.pool_size:
        raise InjectorError(f"场景 pool_size={pool_size} 与节点上 {name} 的 pool.size={svc.pool_size} 不一致")
    ctx.put(f"worker_busy@{name}", svc.pool_size, minutes)
    ctx.put(f"http_status@{name}", 0, minutes)
    ctx.put(f"response_ms@{name}", 0, minutes)
    ctx.put(f"cpu_pct@{name}", 3, minutes)
    ctx.drop_health_ok_logs(name, minutes)
    for m in range(minutes, 0, -4):
        ctx.log("WARN", svc.log_file, f"worker blocked thread=w-{int(m) % svc.pool_size + 1} waiting on lock app.cache.refresh", m)
    for m in range(minutes - 2, 0, -6):
        ctx.log("WARN", svc.log_file, f"GET {svc.health_path} timeout after 5000ms", m)


def _block_worker_pool(ctx: _Ctx, p: dict) -> None:
    _block_pool(ctx, p["service"], p.get("pool_size"))


def _drift_config(ctx: _Ctx, p: dict) -> None:
    st = ctx.state
    resolved = st.resolve_config_key(p["key"])
    if resolved is None:
        raise InjectorError(f"节点 {st.node_id} 没有配置项 {p['key']!r}")
    if st.config[resolved] != p["design_value"]:
        raise InjectorError(f"配置项 {resolved} 当前值 {st.config[resolved]!r} 不是设计值 {p['design_value']!r}，节点不在基线")
    parts = resolved.split(".")
    if parts[0] != "service" or len(parts) < 3:
        raise InjectorError(f"配置项 {resolved} 不是服务级配置，当前只支持 service.<名>.<项>")
    name = parts[1]
    svc = ctx.service(name)
    st.set_config(resolved, p["value"])

    if "occupant" in p:
        # 端口被改成别的服务已占的端口：服务重启绑定失败，退出（运行时端口 svc.port 仍是设计值）
        occ = ctx.service(p["occupant"])
        if occ.state != "running" or occ.port != p["value"]:
            raise InjectorError(f"占用者 {occ.name} 并未在 {p['value']} 端口运行")
        minutes = 15
        _stop_service(ctx, name, minutes, LastExit(at=iso(ctx.ago(minutes)), code=1))
        ctx.log("INFO", "logs/app.log", f"config set {resolved}={p['value']} (was {p['design_value']})", minutes + 1)
        ctx.log("INFO", svc.log_file, f"restarting service {name}", minutes + 0.5)
        for m in (minutes, minutes - 5, minutes - 10):
            ctx.log("ERROR", svc.log_file, f"bind 0.0.0.0:{p['value']}: Address already in use (held by {occ.name})", m)
            ctx.log("ERROR", svc.log_file, f"service {name} exited code=1", m)
    else:
        # 值被改成不合法：服务进程与端口都在，/health 返回 500。未留变更记录，所以不写 config set 日志。
        minutes = 45
        ctx.put(f"http_status@{name}", 500, minutes)
        ctx.put(f"response_ms@{name}", 8, minutes)
        ctx.drop_health_ok_logs(name, minutes)
        for m in range(minutes - 2, 0, -6):
            ctx.log("ERROR", svc.log_file, f"GET {svc.health_path} 500 8ms invalid {parts[-1]}={p['value']}", m)


def _expire_cert(ctx: _Ctx, p: dict, minutes: int = 20) -> None:
    st, name = ctx.state, p["service"]
    cert = st.certs.get(name)
    if cert is None:
        raise InjectorError(f"节点 {st.node_id} 没有服务 {name} 的证书")
    svc = ctx.service(name)
    days_left = int(p.get("days_left", -3))
    if days_left > 0:
        raise InjectorError("expire_cert 的 days_left 必须 ≤ 0")
    not_after = (ctx.now.date() + timedelta(days=days_left)).isoformat()
    cert.not_after = not_after
    # 基线里的「cert check ... valid」行与过期矛盾：改写成过期记录
    marker = f"cert check service={name}"
    old = next((r for r in st.logs if r.message.startswith(marker)), None)
    source = old.source if old else svc.log_file
    ctx.drop_logs(lambda r: r.message.startswith(marker))
    check = ctx.now.replace(hour=0, minute=5, second=0, microsecond=0)
    if check > ctx.now:
        check -= timedelta(days=1)
    st.add_log("WARN", source, f"{marker} days_left={days_left} status=expired", check)
    for m in range(minutes, 0, -3):
        ctx.log("ERROR", svc.log_file, f"TLS handshake failed: certificate has expired subject={cert.subject} not_after={not_after}", m)


def _change_owner(ctx: _Ctx, p: dict) -> None:
    st, minutes = ctx.state, 90
    if p["path"] != "logs/":
        raise InjectorError(f"change_owner 目前只支持日志目录 logs/，收到 {p['path']!r}")
    if not st.log_files:
        raise InjectorError(f"节点 {st.node_id} 没有日志文件")
    st.set_config("fs.logs.owner", p["owner"])
    run_as = {s.name: s.run_as for s in st.services.values()}
    for lf in st.log_files.values():
        lf.last_rotate_result = "permission denied"
        lf.last_rotate_at = iso(ctx.ago(30))
        _grow_log(ctx, lf.path, 5, minutes)
        ctx.log("ERROR", lf.path, f"log rotate failed file={lf.path} error=permission denied", 30)
        ctx.log("ERROR", lf.path, f"log rotate failed file={lf.path} error=permission denied", 2)
        who = run_as.get(lf.owner, "unknown")
        ctx.log("ERROR", lf.path, f"open {lf.path}: permission denied (dir owner={p['owner']} run_as={who})", 28)


def _inject_smart_error(ctx: _Ctx, p: dict) -> None:
    st = ctx.state
    if p.get("attribute", "Reallocated_Sector_Ct") != "Reallocated_Sector_Ct":
        raise InjectorError("当前只支持 Reallocated_Sector_Ct")
    vol = st.volumes.get(p["volume"])
    if vol is None:
        raise InjectorError(f"节点 {st.node_id} 没有卷 {p['volume']}")
    raw = int(p["raw_value"])
    vol.smart = VolumeSmart(status="FAILING", reallocated_sector_ct=raw)
    source = next((s.log_file for s in st.services.values() if s.log_file), "")
    for m, frac in ((90, 0.3), (50, 0.55), (20, 0.8), (3, 1.0)):
        v = max(1, int(raw * frac))
        ctx.log("WARN", source, f"smartd: device /dev/{vol.name} Reallocated_Sector_Ct raw={v}", m)
    ctx.log("ERROR", source, f"smartd: device /dev/{vol.name} SMART self-assessment FAILING media errors detected", 3)
    ctx.log("ERROR", source, f"I/O error dev {vol.name} sector 884213 medium error", 2)


def _stop_remote_dependency(ctx: _Ctx, p: dict) -> None:
    st, name = ctx.state, p["name"]
    dep = st.dependencies.get(name)
    if dep is None:
        raise InjectorError(f"节点 {st.node_id} 没有外部依赖 {name}")
    if dep.port != p["port"]:
        raise InjectorError(f"依赖 {name} 的端口是 {dep.port}，场景写的是 {p['port']}")
    dep.reachable = False
    source = next((s.log_file for s in st.services.values() if s.kind == "job" and s.log_file), "")
    target = f"{name}:{dep.port}"
    for bk in st.backups.values():
        if bk.target != target:
            continue
        job = st.jobs.get(bk.name)
        if job is None:
            raise InjectorError(f"备份 {bk.name} 没有对应的计划任务")
        last_run = parse_iso(job.last_run)
        bk.last_result = "failed"
        bk.last_run_at = iso(last_run)
        bk.last_success_at = iso(last_run - timedelta(days=2))
        cut = iso(last_run - timedelta(minutes=1))
        ctx.drop_logs(lambda r, j=bk.name: r.message.startswith(f"backup finished job={j}") and r.ts >= cut)
        for back in (timedelta(0), timedelta(days=1)):
            st.add_log("ERROR", source, f"backup failed job={bk.name} error=connection timeout target={target}", last_run - back)
    for m in (28, 18, 8):
        ctx.log("WARN", source, f"dependency check {target} unreachable (connect timeout 3s)", m)


def _corrupt_file(ctx: _Ctx, p: dict) -> None:
    st, name = ctx.state, p["file"]
    f = st.files.get(name)
    if f is None:
        raise InjectorError(f"节点 {st.node_id} 没有关键文件 {name}")
    f.checksum_ok = False
    owner = next((k.split(".")[1] for k, v in st.config.items() if isinstance(v, str) and v.endswith(name) and k.startswith("service.")), None)
    svc = st.services.get(owner or "") or next(s for s in st.services.values() if s.log_file)
    ctx.log("ERROR", svc.log_file, f"index checksum mismatch file={name} corrupted_bytes={int(p['bytes'])}", 25)
    ctx.log("ERROR", svc.log_file, "metadata read failed for 7 artifacts", 12)
    ctx.log("ERROR", svc.log_file, f"index checksum mismatch file={name} corrupted_bytes={int(p['bytes'])}", 3)


_MULTI = {"expire_cert": _expire_cert, "block_worker_pool": _block_worker_pool}


def _multi_inject(ctx: _Ctx, p: dict) -> None:
    for fault in p["faults"]:
        fn = _MULTI.get(fault)
        if fn is None:
            raise InjectorError(f"multi_inject 不支持子故障 {fault!r}，可用：{', '.join(_MULTI)}")
        fn(ctx, {"service": p["service"]})


ACTIONS: dict[str, Callable[[_Ctx, dict], None]] = {
    "fill_disk_by_log": _fill_disk_by_log,
    "kill_process": _kill_process,
    "leak_memory": _leak_memory,
    "block_worker_pool": _block_worker_pool,
    "drift_config": _drift_config,
    "expire_cert": _expire_cert,
    "change_owner": _change_owner,
    "inject_smart_error": _inject_smart_error,
    "stop_remote_dependency": _stop_remote_dependency,
    "corrupt_file": _corrupt_file,
    "multi_inject": _multi_inject,
}


# ---------- 对外接口 ----------


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    title: str
    fault_type: str
    target_node: str
    action: str
    params: dict
    auto_fixable: bool


@dataclass
class InjectionResult:
    scenario: Scenario
    injected_at: str
    report: HealthReport
    others: dict[str, HealthReport] = field(default_factory=dict)

    @property
    def lit(self) -> list[Reason]:
        return list(self.report.reasons)

    def mismatches(self) -> list[str]:
        """与 EXPECTED 对照，返回不一致项（空列表 = 一致）。同时要求其余节点仍然健康。"""
        exp, problems = EXPECTED[self.scenario.scenario_id], []
        got = {r.code for r in self.report.blocking()}
        if self.report.status != exp.status:
            problems.append(f"结论 {self.report.status}，预期 {exp.status}")
        if got != exp.rules:
            problems.append(f"点亮规则 {sorted(got)}，预期 {sorted(exp.rules)}")
        for node, rep in self.others.items():
            if not rep.healthy:
                problems.append(f"其余节点 {node} 不健康：{rep.status}")
        return problems


class Injector:
    def __init__(self, store: NodeStore, scenario_dir: Path, record_path: Path) -> None:
        self.store = store
        self.scenario_dir = Path(scenario_dir)
        self.record_path = Path(record_path)

    @classmethod
    def from_settings(cls, settings: Settings) -> Injector:
        return cls(NodeStore.from_settings(settings), settings.scenario_dir, settings.data_dir / "injections" / "active.json")

    # ----- 场景 -----

    def scenarios(self) -> dict[str, Scenario]:
        out: dict[str, Scenario] = {}
        for path in sorted(self.scenario_dir.glob("S*.json")):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                inj = d["injection"]
                sc = Scenario(d["scenario_id"], d["title"], d["fault_type"], d["target_node"], inj["action"],
                              inj.get("params", {}), bool(d["auto_fixable"]))
            except (KeyError, ValueError) as exc:
                raise InjectorError(f"场景文件 {path.name} 不合法：{type(exc).__name__} {exc}") from exc
            if sc.action not in ACTIONS:
                raise InjectorError(f"场景 {sc.scenario_id} 的注入动作 {sc.action!r} 注入器未实现")
            out[sc.scenario_id] = sc
        if not out:
            raise InjectorError(f"{self.scenario_dir} 下没有场景文件")
        return out

    def scenario(self, scenario_id: str) -> Scenario:
        found = self.scenarios()
        if scenario_id not in found:
            raise InjectorError(f"未知场景 {scenario_id!r}，可用：{', '.join(found)}")
        return found[scenario_id]

    # ----- 演示变体（演示脚本专用配置 content/demo/demo-script.json，不改场景定义与标准答案） -----

    def demo_script(self) -> dict:
        path = self.scenario_dir.parent / "demo" / "demo-script.json"
        if not path.exists():
            return {"acts": [], "variants": {}}
        return json.loads(path.read_text(encoding="utf-8"))

    def variant(self, name: str, scenario_id: str) -> dict:
        variants = self.demo_script().get("variants", {})
        v = variants.get(name)
        if v is None:
            raise InjectorError(f"未知演示变体 {name!r}，可用：{', '.join(variants) or '（无）'}")
        if v.get("scenario") != scenario_id:
            raise InjectorError(f"演示变体 {name} 只用于场景 {v.get('scenario')}，不能配 {scenario_id}")
        return v

    # ----- 注入记录 -----

    def active(self) -> dict[str, dict]:
        if not self.record_path.exists():
            return {}
        data = json.loads(self.record_path.read_text(encoding="utf-8"))
        return data.get("active", {})

    def _write_active(self, active: dict[str, dict]) -> None:
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.record_path.with_name(f"{self.record_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"version": RECORD_VERSION, "active": active}, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, self.record_path)

    # ----- 动作 -----

    def probe_all(self) -> dict[str, HealthReport]:
        now = self.store.clock()
        return {n: evaluate(self.store.load(n), now) for n in self.store.node_ids}

    def inject(self, scenario_id: str, variant: str | None = None) -> InjectionResult:
        sc = self.scenario(scenario_id)
        extra = self.variant(variant, scenario_id) if variant else None
        if sc.target_node not in self.store.node_ids:
            raise UnknownNodeError(sc.target_node, self.store.node_ids)
        active = self.active()
        if scenario_id in active:
            raise AlreadyInjected(f"场景 {scenario_id} 已注入（{active[scenario_id]['injected_at']}），先复位再注入")
        busy = next((k for k, v in active.items() if v["node_id"] == sc.target_node), None)
        if busy:
            raise AlreadyInjected(f"节点 {sc.target_node} 已带场景 {busy} 的故障，先复位再注入 {scenario_id}")
        self.store.ensure_initialized()

        def change(state: NodeState, now: datetime) -> str:
            ACTIONS[sc.action](_Ctx(state, now), sc.params)
            for key, value in (extra or {}).get("set_config", {}).items():  # 演示变体：额外的隐性改动（不写日志，靠验收发现）
                if state.resolve_config_key(key) is None:
                    raise InjectorError(f"演示变体 {variant} 的配置项 {key} 在节点 {state.node_id} 上不存在")
                state.set_config(key, value)
            return iso(now)

        injected_at = self.store.update(sc.target_node, change)
        active[scenario_id] = {
            "scenario_id": scenario_id, "node_id": sc.target_node, "fault_type": sc.fault_type,
            "injected_at": injected_at, "action": sc.action, "params": sc.params,
        }
        if variant:
            active[scenario_id]["variant"] = variant
            active[scenario_id]["variant_params"] = extra
        self._write_active(active)
        reports = self.probe_all()
        report = reports.pop(sc.target_node)
        faulty = {v["node_id"] for v in active.values()}  # 另有未复位故障的节点不计入「其余节点应健康」
        return InjectionResult(sc, injected_at, report, {n: r for n, r in reports.items() if n not in faulty})

    def reset(self) -> dict[str, HealthReport]:
        """4 台节点全部重置为全新健康基线，清掉注入记录，返回复位后的探针结论。"""
        self.store.reset()
        self._write_active({})
        return self.probe_all()


__all__ = [
    "ACTIONS", "EXPECTED", "AlreadyInjected", "Expectation", "InjectionResult", "Injector", "InjectorError",
    "NodeStateError", "Scenario",
]
