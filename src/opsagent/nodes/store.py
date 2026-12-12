"""节点状态的本机文件存储。

每台节点一个文件：<data_dir>/nodes/<node_id>/state.json，进程重启后直接读回。

- 读：每次都从磁盘读最新文件，不缓存。MCP 服务、故障注入器、巡检将来是不同进程，各自改完对方马上可见。
- 写：NodeStore.update 在「节点目录总锁」内读 → 改 → 写临时文件 → 原子替换，不会写出半截文件；
  总锁是 <data_dir>/nodes/.lock（独占创建的锁文件，超过 60 秒视为残留自动清除）。
- 状态文件损坏（不是合法 JSON 或字段不合模型）直接抛 NodeStateError，不会悄悄重建覆盖，
  避免把故障现场当成「没初始化」冲掉。要重来请显式 reset()。
- 文件正文：除 metrics 与 logs 外缩进排版，metrics 一条序列一行、logs 一条日志一行，方便人直接打开核对。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from pydantic import ValidationError

from opsagent.config import Settings
from opsagent.nodes.baseline import NODE_IDS, build_baseline
from opsagent.nodes.model import NodeState, iso

T = TypeVar("T")

_LOCK_TIMEOUT_S = 10.0
_LOCK_STALE_S = 60.0
_IO_RETRIES = 20  # Windows 上读写同一文件偶发 PermissionError，短暂重试


class NodeStateError(RuntimeError):
    """状态文件读写失败或内容不合法。"""


class UnknownNodeError(KeyError):
    def __init__(self, node_id: str, available: Sequence[str]) -> None:
        super().__init__(node_id)
        self.node_id = node_id
        self.available = tuple(available)

    def __str__(self) -> str:
        return f"未知节点 {self.node_id!r}，可用节点：{', '.join(self.available)}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def render(state: NodeState) -> str:
    """序列化为状态文件正文（UTF-8，无 BOM，LF 换行）。"""
    data = state.model_dump(mode="json")
    metrics = data.pop("metrics")
    logs = data.pop("logs")
    head = json.dumps(data, ensure_ascii=False, indent=2)
    compact = {"ensure_ascii": False, "separators": (",", ":")}
    metric_lines = ",\n".join(f"    {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, **compact)}" for k, v in metrics.items())
    log_lines = ",\n".join(f"    {json.dumps(r, **compact)}" for r in logs)
    return f'{head[:-2]},\n  "metrics": {{\n{metric_lines}\n  }},\n  "logs": [\n{log_lines}\n  ]\n}}\n'


class NodeStore:
    def __init__(self, root: Path, node_ids: Sequence[str] = NODE_IDS, clock: Callable[[], datetime] = utcnow) -> None:
        self.root = Path(root)
        self.node_ids = tuple(node_ids)
        self.clock = clock

    @classmethod
    def from_settings(cls, settings: Settings, clock: Callable[[], datetime] = utcnow) -> NodeStore:
        return cls(settings.data_dir / "nodes", NODE_IDS[: settings.node_count], clock)

    # ----- 路径与锁 -----

    def path(self, node_id: str) -> Path:
        self._check(node_id)
        return self.root / node_id / "state.json"

    def _check(self, node_id: str) -> None:
        if node_id not in self.node_ids:
            raise UnknownNodeError(node_id, self.node_ids)

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.root / ".lock"
        deadline = time.monotonic() + _LOCK_TIMEOUT_S
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > _LOCK_STALE_S:
                        lock.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise NodeStateError(f"等待节点状态锁超时：{lock}")
                time.sleep(0.05)
                continue
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)

    # ----- 读写 -----

    def _read(self, node_id: str) -> NodeState:
        path = self.path(node_id)
        for attempt in range(_IO_RETRIES):
            try:
                text = path.read_text(encoding="utf-8")
                break
            except PermissionError:
                if attempt == _IO_RETRIES - 1:
                    raise NodeStateError(f"读取状态文件被拒绝：{path}") from None
                time.sleep(0.02)
            except FileNotFoundError:
                raise NodeStateError(f"节点 {node_id} 尚未初始化：{path} 不存在") from None
        try:
            return NodeState.model_validate_json(text)
        except ValidationError as exc:
            raise NodeStateError(f"状态文件损坏或与模型不符：{path}\n{exc}") from exc

    def _write(self, state: NodeState) -> None:
        path = self.path(state.node_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"state.json.{os.getpid()}.tmp")
        tmp.write_text(render(state), encoding="utf-8", newline="\n")
        for attempt in range(_IO_RETRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == _IO_RETRIES - 1:
                    tmp.unlink(missing_ok=True)
                    raise NodeStateError(f"替换状态文件被拒绝：{path}") from None
                time.sleep(0.02)

    def load(self, node_id: str) -> NodeState:
        """读某节点的最新状态。"""
        return self._read(node_id)

    def update(self, node_id: str, change: Callable[[NodeState, datetime], T]) -> T:
        """加锁：读最新状态 → change(state, now) 原地修改 → 写回。返回 change 的返回值。"""
        self._check(node_id)
        with self._lock():
            state = self._read(node_id)
            now = self.clock()
            result = change(state, now)
            state.updated_at = iso(now)
            self._write(state)
            return result

    # ----- 初始化与重置 -----

    def is_initialized(self) -> bool:
        return all(self.path(n).exists() for n in self.node_ids)

    def ensure_initialized(self) -> list[str]:
        """给还没有状态文件的节点写入健康基线；已有的一概不动。返回本次新建的节点。"""
        if self.is_initialized():
            return []
        created: list[str] = []
        with self._lock():
            now = self.clock()
            for node_id in self.node_ids:
                if not self.path(node_id).exists():
                    self._write(build_baseline(node_id, now))
                    created.append(node_id)
        return created

    def reset(self, node_id: str | None = None) -> None:
        """把一台（或全部）节点重置为全新的健康基线。会覆盖现有状态，调用方负责确认。"""
        targets = self.node_ids if node_id is None else (node_id,)
        for n in targets:
            self._check(n)
        with self._lock():
            now = self.clock()
            for n in targets:
                self._write(build_baseline(n, now))
