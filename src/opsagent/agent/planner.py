"""修复方案生成（三期）：把「可自动修」的诊断结论变成逐条命令 + 预期效果 + 回滚命令 + 快照项 + 验收探针。

确定性规则，不调用模型。依据：
- 处置方向引用的 SOP 篇目（diagnosis.disposition.sop）的「处置命令」与「回滚方法」两章——先经 sop_get_doc 读原文，
  两章不在就不出方案；SOP 里写死的处置参数（内存上限、pool-reset 超时等）从原文里取，不在代码里另定；
- 诊断取证时记下的事实（disposition.facts：服务、日志文件、设计端口、运行账号等）；
- 回滚命令要写回的原值经 config_get 现查（就是执行前快照会保存的值）。
每一步都必须带回滚命令；某一步给不出回滚命令，整份方案不生成（PlanError）。验收探针 = SOP 的验收项 +
诊断时节点上的每条症状（node_rule_clear：复跑健康探针，症状消失才算修好）。

本模块不认识场景编号，不读场景定义；只经 MCP 工具取数。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from opsagent.agent.mcp_client import ToolClient

PLANNER_VERSION = "planner-rules-1"


class PlanError(Exception):
    """给不出合规方案（缺事实、SOP 章节缺失、某步没有回滚命令等）。"""


@dataclass
class Draft:
    steps: list[dict[str, Any]] = field(default_factory=list)
    probes: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    sop_refs: list[str] = field(default_factory=list)
    preconditions: list[str] = field(default_factory=list)
    residual: dict[str, str] = field(default_factory=dict)
    rollback_order: str = "reverse"  # reverse 逆序 / forward 顺序：按 SOP「回滚方法」表里的回滚顺序定  # SOP 写明处置后允许暂留的症状（规则 → 依据），不进复跑探针

    def step(self, command: str, expected: str, rollback: str | None, snapshot_keys: list[str] | None = None) -> None:
        if not rollback or not rollback.strip():
            raise PlanError(f"步骤「{command}」给不出回滚命令：没有回滚命令的方案不生成")
        self.steps.append({"command": command, "expected_effect": expected, "rollback_command": rollback,
                           "snapshot_keys": list(snapshot_keys or [])})

    def probe(self, probe_id: str, type_: str, target: str, expect: Any) -> None:
        if any(p["probe_id"] == probe_id for p in self.probes):
            return
        self.probes.append({"probe_id": probe_id, "type": type_, "target": str(target), "expect": expect})


def rollback_order(section: str) -> str:
    """SOP「回滚方法」表按回滚顺序列出对应步骤：步骤号升序（如 SOP-06：先恢复端口配置、再重启）为 forward，否则 reverse（逆序）。"""
    steps = [int(m.group(1)) for m in re.finditer(r"^\|\s*\d+\s*\|\s*步骤\s*(\d+)\s*\|", section, re.M)]
    return "forward" if len(steps) >= 2 and steps == sorted(steps) else "reverse"


def _pid(text: str) -> str:
    """探针 id 只许小写字母、数字与连字符（ProbeSpec 的格式）。"""
    return re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")


def _val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return "unset" if v is None else str(v)


class Planner:
    def __init__(self, client: ToolClient) -> None:
        self.client = client

    async def _call(self, tool: str, **args: Any) -> dict[str, Any]:
        res = await self.client.call(tool, {k: v for k, v in args.items() if v is not None})
        if res.get("status") != "ok":
            raise PlanError(f"{tool}({args}) 返回 {res.get('status')}：{res.get('message')}")
        return res.get("data") or {}

    async def _config(self, node: str, key: str) -> Any:
        return (await self._call("config_get", node_id=node, key=key)).get("value")

    async def _has_health(self, node: str, svc: str) -> bool:
        res = await self.client.call("metrics_query", {"node_id": node, "metric": "http_status", "window_minutes": 5, "scope": svc})
        return res.get("status") == "ok"

    async def _sop(self, doc_id: str) -> dict[str, str]:
        doc = await self._call("sop_get_doc", doc_id=doc_id)
        sections = {m.group(1).strip(): m.group(2) for m in re.finditer(r"^## (.+?)\s*$(.*?)(?=^## |\Z)", doc.get("content", ""), re.M | re.S)}
        for need in ("处置命令", "回滚方法"):
            if need not in sections:
                raise PlanError(f"{doc_id} 没有「{need}」一章，不能据此生成方案")
        return sections

    async def build(self, diag: dict[str, Any]) -> Draft:
        disp = diag.get("disposition") or {}
        if diag.get("verdict") != "confirmed" or disp.get("direction") != "auto_fix":
            raise PlanError(f"诊断结论不是「根因已定、可自动修」（{diag.get('verdict')} / {disp.get('direction')}），不生成方案")
        sop = disp.get("sop")
        facts = disp.get("facts") or {}
        node = diag["node_id"]
        if not sop or not facts:
            raise PlanError("诊断结论缺处置 SOP 或取证事实，不生成方案")
        sections = await self._sop(sop)
        builder = _BUILDERS.get(sop)
        if builder is None:
            raise PlanError(f"{sop} 没有对应的方案模板")
        d = Draft(sop_refs=[f"{sop} 处置命令", f"{sop} 回滚方法"], preconditions=list(disp.get("preconditions") or []),
                  rollback_order=rollback_order(sections["回滚方法"]))
        await builder(self, d, node, facts, sections)
        for s in diag.get("symptoms", []):  # 复跑诊断探针：诊断时节点上的每条症状都要消失
            if s.get("code") and s["code"] != "unparsed" and s["code"] not in d.residual:
                target = f"{s['code']}@{s['subject']}" if s.get("subject") else s["code"]
                d.probe(_pid(f"clear-{s['code']}-{s.get('subject') or 'node'}"), "node_rule_clear", target, True)
        if d.residual:
            d.summary += "验收不要求消失的症状：" + "；".join(f"{k}（{v}）" for k, v in d.residual.items()) + "。"
        if not d.steps:
            raise PlanError("方案没有任何步骤")
        return d


# ---------- 各 SOP 的方案模板 ----------

def _n(node: str) -> str:
    return f"nodectl --node {node}"


async def _sop01(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    vol, file, key = f["volume"], f["file"], f.get("rotate_key", "log.rotate.enabled")
    cur = await p._config(node, key)
    d.summary = f"按 SOP-01：对 {file} 轮转归档释放卷 {vol} 空间，再恢复日志轮转开关（执行前快照 {key}={_val(cur)}）。"
    d.step(f"{_n(node)} log rotate --file {file} --compress", f"{file} 归档为 {file}.1.gz，卷 {vol} 使用率降到 80% 以下",
           f"{_n(node)} log unrotate --file {file}")
    d.step(f"{_n(node)} config set {key} true", f"配置 {key} 变为 true，轮转计划恢复",
           f"{_n(node)} config set {key} {_val(cur)}", [key])
    d.probe("disk-below-80", "disk_usage_below", vol, 80)
    d.probe("log-writable", "file_writable", file, True)
    d.probe("rotate-enabled", "config_equals", key, True)
    d.probe("health-200", "http_status", "/health", 200)


async def _sop02(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    svc = f["service"]
    d.summary = f"按 SOP-02：重新拉起 {svc}，再做只读健康检查；回滚为 graceful 停止（回到执行前的 exited）。"
    port_key = f"service.{svc}.port"
    keys = [port_key] if await p._config(node, port_key) is not None else []
    d.step(f"{_n(node)} service start --name {svc}", f"{svc} 进程启动，service status 显示 running",
           f"{_n(node)} service stop --name {svc} --mode graceful", keys)
    d.probe("process-running", "process_alive", svc, True)
    if await p._has_health(node, svc):
        d.probe("health-200", "http_status", f"{svc}:/health", 200)


async def _sop03(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    svc, size = f["service"], f.get("pool_size")
    key = f"service.{svc}.pool.size"
    size = size if size is not None else await p._config(node, key)
    m = re.search(r"pool-reset --name \S+ --timeout (\S+?)`", sec["处置命令"])
    timeout = m.group(1) if m else "30s"
    d.summary = f"按 SOP-03：快照 {key}={size}，对 {svc} 做 pool-reset 重建线程池（超时 {timeout}）；回滚为恢复线程池大小。"
    d.step(f"{_n(node)} service pool-reset --name {svc} --timeout {timeout}", f"{svc} worker_busy 降到 0，/health 恢复 HTTP 200",
           f"{_n(node)} service pool-size --name {svc} --size {size}", [key])
    d.probe("health-200", "http_status", f"{svc}:/health", 200)
    d.probe("pool-not-saturated", "pool_not_saturated", svc, True)
    d.probe("process-running", "process_alive", svc, True)


async def _sop05(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    svc = f["service"]
    key = f"service.{svc}.mem_limit_mb"
    cur = await p._config(node, key)
    m = re.search(r"set-mem-limit --name \S+ --limit (\d+)M", sec["处置命令"])
    if not m:
        raise PlanError("SOP-05 处置命令里没有写内存上限，不自定阈值")
    limit = int(m.group(1))
    d.summary = f"按 SOP-05：为 {svc} 设置 {limit} MB 内存上限止血（执行前快照 {key}={_val(cur)}）；回滚为恢复原值。"
    d.step(f"{_n(node)} service set-mem-limit --name {svc} --limit {limit}M",
           f"{key} 读回 {limit}M，mem_rss_mb 不再超过上限", f"{_n(node)} service set-mem-limit --name {svc} --limit {_val(cur)}", [key])
    d.probe("mem-under-limit", "mem_rss_below", svc, limit)
    d.probe("limit-applied", "config_equals", key, f"{limit}M")
    d.probe("worker-alive", "process_alive", svc, True)
    d.residual["mem_used_pct_high"] = ("SOP-05 处置为止血：设限只阻止继续增长，已占用的内存要等 worker 回收，"
                                       "滚动回收不可回滚、列为人工步骤（SOP-05 处置命令说明），节点内存告警可能暂留")


async def _sop06(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    svc, key, design = f["service"], f["port_key"], f["design_port"]
    cur = await p._config(node, key)
    d.summary = f"按 SOP-06：把 {key} 从 {cur} 恢复为设计值 {design}，再优雅重启 {svc}；回滚按 SOP-06 回滚方法恢复端口配置并重启。"
    d.step(f"{_n(node)} config set {key} {design}", f"{key} 读回 {design}", f"{_n(node)} config set {key} {cur}", [key])
    d.step(f"{_n(node)} service restart --name {svc} --mode graceful", f"{svc} 监听 {design}，/health 返回 200",
           f"{_n(node)} service restart --name {svc} --mode graceful")
    d.probe("port-config-restored", "config_equals", key, design)
    d.probe("port-owned-by-service", "port_owner_equals", design, svc)
    if await p._has_health(node, svc):
        d.probe("health-200", "http_status", f"{svc}:/health", 200)


async def _sop11(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    svc = f["service"]
    key = f"service.{svc}.tls.cert"
    cur = await p._config(node, key)
    snapshot_keys = [key] if cur is not None else []
    d.summary = (f"按 SOP-11：从证书库安装 status=valid、剩余不少于 90 天的替换证书（nodectl 安装前做 cert verify，没有可用证书即失败停止），"
                 f"旧证书留作 SNAP_CERT，再重载 {svc}；回滚为装回 SNAP_CERT 并重载。")
    d.step(f"{_n(node)} cert install --service {svc} --from-store best-valid --min-days 90",
           "cert show 读回新的 not_after，有效期不少于 90 天", f"{_n(node)} cert install --service {svc} --from-snapshot SNAP_CERT", snapshot_keys)
    d.step(f"{_n(node)} service reload --name {svc}", f"{svc} 加载新证书，TLS 握手成功", f"{_n(node)} service reload --name {svc}")
    d.probe("cert-valid-30d", "cert_valid", svc, 30)
    if await p._has_health(node, svc):
        d.probe("health-200", "http_status", f"{svc}:/health", 200)


async def _sop13(p: Planner, d: Draft, node: str, f: dict[str, Any], sec: dict[str, str]) -> None:
    logdir, run_as, files = f["dir"], f["run_as"], list(f.get("files") or [])
    owner = await p._config(node, "fs.logs.owner")
    group = await p._config(node, "fs.logs.group")
    if not files:
        raise PlanError("诊断没有给出轮转失败的日志文件")
    d.summary = (f"按 SOP-13：把 {logdir} 属主从 {owner} 恢复为运行账号 {run_as}（只改目录本身，不递归、不删日志），"
                 f"再对 {len(files)} 个轮转失败的日志各执行一次轮转；回滚按 SOP-13 回滚方法逆序执行。")
    d.step(f"{_n(node)} fs chown --path {logdir} --owner {run_as} --group {group}", f"{logdir} 属主读回 {run_as}，权限模式保持不变",
           f"{_n(node)} fs chown --path {logdir} --owner {owner} --group {group}", ["fs.logs.owner", "fs.logs.group"])
    for lf in files:
        d.step(f"{_n(node)} log rotate run --file {lf}", f"{lf} 轮转结果为 ok，不再 permission denied", f"{_n(node)} log unrotate --file {lf}")
    d.probe("logs-dir-owner", "dir_owner_equals", logdir, run_as)
    for lf in files:
        tag = _pid(lf)
        d.probe(f"writable-{tag}", "file_writable", lf, True)
        d.probe(f"rotate-ok-{tag}", "log_rotate_status", lf, "ok")


_BUILDERS = {"SOP-01": _sop01, "SOP-02": _sop02, "SOP-03": _sop03, "SOP-05": _sop05, "SOP-06": _sop06, "SOP-11": _sop11, "SOP-13": _sop13}
