"""nodectl：模拟节点的命令行（三期）。执行安全层只经它作用到节点；SOP「处置命令」与「回滚方法」里的命令就是它的语法。

    nodectl --node <节点> <对象> <动作> [参数...]

只认下表里的命令，别的一律退出码 127（不是 nodectl 命令）；参数不全、对象不存在退出码 2；前提不满足（端口被占、
目录权限不对、证书库没有可用证书等）退出码 1，且不改动节点。每条改动命令都写一行节点日志（来源 logs/nodectl.log），
诊断与验收能看到「谁在什么时候改了什么」。

| 命令 | 作用 | 回滚命令（SOP 回滚方法） |
|---|---|---|
| config set <键> <值> | 改配置项（只改配置文件，服务重启后才生效的项按原语义） | config set <键> <原值> |
| config get <键> / config snapshot --keys a,b | 只读 | — |
| log rotate [run] --file F [--compress] | 轮转日志：归档、释放空间、轮转结果记 ok；目录属主与写入进程的运行账号不符时 permission denied | log unrotate --file F |
| log unrotate --file F | 把最近一次归档还原（体积、卷使用率、轮转结果与健康检查状态一并还原） | — |
| service start / stop / restart / reload --name S [--mode graceful] | 启停服务；启动时按配置端口绑定，端口被占则失败退出 | stop / start / restart / reload |
| service pool-reset --name S [--timeout 30s] | 丢弃阻塞线程、重建线程池 | service pool-size --name S --size N |
| service pool-size --name S --size N | 改线程池大小（配置与运行时） | 同命令写原值 |
| service set-mem-limit --name S --limit 2048M\\|unset | 设或取消内存上限；设限时超限 worker 被守护进程回收 | 同命令写原值 |
| cert install --service S --from-store <id>\\|best-valid [--min-days N] | 从证书库安装替换证书，旧证书留作节点本地快照 SNAP_CERT | cert install --service S --from-snapshot SNAP_CERT |
| fs chown --path logs/ --owner U [--group G] / fs chmod --path logs/ --mode M | 改日志目录属主 / 权限 | 同命令写原值 |
| service status / cert show / net listeners / probe http / metrics query | 只读 | — |

节点本地的工作区（日志归档、证书快照）存在配置里的 `nodectl.` 前缀下，等价于节点上的归档文件；
`net.listeners.<端口>` 是未登记进程占用端口的登记（故障注入器的演示干扰写入）。

不连接任何真实服务器；数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from opsagent.nodes.model import LastExit, NodeState, iso
from opsagent.nodes.series import value_at
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError

LOG_SOURCE = "logs/nodectl.log"
_MB = 1024 * 1024
_GB = 1024 * _MB
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_UNKNOWN = 0, 1, 2, 127


@dataclass
class Result:
    exit_code: int
    stdout: str
    stderr: str = ""


class _Fail(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(message: str, code: int = EXIT_FAIL) -> None:
    raise _Fail(code, message)


def parse_value(text: str) -> Any:
    """命令行里的配置值：true/false → 布尔，整数 → int，其余原样字符串（2048M、unset、info 等）。"""
    low = text.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    if text.isdigit() and len(text) > 1 and text.startswith("0"):
        return text  # 0750 这类带前导零的值是字符串（权限模式等），不转成整数
    try:
        return int(text)
    except ValueError:
        return text


def render_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    return str(v)


# ---------- 命令解析 ----------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # 不要 argparse 自己 exit
        raise _Fail(EXIT_USAGE, f"参数错误：{message}")


def _parser() -> _Parser:
    p = _Parser(prog="nodectl", add_help=False)
    p.add_argument("--node", required=True)
    p.add_argument("obj")
    p.add_argument("action")
    p.add_argument("rest", nargs="*")
    p.add_argument("--file")
    p.add_argument("--compress", action="store_true")
    p.add_argument("--name")
    p.add_argument("--mode")
    p.add_argument("--timeout")
    p.add_argument("--size", type=int)
    p.add_argument("--limit")
    p.add_argument("--service")
    p.add_argument("--from-store", dest="from_store")
    p.add_argument("--from-snapshot", dest="from_snapshot")
    p.add_argument("--min-days", dest="min_days", type=int, default=90)
    p.add_argument("--path")
    p.add_argument("--owner")
    p.add_argument("--group")
    p.add_argument("--keys")
    p.add_argument("--port", type=int)
    p.add_argument("--window")
    p.add_argument("--meta")
    return p


READ_ONLY = {("config", "get"), ("config", "snapshot"), ("service", "status"), ("cert", "show"), ("net", "listeners"),
             ("probe", "http"), ("probe", "cert_valid"), ("metrics", "query"), ("log", "status"), ("fs", "snapshot"),
             ("cert", "snapshot")}
MUTATING = {("config", "set"), ("log", "rotate"), ("log", "unrotate"), ("service", "start"), ("service", "stop"),
            ("service", "restart"), ("service", "reload"), ("service", "pool-reset"), ("service", "pool-size"),
            ("service", "set-mem-limit"), ("cert", "install"), ("fs", "chown"), ("fs", "chmod")}


@dataclass(frozen=True)
class Parsed:
    node_id: str
    obj: str
    action: str
    args: argparse.Namespace

    @property
    def mutating(self) -> bool:
        return (self.obj, self.action) in MUTATING


def parse(command: str) -> Parsed:
    """把命令文本解析成 Parsed；不是 nodectl 命令抛 _Fail(127)，参数不合抛 _Fail(2)。"""
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        raise _Fail(EXIT_USAGE, f"命令无法解析：{exc}") from None
    if not argv or argv[0] != "nodectl":
        raise _Fail(EXIT_UNKNOWN, f"不是 nodectl 命令：{argv[0] if argv else '(空)'}")
    ns = _parser().parse_args(argv[1:])
    key = (ns.obj, ns.action)
    if key not in READ_ONLY and key not in MUTATING:
        raise _Fail(EXIT_UNKNOWN, f"nodectl 不支持的命令：{ns.obj} {ns.action}")
    return Parsed(ns.node, ns.obj, ns.action, ns)


# ---------- 执行 ----------


class NodeCtl:
    """在一台节点上执行 nodectl 命令。只经 NodeStore.update（加锁、原子写）改状态。"""

    def __init__(self, store: NodeStore) -> None:
        self.store = store

    def run(self, command: str) -> Result:
        try:
            p = parse(command)
            if p.node_id not in self.store.node_ids:
                raise _Fail(EXIT_USAGE, str(UnknownNodeError(p.node_id, self.store.node_ids)))
            handler = _HANDLERS[(p.obj, p.action)]
            if not p.mutating:
                state = self.store.load(p.node_id)
                return Result(EXIT_OK, handler(state, self.store.clock(), p.args))

            def change(state: NodeState, now: datetime) -> str:
                out = handler(state, now, p.args)
                state.add_log("INFO", LOG_SOURCE, f"nodectl {p.obj} {p.action}: {out.splitlines()[0] if out else 'ok'}", now)
                return out

            # 失败的命令不落盘：先在副本上试执行，成功才经 update 写回（update 内再执行一遍，基于加锁后读到的最新状态）
            trial = self.store.load(p.node_id)
            handler(trial, self.store.clock(), p.args)
            return Result(EXIT_OK, self.store.update(p.node_id, change))
        except _Fail as exc:
            if exc.code == EXIT_FAIL and exc.message.startswith("启动失败"):
                # 服务重启时绑定失败：停服务这半步已经发生，按真实语义落盘（服务退出），再报失败
                msg = exc.message
                try:
                    self.store.update(p.node_id, lambda s, t: _apply_failed_start(s, t, p.args, msg))
                except Exception:  # noqa: BLE001
                    pass
            return Result(exc.code, "", exc.message)
        except (NodeStateError, UnknownNodeError) as exc:
            return Result(EXIT_FAIL, "", f"节点状态读取失败：{exc}")


# ----- 小工具 -----


def _svc(state: NodeState, name: str | None):
    if not name:
        _fail("缺少 --name / --service", EXIT_USAGE)
    svc = state.services.get(name)
    if svc is None:
        _fail(f"节点 {state.node_id} 没有服务 {name}，可用：{', '.join(state.services)}", EXIT_USAGE)
    return svc


def _ws_get(state: NodeState, key: str) -> Any:
    return state.config.get(f"nodectl.{key}")


def _ws_set(state: NodeState, key: str, value: Any) -> None:
    if value is None:
        state.config.pop(f"nodectl.{key}", None)
    else:
        state.config[f"nodectl.{key}"] = value


def _baseline_value(state: NodeState, key: str, now: datetime, minutes: int = 180) -> float | None:
    events = state.metrics.get(key)
    if not events:
        return None
    return value_at(events, iso(now - timedelta(minutes=minutes)))


def _logs_volume(state: NodeState) -> str:
    return "data" if "data" in state.volumes else next(iter(state.volumes))


def dir_writable_by(state: NodeState, service_name: str) -> bool:
    """日志目录对某服务可写：目录属主等于该服务的运行账号（模拟 0750 权限下只有属主可写）。"""
    svc = state.services.get(service_name)
    owner = state.config.get("fs.logs.owner")
    return bool(svc) and owner == svc.run_as


def port_holder(state: NodeState, port: int, exclude: str | None = None) -> str | None:
    """端口当前由谁占用：运行中的登记服务，或 net.listeners.<端口> 登记的未登记进程。"""
    for s in state.services.values():
        if s.name != exclude and s.state == "running" and s.port == port:
            return s.name
    holder = state.config.get(f"net.listeners.{port}")
    return str(holder) if holder else None


# ----- config -----


def _config_set(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    if len(a.rest) != 2:
        _fail("用法：config set <键> <值>", EXIT_USAGE)
    key, raw = a.rest
    if key.startswith("nodectl."):
        _fail("nodectl. 前缀是节点工作区，不能直接改", EXIT_USAGE)
    resolved = state.resolve_config_key(key)
    if resolved is None:
        _fail(f"节点 {state.node_id} 没有配置项 {key}", EXIT_USAGE)
    old = state.config[resolved]
    new = parse_value(raw)
    state.set_config(resolved, new)
    state.add_log("INFO", "logs/app.log", f"config set {resolved}={render_value(new)} (was {render_value(old)}) by nodectl", now)
    return f"{resolved} = {render_value(new)}（原值 {render_value(old)}）"


def _config_get(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    if len(a.rest) != 1:
        _fail("用法：config get <键>", EXIT_USAGE)
    resolved = state.resolve_config_key(a.rest[0])
    return f"{resolved or a.rest[0]} = {render_value(state.config.get(resolved)) if resolved else '（不存在）'}"


def _config_snapshot(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    keys = [k.strip() for k in (a.keys or "").split(",") if k.strip()]
    if not keys:
        _fail("用法：config snapshot --keys a,b", EXIT_USAGE)
    vals = {k: state.config.get(state.resolve_config_key(k) or k) for k in keys}
    return json.dumps(vals, ensure_ascii=False)


# ----- log -----


def _log_rotate(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    if a.rest not in ([], ["run"]):
        _fail("用法：log rotate [run] --file <文件> [--compress]", EXIT_USAGE)
    f = a.file
    lf = state.log_files.get(f or "")
    if lf is None:
        _fail(f"节点 {state.node_id} 没有日志文件 {f}，可用：{', '.join(state.log_files)}", EXIT_USAGE)
    if not dir_writable_by(state, lf.owner):
        lf.last_rotate_result = "permission denied"
        lf.last_rotate_at = iso(now)
        _fail(f"log rotate failed file={f} error=permission denied（目录属主 {state.config.get('fs.logs.owner')}）")
    vol_name = _logs_volume(state)
    vol = state.volumes[vol_name]
    bytes_key = f"log_bytes@{f}"
    before = state.current(bytes_key) or 0.0
    keep = float(min(before, 1 * _MB))
    freed = before - keep
    pct_before = vol.used_pct
    pct_after = round(max(0.0, pct_before - freed / (vol.total_gb * _GB) * 100), 1)
    restored_health: dict[str, list[float]] = {}
    archive = {"at": iso(now), "file": f, "bytes": before, "volume": vol_name, "pct_before": pct_before,
               "prev_result": lf.last_rotate_result, "prev_rotate_at": lf.last_rotate_at, "health": restored_health,
               "name": f"{f}.1.gz" if a.compress else f"{f}.1"}
    state.set_metric(bytes_key, keep, now)
    state.set_metric(f"disk_used_pct@{vol_name}", pct_after, now)
    lf.last_rotate_result = "ok"
    lf.last_rotate_at = iso(now)
    # 磁盘写满导致的健康检查 500：空间释放到告警线以下后恢复（只恢复近 1 小时报过 No space left on device 的服务）
    if pct_after < 90:
        cut = iso(now - timedelta(minutes=60))
        for svc in state.services.values():
            if not (svc.health_path and svc.state == "running" and state.current(f"http_status@{svc.name}") == 500):
                continue
            if any(r.ts >= cut and r.source == svc.log_file and "No space left on device" in r.message for r in state.logs):
                restored_health[svc.name] = [500.0, float(state.current(f"response_ms@{svc.name}") or 0)]
                state.set_metric(f"http_status@{svc.name}", 200, now)
                state.set_metric(f"response_ms@{svc.name}", svc.normal_response_ms, now)
                state.add_log("INFO", svc.log_file, f"GET {svc.health_path} 200 {svc.normal_response_ms}ms", now)
    _ws_set(state, f"archive.{f}", archive)
    state.add_log("INFO", f, f"log rotated file={f} archive={archive['name']} freed={freed / _MB:.0f}MB", now)
    return (f"{f} 已归档为 {archive['name']}，释放 {freed / _GB:.1f} GB；卷 {vol_name} 使用率 {pct_before:g}% → {pct_after:g}%；"
            f"轮转结果 ok" + (f"；健康检查恢复 200：{', '.join(restored_health)}" if restored_health else ""))


def _log_unrotate(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    f = a.file
    lf = state.log_files.get(f or "")
    if lf is None:
        _fail(f"节点 {state.node_id} 没有日志文件 {f}", EXIT_USAGE)
    archive = _ws_get(state, f"archive.{f}")
    if not archive:
        _fail(f"{f} 没有可还原的归档")
    state.set_metric(f"log_bytes@{f}", float(archive["bytes"]), now)
    state.set_metric(f"disk_used_pct@{archive['volume']}", float(archive["pct_before"]), now)
    lf.last_rotate_result = archive["prev_result"]
    lf.last_rotate_at = archive["prev_rotate_at"]
    for name, (code, ms) in archive.get("health", {}).items():
        state.set_metric(f"http_status@{name}", code, now)
        state.set_metric(f"response_ms@{name}", ms, now)
    _ws_set(state, f"archive.{f}", None)
    return (f"{archive['name']} 已还原为 {f}；卷 {archive['volume']} 使用率回到 {archive['pct_before']:g}%；"
            f"轮转结果回到 {archive['prev_result']}")


def _log_status(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    lf = state.log_files.get(a.file or "")
    if lf is None:
        _fail(f"没有日志文件 {a.file}", EXIT_USAGE)
    return f"{lf.path} last_result={lf.last_rotate_result} last_rotate_at={lf.last_rotate_at}"


# ----- service -----


class _StartFailed(_Fail):
    pass


def _start(state: NodeState, now: datetime, name: str) -> str:
    svc = state.services[name]
    port = state.config.get(f"service.{name}.port", svc.port)
    if isinstance(port, int):
        holder = port_holder(state, port, exclude=name)
        if holder:
            raise _StartFailed(EXIT_FAIL, f"启动失败：bind 0.0.0.0:{port}: Address already in use (held by {holder})")
        svc.port = port
    state.set_service_state(name, "running", now)
    if svc.log_file:
        state.add_log("INFO", svc.log_file, f"service started name={name}" + (f" port={svc.port}" if svc.port else ""), now)
    bad_tls = _tls_problem(state, name)
    if bad_tls and svc.health_path:
        # 进程起来了，但配置里的证书文件不存在：TLS 加载失败，健康检查 500（启动命令本身成功，问题要靠验收发现）
        state.set_metric(f"http_status@{name}", 500, now)
        state.set_metric(f"response_ms@{name}", 9, now)
        state.add_log("ERROR", svc.log_file or LOG_SOURCE, f"TLS init failed: {bad_tls}", now)
        state.add_log("ERROR", svc.log_file or LOG_SOURCE, f"GET {svc.health_path} 500 9ms tls not ready", now)
    return f"{name} running" + (f"，监听 {svc.port}" if svc.port else "")


def _tls_problem(state: NodeState, name: str) -> str | None:
    """服务配置的证书文件与节点上实际的证书文件不一致（文件不存在）时返回原因。"""
    svc = state.services[name]
    cert = state.certs.get(name)
    configured = state.config.get(f"service.{name}.tls.cert")
    if not svc.tls or cert is None or configured in (None, cert.path):
        return None
    return f"open {configured}: no such file or directory (cert in place: {cert.path})"


def _stop(state: NodeState, now: datetime, name: str, mode: str | None) -> str:
    svc = state.services[name]
    if svc.state != "running":
        return f"{name} 已是 {svc.state}"
    state.set_service_state(name, "exited", now, last_exit=LastExit(at=iso(now), code=0))
    if svc.log_file:
        state.add_log("INFO", svc.log_file, f"service stopped name={name} mode={mode or 'graceful'} by nodectl", now)
    return f"{name} 已停止（{mode or 'graceful'}）"


def _apply_failed_start(state: NodeState, now: datetime, a: argparse.Namespace, message: str) -> None:
    name = a.name
    if name not in state.services:
        return
    svc = state.services[name]
    if svc.state == "running":
        state.set_service_state(name, "exited", now, last_exit=LastExit(at=iso(now), code=1))
    if svc.log_file:
        state.add_log("ERROR", svc.log_file, message.replace("启动失败：", ""), now)
        state.add_log("ERROR", svc.log_file, f"service {name} exited code=1", now)


def _service_start(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    if svc.state == "running":
        return f"{svc.name} 已在运行"
    return _start(state, now, svc.name)


def _service_stop(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    return _stop(state, now, svc.name, a.mode)


def _service_restart(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    first = _stop(state, now, svc.name, a.mode)
    return first + "；" + _start(state, now, svc.name)


def _service_reload(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    if svc.state != "running":
        _fail(f"{svc.name} 未运行（{svc.state}），不能 reload")
    cert = state.certs.get(svc.name)
    if svc.log_file:
        state.add_log("INFO", svc.log_file, f"service reloaded name={svc.name}" + (f" cert not_after={cert.not_after}" if cert else ""), now)
    return f"{svc.name} 已重载" + (f"，证书 not_after={cert.not_after}" if cert else "")


def _service_status(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    return json.dumps({"name": svc.name, "state": svc.state, "port": svc.port, "pid": svc.pid,
                       "last_exit": svc.last_exit.model_dump() if svc.last_exit else None}, ensure_ascii=False)


def _pool_reset(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    if svc.state != "running" or not svc.pool_size:
        _fail(f"{svc.name} 未运行或没有线程池")
    busy_before = state.current(f"worker_busy@{svc.name}") or 0
    state.set_metric(f"worker_busy@{svc.name}", 0, now)
    if svc.health_path:
        state.set_metric(f"http_status@{svc.name}", 200, now)
        state.set_metric(f"response_ms@{svc.name}", svc.normal_response_ms, now)
    base_cpu = _baseline_value(state, f"cpu_pct@{svc.name}", now)
    if base_cpu is not None:
        state.set_metric(f"cpu_pct@{svc.name}", base_cpu, now)
    if svc.log_file:
        state.add_log("INFO", svc.log_file, f"worker pool reset name={svc.name} dropped={int(busy_before)} size={svc.pool_size}", now)
        if svc.health_path:
            state.add_log("INFO", svc.log_file, f"GET {svc.health_path} 200 {svc.normal_response_ms}ms", now)
    return f"{svc.name} 线程池已重建：丢弃阻塞线程 {int(busy_before)} 个，worker_busy 0 / pool.size {svc.pool_size}"


def _pool_size(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    if not a.size or a.size < 1:
        _fail("用法：service pool-size --name S --size N（N ≥ 1）", EXIT_USAGE)
    key = f"service.{svc.name}.pool.size"
    old = state.config.get(key, svc.pool_size)
    state.set_config(key, a.size)
    svc.pool_size = a.size
    return f"{key} = {a.size}（原值 {old}）"


def _parse_limit(text: str | None) -> int | None:
    if text is None:
        _fail("缺少 --limit", EXIT_USAGE)
    low = text.lower()
    if low == "unset":
        return None
    digits = low[:-1] if low.endswith("m") else low
    if not digits.isdigit() or int(digits) <= 0:
        _fail(f"--limit 只能是 <MB>M 或 unset，收到 {text}", EXIT_USAGE)
    return int(digits)


def _set_mem_limit(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.name)
    limit = _parse_limit(a.limit)
    key = f"service.{svc.name}.mem_limit_mb"
    old = state.config.get(key)
    rss_key = f"mem_rss_mb@{svc.name}"
    rss = state.current(rss_key)
    note = ""
    if limit is None:
        state.set_config(key, "unset")
        svc.mem_limit_mb = None
        saved = _ws_get(state, f"memlimit.{svc.name}")
        if saved:  # 取消限额：被回收前的占用随之回来（泄漏还在）
            state.set_metric(rss_key, saved["rss"], now)
            state.set_metric("mem_used_pct", saved["mem_used_pct"], now)
            _ws_set(state, f"memlimit.{svc.name}", None)
            note = f"；mem_rss_mb 回到 {saved['rss']:g}"
    else:
        state.set_config(key, f"{limit}M")
        svc.mem_limit_mb = limit
        if rss is not None and rss > limit:
            base_rss = _baseline_value(state, rss_key, now) or limit * 0.5
            base_mem = _baseline_value(state, "mem_used_pct", now)
            _ws_set(state, f"memlimit.{svc.name}", {"rss": rss, "mem_used_pct": state.current("mem_used_pct")})
            new_rss = float(min(base_rss, limit * 0.8))
            state.set_metric(rss_key, new_rss, now)
            if base_mem is not None:
                state.set_metric("mem_used_pct", base_mem, now)
            if svc.log_file:
                state.add_log("WARN", svc.log_file, f"memory limit {limit}MB exceeded rss={int(rss)}MB, worker recycled by supervisor", now)
            note = f"；超限 worker 已被回收，mem_rss_mb {rss:g} → {new_rss:g}"
    return f"{key} = {render_value(state.config[key])}（原值 {render_value(old)}）{note}"


# ----- cert -----


def _cert_install(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    name = a.service
    _svc(state, name)
    cert = state.certs.get(name)
    if cert is None:
        _fail(f"服务 {name} 没有证书", EXIT_USAGE)
    path_key = f"service.{name}.tls.cert"
    if a.from_snapshot:
        snap = _ws_get(state, f"cert_snapshot.{name}")
        if a.from_snapshot != "SNAP_CERT" or not snap:
            _fail(f"没有证书快照 {a.from_snapshot}")
        cert.subject, cert.not_after, cert.path = snap["subject"], snap["not_after"], snap["path"]
        if path_key in state.config:
            state.set_config(path_key, snap["path"])
        return f"{name} 证书已从快照 SNAP_CERT 装回：not_after={cert.not_after} path={cert.path}"
    if not a.from_store:
        _fail("用法：cert install --service S --from-store <store_id>|best-valid，或 --from-snapshot SNAP_CERT", EXIT_USAGE)
    today = now.date()
    candidates = [e for e in state.cert_store if e.subject == cert.subject and e.status == "valid"
                  and (date.fromisoformat(e.not_after) - today).days >= a.min_days]
    if a.from_store != "best-valid":
        candidates = [e for e in candidates if e.store_id == a.from_store]
    if not candidates:
        _fail(f"证书库没有 subject={cert.subject}、status=valid 且剩余不少于 {a.min_days} 天的替换证书（SOP-11 排查步骤 3、4 不成立）")
    best = max(candidates, key=lambda e: e.not_after)
    _ws_set(state, f"cert_snapshot.{name}", {"subject": cert.subject, "not_after": cert.not_after, "path": cert.path})
    new_path = f"conf/tls/{name}-{best.store_id}.pem"
    cert.not_after, cert.path = best.not_after, new_path
    if path_key in state.config:
        state.set_config(path_key, new_path)
    state.add_log("INFO", LOG_SOURCE, f"cert verify store_id={best.store_id} subject={best.subject} ok", now)
    return f"{name} 已安装证书库 {best.store_id}：not_after={best.not_after}（剩 {(date.fromisoformat(best.not_after) - today).days} 天）；旧证书留作 SNAP_CERT"


def _cert_show(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    cert = state.certs.get(a.service or "")
    if cert is None:
        _fail(f"没有服务 {a.service} 的证书", EXIT_USAGE)
    return json.dumps({"service": cert.name, "subject": cert.subject, "not_after": cert.not_after, "path": cert.path,
                       "days_left": state.cert_days_left(cert.name, now)}, ensure_ascii=False)


# ----- fs -----


def _check_logs_path(a: argparse.Namespace, state: NodeState) -> None:
    logdir = state.config.get("log.dir", "logs/")
    if a.path != logdir:
        _fail(f"fs 命令只允许作用于日志目录 {logdir}，收到 {a.path!r}", EXIT_USAGE)


def _fs_chown(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    _check_logs_path(a, state)
    if not a.owner:
        _fail("缺少 --owner", EXIT_USAGE)
    old = (state.config.get("fs.logs.owner"), state.config.get("fs.logs.group"))
    state.set_config("fs.logs.owner", a.owner)
    if a.group:
        state.set_config("fs.logs.group", a.group)
    return f"{a.path} 属主 {old[0]}:{old[1]} → {a.owner}:{a.group or old[1]}（不递归）"


def _fs_chmod(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    _check_logs_path(a, state)
    if not a.mode or not a.mode.isdigit():
        _fail("缺少 --mode 或格式不对（如 0750）", EXIT_USAGE)
    old = state.config.get("fs.logs.mode")
    state.set_config("fs.logs.mode", a.mode)
    return f"{a.path} 权限 {old} → {a.mode}"


def _fs_snapshot(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    _check_logs_path(a, state)
    return json.dumps({k: state.config.get(f"fs.logs.{k}") for k in ("owner", "group", "mode")}, ensure_ascii=False)


# ----- 只读：网络、探针、指标 -----


def _net_listeners(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    rows = []
    for s in state.services.values():
        if s.state == "running" and s.port and (a.port is None or s.port == a.port):
            rows.append(f"{s.port} {s.name} pid={s.pid}")
    for k, v in state.config.items():
        if k.startswith("net.listeners.") and (a.port is None or k.endswith(f".{a.port}")):
            rows.append(f"{k.rsplit('.', 1)[1]} {v}")
    return "\n".join(rows) or "（无监听）"


def _probe_http(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    svc = _svc(state, a.service)
    code = state.current(f"http_status@{svc.name}") if svc.state == "running" else 0
    if code != 200:
        _fail(f"{svc.name} {a.path or svc.health_path} 返回 {int(code or 0)}")
    return f"{svc.name} {a.path or svc.health_path} 200"


def _probe_cert(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    left = state.cert_days_left(a.service, now) if a.service in state.certs else None
    if left is None or left < a.min_days:
        _fail(f"证书剩余 {left} 天，低于 {a.min_days}")
    return f"证书剩余 {left} 天"


def _metrics_query(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    if len(a.rest) != 1:
        _fail("用法：metrics query <指标> [--service S | --file F]", EXIT_USAGE)
    scope = a.service or a.file
    key = f"{a.rest[0]}@{scope}" if scope else a.rest[0]
    return f"{key} = {state.current(key)}"


def _cert_snapshot(state: NodeState, now: datetime, a: argparse.Namespace) -> str:
    return _cert_show(state, now, a)


_HANDLERS: dict[tuple[str, str], Callable[[NodeState, datetime, argparse.Namespace], str]] = {
    ("config", "set"): _config_set, ("config", "get"): _config_get, ("config", "snapshot"): _config_snapshot,
    ("log", "rotate"): _log_rotate, ("log", "unrotate"): _log_unrotate, ("log", "status"): _log_status,
    ("service", "start"): _service_start, ("service", "stop"): _service_stop, ("service", "restart"): _service_restart,
    ("service", "reload"): _service_reload, ("service", "status"): _service_status,
    ("service", "pool-reset"): _pool_reset, ("service", "pool-size"): _pool_size, ("service", "set-mem-limit"): _set_mem_limit,
    ("cert", "install"): _cert_install, ("cert", "show"): _cert_show, ("cert", "snapshot"): _cert_snapshot,
    ("fs", "chown"): _fs_chown, ("fs", "chmod"): _fs_chmod, ("fs", "snapshot"): _fs_snapshot,
    ("net", "listeners"): _net_listeners, ("probe", "http"): _probe_http, ("probe", "cert_valid"): _probe_cert,
    ("metrics", "query"): _metrics_query,
}


def main(argv: list[str] | None = None) -> int:
    """命令行入口：`python -m opsagent.nodes.nodectl --node hq-app-01 config get log.rotate.enabled`（SSH 端点也调这里）。"""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    from opsagent.config import load_settings  # noqa: PLC0415

    argv = sys.argv[1:] if argv is None else argv
    res = NodeCtl(NodeStore.from_settings(load_settings())).run(shlex.join(["nodectl", *argv]))
    if res.stdout:
        print(res.stdout)
    if res.stderr:
        print(res.stderr, file=sys.stderr)
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
