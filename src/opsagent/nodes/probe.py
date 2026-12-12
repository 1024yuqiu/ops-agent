"""节点健康探针：服务状态 + 关键指标阈值 → 一个明确的健康/不健康结论与原因清单。

结论三档（与 MCP NodeInfo.status 同一枚举）：
- healthy   没有 warning 及以上的原因
- degraded  有 warning，没有 critical
- down      有 critical（服务没起来、健康检查无响应或 5xx、磁盘/CPU/内存到严重线、证书过期、SMART 失败、数据文件损坏）

原因分三级：info（只记录，如证书进入 14 天预警）、warning、critical。info 不影响结论。

阈值取自 SOP（content/sop），探针只判断「此刻」的值；「持续 N 分钟」这类时长条件由二期巡检按多次探针结果判定。
数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from opsagent.nodes.model import NodeState

# 阈值与出处
DISK_WARN, DISK_CRIT = 90.0, 95.0  # SOP-01：≥90% 告警，≥95% 严重
CPU_WARN, CPU_CRIT = 85.0, 95.0  # SOP-04
MEM_WARN, MEM_CRIT = 85.0, 95.0  # SOP-05
CONN_WARN_RATIO = 0.9  # SOP-10：连接数达 max_connections 的 90% 告警，用满为严重
SLOW_RESPONSE_MS = 2000  # 健康检查响应慢；SOP-03 以 5 秒无响应判定假死（此时响应码为 0）
CERT_NOTICE_DAYS = 14  # SOP-11：剩 1–14 天只记录预警


@dataclass(frozen=True)
class Reason:
    code: str
    severity: str  # info / warning / critical
    subject: str
    detail: str


@dataclass(frozen=True)
class HealthReport:
    node_id: str
    status: str  # healthy / degraded / down
    checked_at: datetime
    reasons: tuple[Reason, ...]

    @property
    def healthy(self) -> bool:
        return self.status == "healthy"

    def blocking(self) -> list[Reason]:
        """影响结论的原因（warning 与 critical）。"""
        return [r for r in self.reasons if r.severity != "info"]

    def summary(self) -> str:
        if self.healthy:
            return f"{self.node_id}: healthy"
        return f"{self.node_id}: {self.status} — " + "；".join(r.detail for r in self.blocking())


def evaluate(state: NodeState, now: datetime) -> HealthReport:
    reasons: list[Reason] = []

    def add(code: str, severity: str, subject: str, detail: str) -> None:
        reasons.append(Reason(code, severity, subject, detail))

    # --- 服务 ---
    for svc in state.services.values():
        if svc.state != "running":
            how = ""
            if svc.last_exit:
                how = f"（{svc.last_exit.signal or '退出码 ' + str(svc.last_exit.code)}）"
            add("service_not_running", "critical", svc.name, f"服务 {svc.name} 状态为 {svc.state}{how}")
            continue
        if svc.port is not None and state.current(f"port_open@{svc.name}") == 0:
            add("port_closed", "critical", svc.name, f"服务 {svc.name} 端口 {svc.port} 不可连")
        if svc.health_path:
            code = state.current(f"http_status@{svc.name}")
            ms = state.current(f"response_ms@{svc.name}")
            if code == 0:
                add("health_no_response", "critical", svc.name, f"服务 {svc.name} {svc.health_path} 无响应（超时或连接被拒）")
            elif code is not None and code != 200:
                sev = "critical" if code >= 500 else "warning"
                add("health_bad_status", sev, svc.name, f"服务 {svc.name} {svc.health_path} 返回 {int(code)}")
            if ms is not None and ms >= SLOW_RESPONSE_MS and code != 0:
                add("health_slow", "warning", svc.name, f"服务 {svc.name} 健康检查耗时 {int(ms)}ms")
            busy = state.current(f"worker_busy@{svc.name}")
            if svc.pool_size and busy is not None and busy >= svc.pool_size:
                add("pool_saturated", "warning", svc.name,
                    f"服务 {svc.name} 线程池占满（worker_busy={int(busy)} / pool.size={svc.pool_size}）")

    # --- 节点级资源 ---
    for metric, warn, crit, label in (("cpu_pct", CPU_WARN, CPU_CRIT, "CPU"), ("mem_used_pct", MEM_WARN, MEM_CRIT, "内存")):
        v = state.current(metric)
        if v is not None and v >= warn:
            add(f"{metric}_high", "critical" if v >= crit else "warning", metric, f"{label}使用率 {v:g}%（告警线 {warn:g}%）")

    for vol in state.volumes.values():
        if vol.used_pct >= DISK_WARN:
            add("disk_high", "critical" if vol.used_pct >= DISK_CRIT else "warning", vol.name,
                f"卷 {vol.name} 使用率 {vol.used_pct:g}%（告警线 {DISK_WARN:g}%）")
        if vol.smart.status != "PASSED":
            add("smart_failing", "critical", vol.name,
                f"卷 {vol.name} SMART 自检异常（Reallocated_Sector_Ct={vol.smart.reallocated_sector_ct}）")

    if state.conn_limit:
        conns = state.current("conn_count")
        if conns is not None and conns >= state.conn_limit:
            add("conn_exhausted", "critical", "conn_count", f"连接数 {int(conns)} 已用满上限 {state.conn_limit}")
        elif conns is not None and conns >= state.conn_limit * CONN_WARN_RATIO:
            add("conn_high", "warning", "conn_count", f"连接数 {int(conns)} 达上限 {state.conn_limit} 的 90% 水位")

    # --- 证书、日志轮转、计划任务、备份、依赖、关键文件 ---
    for cert in state.certs.values():
        left = state.cert_days_left(cert.name, now)
        if left <= 0:
            add("cert_expired", "critical", cert.name, f"证书 {cert.name} 已过期（days_left={left}）")
        elif left <= CERT_NOTICE_DAYS:
            add("cert_expiring", "info", cert.name, f"证书 {cert.name} 将在 {left} 天后到期（预警）")

    for lf in state.log_files.values():
        if lf.last_rotate_result != "ok":
            add("log_rotate_failed", "warning", lf.path, f"日志 {lf.path} 最近一次轮转结果：{lf.last_rotate_result}")

    for job in state.jobs.values():
        if state.config.get(f"scheduler.jobs.{job.name}.enabled") is False:
            add("job_disabled", "warning", job.name, f"计划任务 {job.name} 被停用")

    for bk in state.backups.values():
        if bk.last_result != "ok":
            add("backup_failed", "warning", bk.name, f"备份任务 {bk.name} 最近一次结果为 {bk.last_result}")

    for dep in state.dependencies.values():
        if not dep.reachable:
            add("dependency_down", "warning", dep.name, f"依赖 {dep.name}:{dep.port} 不可达")

    for f in state.files.values():
        if not f.checksum_ok:
            add("file_corrupted", "critical", f.path, f"文件 {f.path} 校验和与记录不一致")

    severities = {r.severity for r in reasons}
    status = "down" if "critical" in severities else "degraded" if "warning" in severities else "healthy"
    return HealthReport(state.node_id, status, now, tuple(reasons))
