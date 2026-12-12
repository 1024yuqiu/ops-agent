"""执行前快照与恢复比对（三期）。

快照 = 方案指定的配置项原值 + 节点状态指纹：
- config：方案各步 snapshot_keys 的并集，按 config_get 同样的规则解析键，记原值（回滚后逐项比对、必要时按快照写回）；
- fingerprint：服务（状态、运行端口、线程池、内存上限）、证书（到期日、文件）、日志文件（轮转结果）、卷使用率、
  各服务健康检查码与忙线程数、全部配置项（nodectl. 工作区除外）。回滚后与快照逐项比对，差异逐条列出，
  restored = 配置项全部一致 且 指纹无差异。

快照正本写审计（snapshot_saved 的 payload，三种数据库引擎都能取回），同时落一份到 <data_dir>/snapshots/<snapshot_id>.json 便于人工核对。
快照本身不回滚、不删除（SOP 各篇「回滚方法」：快照保留）。
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from opsagent.nodes.model import NodeState, iso


def new_snapshot_id(now: datetime | None = None) -> str:
    return f"SNAP-{(now or datetime.now(timezone.utc)):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"


def fingerprint(state: NodeState) -> dict[str, Any]:
    fp: dict[str, Any] = {}
    for s in state.services.values():
        fp[f"service.{s.name}"] = {"state": s.state, "port": s.port, "pool_size": s.pool_size, "mem_limit_mb": s.mem_limit_mb}
        for m in ("http_status", "worker_busy"):
            v = state.current(f"{m}@{s.name}")
            if v is not None:
                fp[f"metric.{m}@{s.name}"] = v
    for c in state.certs.values():
        fp[f"cert.{c.name}"] = {"not_after": c.not_after, "path": c.path}
    for lf in state.log_files.values():
        fp[f"log.{lf.path}"] = lf.last_rotate_result
    for v in state.volumes.values():
        fp[f"volume.{v.name}"] = round(v.used_pct, 1)
    for k, v in state.config.items():
        if not k.startswith("nodectl."):
            fp[f"config.{k}"] = v
    return fp


def capture(state: NodeState, config_keys: list[str], now: datetime, plan_id: str | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {}
    missing: list[str] = []
    for key in config_keys:
        resolved = state.resolve_config_key(key)
        if resolved is None:
            missing.append(key)
            continue
        config[resolved] = state.config[resolved]
    return {"snapshot_id": new_snapshot_id(now), "node_id": state.node_id, "plan_id": plan_id, "taken_at": iso(now),
            "requested_keys": list(config_keys), "config": config, "missing_keys": missing, "fingerprint": fingerprint(state)}


def diff(snapshot: dict[str, Any], state: NodeState) -> tuple[list[str], list[str]]:
    """返回（配置项差异，指纹差异），每条是一句可读说明。"""
    cfg_diff = []
    for key, old in snapshot["config"].items():
        now_v = state.config.get(key)
        if now_v != old:
            cfg_diff.append(f"配置 {key}：快照 {old!r}，现在 {now_v!r}")
    fp_old, fp_new = snapshot["fingerprint"], fingerprint(state)
    fp_diff = []
    for key in sorted(set(fp_old) | set(fp_new)):
        a, b = fp_old.get(key), fp_new.get(key)
        if key.startswith("volume.") and a is not None and b is not None and abs(float(a) - float(b)) <= 0.5:
            continue
        if a != b:
            fp_diff.append(f"{key}：快照 {json.dumps(a, ensure_ascii=False)}，现在 {json.dumps(b, ensure_ascii=False)}")
    return cfg_diff, fp_diff


def write_file(data_dir: Path, snapshot: dict[str, Any]) -> Path:
    folder = Path(data_dir) / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{snapshot['snapshot_id']}.json"
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    return path
