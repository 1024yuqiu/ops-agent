"""事故/审计数据库（SQLite）。

一期只提供建库：按 schemas/incident_audit.sql 建表。读写接口在三期、四期随业务补。
审计表只许追加（库内触发器禁止 UPDATE/DELETE），演示「一键重置」靠删库重建，不靠删行。
"""

import sqlite3
from pathlib import Path

from opsagent.config import Settings

SCHEMA_RELPATH = Path("schemas") / "incident_audit.sql"


def schema_sql(settings: Settings) -> str:
    """读取 DDL 文本。"""
    return (settings.home / SCHEMA_RELPATH).read_text(encoding="utf-8")


def connect(path: Path | str) -> sqlite3.Connection:
    """打开数据库连接并开启外键约束（SQLite 默认关闭）。"""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(settings: Settings, path: Path | str | None = None) -> sqlite3.Connection:
    """建库建表并返回连接。path 为 ':memory:' 时只在内存里建（自检用）。"""
    target = settings.db_path if path is None else path
    if isinstance(target, Path):
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(target)
    conn.executescript(schema_sql(settings))
    return conn
