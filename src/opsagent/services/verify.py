"""验收探针（verify_check 背后的实现，三期）：按探针集逐项读模拟节点当前状态，只读。

探针类型与 schemas/scenario.schema.json 的 verify_probes 同构（type / target / expect），覆盖 12 个场景用到的全部类型，
另加两条「复跑诊断探针」类型，把健康探针（nodes.probe，即 node_list 的判定）原样再跑一遍：
- node_rule_clear：target 为告警规则名（可带 @对象，如 service_not_running@oa-web），expect=true 表示该规则此刻不再点亮；
- node_healthy：target 为节点名，expect=true 表示节点整体回到 healthy。
未知类型不猜：该项判失败，observed 写明「未知探针类型」。
"""

from __future__ import annotations

from typing import Any

from opsagent.nodes.model import NodeState
from opsagent.nodes.nodectl import dir_writable_by, port_holder
from opsagent.nodes.probe import DISK_CRIT, evaluate
from opsagent.nodes.store import NodeStore


def _health_services(state: NodeState, target: str) -> list[str]:
    """http_status 探针的作用对象：target 为 '<服务>:<路径>' 时只看该服务，否则看所有带该健康检查路径的服务。"""
    if ":" in target and not target.startswith("/"):
        name = target.split(":", 1)[0]
        return [name] if name in state.services else []
    return [s.name for s in state.services.values() if s.health_path == target]


def _code(state: NodeState, name: str) -> float:
    svc = state.services[name]
    return float(state.current(f"http_status@{name}") or 0) if svc.state == "running" else 0.0


def evaluate_probe(state: NodeState, now, probe: dict[str, Any]) -> dict[str, Any]:
    t, target, expect = probe["type"], str(probe["target"]), probe.get("expect")
    observed: Any = None
    passed = False
    if t == "disk_usage_below":
        vol = state.volumes.get(target)
        observed = vol.used_pct if vol else f"没有卷 {target}"
        passed = bool(vol) and vol.used_pct < float(expect)
    elif t == "file_writable":
        lf = state.log_files.get(target)
        if lf is None:
            observed = f"没有日志文件 {target}"
        else:
            vol = state.volumes.get("data") or next(iter(state.volumes.values()))
            owner_ok = dir_writable_by(state, lf.owner)
            space_ok = vol.used_pct < DISK_CRIT
            observed = {"dir_owner": state.config.get("fs.logs.owner"), "run_as": state.services[lf.owner].run_as if lf.owner in state.services else None,
                        "volume_used_pct": vol.used_pct}
            passed = (owner_ok and space_ok) == bool(expect)
    elif t == "config_equals":
        key = state.resolve_config_key(target)
        observed = state.config.get(key) if key else None
        passed = key is not None and observed == expect
    elif t == "config_valid":
        svc = state.services.get(target)
        observed = _code(state, target) if svc else f"没有服务 {target}"
        passed = bool(svc) and ((observed == 200) == bool(expect))
    elif t in ("http_status", "probe_timeout"):
        names = _health_services(state, target)
        codes = {n: _code(state, n) for n in names}
        observed = codes or f"没有带 {target} 健康检查的服务"
        if t == "http_status":
            passed = bool(codes) and all(c == float(expect) for c in codes.values())
        else:
            passed = bool(codes) and (any(c == 0 for c in codes.values()) == bool(expect))
    elif t == "process_alive":
        svc = state.services.get(target)
        observed = svc.state if svc else f"没有服务 {target}"
        passed = bool(svc) and ((svc.state == "running") == bool(expect))
    elif t == "mem_rss_below":
        v = state.current(f"mem_rss_mb@{target}")
        observed = v
        passed = v is not None and v < float(expect)
    elif t == "pool_not_saturated":
        svc = state.services.get(target)
        busy = state.current(f"worker_busy@{target}")
        observed = {"worker_busy": busy, "pool_size": svc.pool_size if svc else None}
        passed = bool(svc and svc.pool_size) and busy is not None and ((busy < svc.pool_size) == bool(expect))
    elif t == "port_owner_equals":
        holder = port_holder(state, int(target))
        observed = holder
        passed = holder == expect
    elif t == "port_open":
        name, _, port = target.partition(":")
        dep = state.dependencies.get(name)
        if dep is not None:
            observed = dep.reachable
        else:
            observed = port_holder(state, int(port or name)) is not None if (port or name).isdigit() else f"没有依赖 {target}"
        passed = observed is bool(expect)
    elif t == "cert_valid":
        if target not in state.certs:
            observed = f"没有服务 {target} 的证书"
        else:
            left = state.cert_days_left(target, now)
            observed = left
            passed = (left >= int(expect)) if isinstance(expect, int) and not isinstance(expect, bool) else ((left > 0) == bool(expect))
    elif t == "dir_owner_equals":
        observed = state.config.get("fs.logs.owner") if target == state.config.get("log.dir", "logs/") else f"不支持的目录 {target}"
        passed = observed == expect
    elif t == "log_rotate_status":
        lf = state.log_files.get(target)
        observed = lf.last_rotate_result if lf else f"没有日志文件 {target}"
        passed = observed == expect
    elif t == "backup_status":
        bk = state.backups.get(target)
        observed = bk.last_result if bk else f"没有备份任务 {target}"
        passed = observed == expect
    elif t == "disk_smart_alert":
        vol = state.volumes.get(target)
        observed = vol.smart.status if vol else f"没有卷 {target}"
        passed = bool(vol) and ((vol.smart.status != "PASSED") == bool(expect))
    elif t == "checksum_match":
        f = next((x for x in state.files.values() if x.path == target or x.path.endswith("/" + target)), None)
        observed = f.checksum_ok if f else f"没有文件 {target}"
        passed = bool(f) and (f.checksum_ok == bool(expect))
    elif t == "node_rule_clear":
        rule, _, subject = target.partition("@")
        rep = evaluate(state, now)
        lit = [r for r in rep.blocking() if r.code == rule and (not subject or r.subject == subject)]
        observed = [r.detail for r in lit] or "未点亮"
        passed = (not lit) == bool(expect)
    elif t == "node_healthy":
        rep = evaluate(state, now)
        observed = {"status": rep.status, "reasons": [r.detail for r in rep.blocking()]}
        passed = rep.healthy == bool(expect)
    else:
        observed = f"未知探针类型 {t}"
    return {"probe_id": probe["probe_id"], "type": t, "target": target, "passed": bool(passed), "observed": observed, "expected": expect}


def run_probes(store: NodeStore, node_id: str, probes: list[dict[str, Any]]) -> dict[str, Any]:
    state = store.load(node_id)
    now = store.clock()
    results = [evaluate_probe(state, now, p) for p in probes]
    return {"node_id": node_id, "results": results, "all_passed": bool(results) and all(r["passed"] for r in results),
            "checked_at": now.isoformat()}
