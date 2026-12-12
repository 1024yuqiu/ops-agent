"""模拟节点的状态模型。

一台节点 = 一个 NodeState，落盘为 var/nodes/<node_id>/state.json（见 store.py）。
状态里有：服务清单、卷与 SMART、证书、日志文件轮转状态、计划任务、备份任务、外部依赖、
关键文件校验、配置项、指标序列、日志行。全部是合成数据。

约定：
- 时间戳一律 UTC、毫秒精度、固定宽度（2026-12-15T08:30:00.000Z），字符串比较即时间先后。
- 指标按「变化事件」存：series[key] = [[ts, value], ...]，某一时刻的值 = 不晚于该时刻的最后一个事件。
  这样故障注入只需追加几个事件就能画出「写满的曲线」，查询时再按时间窗采样。
- 指标键：`指标名` 是节点级，`指标名@对象` 是分对象（服务名、卷名、日志文件路径）。
- 服务的 port / pool_size / mem_limit_mb 是「运行时实际值」，config 里同名配置项是「配置文件里写的值」。
  两者平时相等；配置被改错但服务还没重启时会不同，这是故障场景需要的。
- 读状态用 NodeStore.load；写状态只走本模块里的 set_* / add_log 方法（由 NodeStore.update 加锁调用），
  这些方法会把关联的指标事件一并写好，保证状态与指标不自相矛盾。
"""

from __future__ import annotations

import bisect
import zlib
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = 1
MAX_EVENTS_PER_SERIES = 500
MAX_LOG_LINES = 2000


# ---------- 时间 ----------


def iso(dt: datetime) -> str:
    """UTC、毫秒、固定宽度的 ISO 8601 字符串。"""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# ---------- 子结构 ----------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


ServiceStatus = Literal["running", "exited", "stopped", "failed"]


class LastExit(_Strict):
    at: str
    signal: str | None = None
    code: int | None = None


class ServiceState(_Strict):
    """一个服务（进程）。state 为 running 以外时 pid 为空。"""

    name: str
    kind: str = Field(description="http / db / worker / job / scheduler / ci")
    state: ServiceStatus
    port: int | None = Field(default=None, description="运行时监听端口；无端口的服务为空")
    pid: int | None = None
    started_at: str | None = None
    run_as: str = Field(description="运行账号，日志目录属主应与之匹配")
    health_path: str | None = Field(default=None, description="HTTP 健康检查路径，如 /health；无则为空")
    tls: bool = False
    log_file: str | None = Field(default=None, description="该服务写入的日志文件（节点内相对路径）")
    pool_size: int | None = Field(default=None, description="运行时线程池大小")
    mem_limit_mb: int | None = Field(default=None, description="运行时内存上限；null 表示未设")
    normal_response_ms: int = Field(default=50, description="健康时 /health 的典型响应毫秒数")
    last_exit: LastExit | None = None


class VolumeSmart(_Strict):
    status: Literal["PASSED", "FAILING"] = "PASSED"
    reallocated_sector_ct: int = 0


class VolumeState(_Strict):
    """一个数据卷。used_pct 是当前使用率；容量是模拟配额，不占宿主机真实磁盘。"""

    name: str
    mount: str
    total_gb: int
    used_pct: float
    smart: VolumeSmart = Field(default_factory=VolumeSmart)


class CertState(_Strict):
    """服务正在使用的证书。not_after 为到期日（YYYY-MM-DD）。"""

    name: str = Field(description="证书名，与服务名一致")
    subject: str
    not_after: str
    path: str


class CertStoreEntry(_Strict):
    """证书库里的备用证书（SOP-11 的替换来源）。"""

    store_id: str
    subject: str
    not_after: str
    status: Literal["valid", "expired", "revoked"]


class LogFileState(_Strict):
    path: str
    owner: str = Field(description="写入该文件的服务名")
    last_rotate_result: str = Field(default="ok", description="最近一次轮转结果：ok / permission denied / target busy")
    last_rotate_at: str | None = None


class JobState(_Strict):
    """计划任务。启停开关在 config 的 scheduler.jobs.<name>.enabled，不在这里。"""

    name: str
    schedule: str
    period_h: int
    last_run: str
    next_run: str


class BackupState(_Strict):
    name: str
    target: str | None = None
    last_result: Literal["ok", "failed"] = "ok"
    last_run_at: str
    last_success_at: str


class DependencyState(_Strict):
    """节点依赖的外部服务（模拟）。"""

    name: str
    host: str
    port: int
    reachable: bool = True


class FileState(_Strict):
    path: str
    size_kb: int
    checksum_ok: bool = True


class LogRecord(_Strict):
    ts: str
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    source: str
    message: str


# ---------- 节点状态 ----------


class NodeState(_Strict):
    schema_version: int = SCHEMA_VERSION
    node_id: str
    role: str
    description: str
    hosted_systems: list[str]
    created_at: str
    updated_at: str
    conn_limit: int | None = Field(default=None, description="连接数上限（数据库节点）；其余为空")
    services: dict[str, ServiceState]
    volumes: dict[str, VolumeState]
    certs: dict[str, CertState] = Field(default_factory=dict)
    cert_store: list[CertStoreEntry] = Field(default_factory=list)
    log_files: dict[str, LogFileState] = Field(default_factory=dict)
    jobs: dict[str, JobState] = Field(default_factory=dict)
    backups: dict[str, BackupState] = Field(default_factory=dict)
    dependencies: dict[str, DependencyState] = Field(default_factory=dict)
    files: dict[str, FileState] = Field(default_factory=dict)
    config: dict[str, Any]
    config_aliases: dict[str, str] = Field(default_factory=dict)
    metrics: dict[str, list[tuple[str, float]]]
    logs: list[LogRecord]

    @model_validator(mode="after")
    def _check(self) -> NodeState:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"状态文件版本 {self.schema_version} 与代码版本 {SCHEMA_VERSION} 不一致，请重置节点")
        for key, events in self.metrics.items():
            if not events:
                raise ValueError(f"指标 {key} 没有任何事件")
            stamps = [e[0] for e in events]
            if stamps != sorted(stamps):
                raise ValueError(f"指标 {key} 的事件不是按时间升序")
        return self

    # ----- 读 -----

    def current(self, key: str) -> float | None:
        """指标当前值（最后一个事件）；没有该指标返回 None。"""
        events = self.metrics.get(key)
        return events[-1][1] if events else None

    def cert_days_left(self, name: str, now: datetime) -> int:
        return (date.fromisoformat(self.certs[name].not_after) - now.astimezone(timezone.utc).date()).days

    def resolve_config_key(self, key: str) -> str | None:
        """把查询用的键解析成配置里的规范键：原样 → 别名表 → 补 service. 前缀。找不到返回 None。"""
        if key in self.config:
            return key
        aliased = self.config_aliases.get(key)
        if aliased in self.config:
            return aliased
        prefixed = f"service.{key}"
        if prefixed in self.config:
            return prefixed
        return None

    # ----- 写（只由 NodeStore.update 加锁调用） -----

    def set_metric(self, key: str, value: float, ts: datetime) -> None:
        """追加一个指标变化事件（按时间插入；同一时刻覆盖）。磁盘使用率同步更新卷的当前使用率。

        只在「现在」追加才会改变当前值：往历史中间插入时，比它更晚的旧事件不会被删除，仍然胜出。
        """
        stamp = iso(ts)
        events = self.metrics.setdefault(key, [])
        stamps = [e[0] for e in events]
        idx = bisect.bisect_left(stamps, stamp)
        if idx < len(events) and events[idx][0] == stamp:
            events[idx] = (stamp, float(value))
        else:
            events.insert(idx, (stamp, float(value)))
        if len(events) > MAX_EVENTS_PER_SERIES:
            del events[: len(events) - MAX_EVENTS_PER_SERIES]
        if key.startswith("disk_used_pct@") and events[-1][0] == stamp:
            volume = key.split("@", 1)[1]
            if volume in self.volumes:
                self.volumes[volume].used_pct = float(value)

    def set_config(self, key: str, value: Any) -> str:
        """改配置项，返回实际写入的规范键。键不存在时按新键写入。"""
        resolved = self.resolve_config_key(key) or key
        self.config[resolved] = value
        return resolved

    def add_log(self, level: str, source: str, message: str, ts: datetime) -> None:
        self.logs.append(LogRecord(ts=iso(ts), level=level, source=source, message=message))  # type: ignore[arg-type]
        self.logs.sort(key=lambda r: r.ts)
        if len(self.logs) > MAX_LOG_LINES:
            del self.logs[: len(self.logs) - MAX_LOG_LINES]

    def set_service_state(
        self,
        name: str,
        state: ServiceStatus,
        ts: datetime,
        *,
        pid: int | None = None,
        last_exit: LastExit | None = None,
    ) -> None:
        """改服务状态并写好派生指标：进程存活、端口、健康检查码与耗时、CPU、内存、忙线程数。

        变为 running：存活/端口/200 恢复，耗时回到典型值；其余状态：全部归零（健康检查码 0 = 连接被拒或无响应）。
        """
        svc = self.services[name]
        svc.state = state
        if state == "running":
            svc.pid = pid or svc.pid or (zlib.crc32(f"{self.node_id}:{name}".encode()) % 30000 + 1000)
            svc.started_at = iso(ts)
            svc.last_exit = None
            self.set_metric(f"process_alive@{name}", 1, ts)
            if svc.port is not None:
                self.set_metric(f"port_open@{name}", 1, ts)
            if svc.health_path:
                self.set_metric(f"http_status@{name}", 200, ts)
                self.set_metric(f"response_ms@{name}", svc.normal_response_ms, ts)
        else:
            svc.pid = None
            svc.last_exit = last_exit or LastExit(at=iso(ts))
            self.set_metric(f"process_alive@{name}", 0, ts)
            if svc.port is not None:
                self.set_metric(f"port_open@{name}", 0, ts)
            if svc.health_path:
                self.set_metric(f"http_status@{name}", 0, ts)
                self.set_metric(f"response_ms@{name}", 0, ts)
            for metric in ("cpu_pct", "mem_rss_mb", "worker_busy"):
                if f"{metric}@{name}" in self.metrics:
                    self.set_metric(f"{metric}@{name}", 0, ts)
