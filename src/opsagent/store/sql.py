"""事故/审计库适配层（三期，企业接口 #1）：SQLite / MySQL / PostgreSQL 经 OPSAGENT_DB_ENGINE 切换。

调用方只写一种 SQL：
- 占位符一律用 `?`，适配层按引擎换成驱动要的 `%s`（字面量里的 `%` 同时转义）。
- 引擎差异只有几处，用本模块的方言辅助生成：时间排序（ts_order）、JSON 字段取文本（json_text）、
  写事务加锁（write_tx：SQLite 用 BEGIN IMMEDIATE，MySQL 用 GET_LOCK，PostgreSQL 用 pg_advisory_xact_lock，
  都是「整库写入串行」，与二期 SQLite 的 BEGIN IMMEDIATE 口径一致）、自增主键取回（insert 返回新行 id）。
- 行一律是 Row（dict 子类，另支持按下标取值），sqlite3.Row / pymysql DictCursor / psycopg dict_row 的差别在这里抹平。

建表与迁移：三引擎各有一份 DDL（schemas/incident_audit.sql 是 SQLite 正本，schemas/mysql/、schemas/postgresql/ 下是同构译本：
同样两张表 + 对账视图、同样的列名与枚举、同样的约束与「审计只追加」触发器）。migrate() 幂等：
SQLite 原样执行（全是 IF NOT EXISTS）；MySQL / PostgreSQL 先查 information_schema，两张表都在就跳过，否则按语句逐条执行。
PRAGMA user_version / 版本号都是 1。

驱动：SQLite 用标准库；MySQL 用 PyMySQL，PostgreSQL 用 psycopg 3（可选依赖，切到该引擎才导入）。
连接参数只从 Settings 来，密码不进日志与异常文本。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opsagent.config import Settings

SCHEMA_FILES = {
    "sqlite": Path("schemas") / "incident_audit.sql",
    "mysql": Path("schemas") / "mysql" / "incident_audit.sql",
    "postgresql": Path("schemas") / "postgresql" / "incident_audit.sql",
}
SCHEMA_VERSION = 1
DEFAULT_PORTS = {"mysql": 3306, "postgresql": 5432}
_STMT_SPLIT = re.compile(r"^-- @@\s*$", re.M)  # MySQL / PostgreSQL DDL 的语句分隔行（触发器体内有分号，不能按分号切）
_BUSY_TIMEOUT_S = 10.0
_LOCK_NAME = "opsagent.write"
_PG_LOCK_KEY = 0x0A5A0001


class DbError(Exception):
    """适配层自身的错误（引擎不可用、驱动缺失、连接失败等）。"""


class Row(dict):
    """dict 子类：r["col"]、dict(r)、r.keys() 照常用，另支持 r[0] 按列序取值（兼容 sqlite3.Row 的用法）。"""

    __slots__ = ("_order",)

    def __init__(self, cols: Sequence[str], values: Sequence[Any]) -> None:
        super().__init__(zip(cols, values))
        self._order = tuple(cols)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return dict.__getitem__(self, self._order[key])
        return dict.__getitem__(self, key)


class Cursor:
    def __init__(self, raw: Any, lastrowid: int | None = None) -> None:
        self._raw = raw
        self.lastrowid = lastrowid

    def _cols(self) -> list[str]:
        return [d[0] for d in (self._raw.description or [])]

    def fetchone(self) -> Row | None:
        r = self._raw.fetchone()
        if r is None:
            return None
        return Row(self._cols(), list(r.values()) if isinstance(r, dict) else list(r))

    def fetchall(self) -> list[Row]:
        cols = self._cols()
        return [Row(cols, list(r.values()) if isinstance(r, dict) else list(r)) for r in self._raw.fetchall()]

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount


class Conn:
    """一条连接。默认自动提交；写事务用 Database.write_tx(conn)。"""

    def __init__(self, db: Database, raw: Any) -> None:
        self.db = db
        self.raw = raw

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor:
        cur = self.raw.cursor() if self.db.engine != "sqlite" else None
        if self.db.engine == "sqlite":
            raw = self.raw.execute(sql, tuple(params))
            return Cursor(raw, raw.lastrowid)
        text = self.db.translate(sql, bool(params))
        cur.execute(text, tuple(params) if params else None)
        return Cursor(cur, getattr(cur, "lastrowid", None))

    def insert(self, table: str, cols: dict[str, Any], id_col: str | None = None) -> int | None:
        """INSERT 一行；给了 id_col 就返回新行主键（PostgreSQL 用 RETURNING，其余取 lastrowid）。"""
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        sql = f"INSERT INTO {table} ({names}) VALUES ({marks})"
        if id_col and self.db.engine == "postgresql":
            row = self.execute(sql + f" RETURNING {id_col}", list(cols.values())).fetchone()
            return int(row[0]) if row else None
        cur = self.execute(sql, list(cols.values()))
        return int(cur.lastrowid) if id_col and cur.lastrowid is not None else None

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception:  # noqa: BLE001  关闭失败不影响调用方结果
            pass

    def __enter__(self) -> Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Database:
    """按 Settings 选引擎。sqlite_path 可覆盖 Settings.db_path（旧调用方传的是库文件路径）。"""

    def __init__(self, settings: Settings, sqlite_path: Path | str | None = None) -> None:
        self.settings = settings
        self.engine = settings.db_engine
        self.sqlite_path = Path(sqlite_path) if sqlite_path is not None else Path(settings.db_path)
        self._ready = False
        self._driver: Any = None
        if self.engine == "mysql":
            try:
                import pymysql  # noqa: PLC0415
            except ImportError as exc:  # pragma: no cover - 依赖缺失
                raise DbError("OPSAGENT_DB_ENGINE=mysql 需要 PyMySQL：uv sync --extra mysql") from exc
            self._driver = pymysql
            self.errors: tuple[type[BaseException], ...] = (pymysql.err.Error,)
            self.integrity_errors: tuple[type[BaseException], ...] = (pymysql.err.IntegrityError,)
        elif self.engine == "postgresql":
            try:
                import psycopg  # noqa: PLC0415
            except ImportError as exc:  # pragma: no cover
                raise DbError("OPSAGENT_DB_ENGINE=postgresql 需要 psycopg：uv sync --extra postgresql") from exc
            self._driver = psycopg
            self.errors = (psycopg.Error,)
            self.integrity_errors = (psycopg.errors.IntegrityError,)
        else:
            self.errors = (sqlite3.Error,)
            self.integrity_errors = (sqlite3.IntegrityError,)
        self.errors = self.errors + (DbError,)

    # ----- 工厂 -----

    @classmethod
    def resolve(cls, target: Database | Settings | Path | str, settings: Settings | None = None) -> Database:
        """兼容旧调用：传 Database 原样返回；传 Settings 按配置；传路径视为 SQLite 库文件。"""
        if isinstance(target, Database):
            return target
        if isinstance(target, Settings):
            return cls(target)
        from opsagent.config import load_settings  # noqa: PLC0415

        base = settings or load_settings({})
        if base.db_engine != "sqlite":
            from dataclasses import replace  # noqa: PLC0415

            base = replace(base, db_engine="sqlite")
        return cls(base, Path(target))

    @property
    def label(self) -> str:
        if self.engine == "sqlite":
            return f"sqlite:{self.sqlite_path}"
        s = self.settings
        return f"{self.engine}://{s.db_user}@{s.db_host}:{s.db_port or DEFAULT_PORTS[self.engine]}/{s.db_name}"

    # ----- 方言 -----

    def translate(self, sql: str, has_params: bool) -> str:
        if self.engine == "sqlite":
            return sql
        if has_params:
            sql = sql.replace("%", "%%")
        return sql.replace("?", "%s") if has_params else sql

    def ts_order(self, col: str) -> str:
        """按时刻排序的表达式。本库所有时间都是固定宽度的 UTC 毫秒文本，MySQL / PostgreSQL 直接按文本排即可。"""
        return f"julianday({col})" if self.engine == "sqlite" else col

    def json_text(self, col: str, key: str) -> str:
        """取 JSON 文本列里顶层键的文本值（JSON null 与缺键都得 SQL NULL）。"""
        if self.engine == "sqlite":
            return f"json_extract({col}, '$.{key}')"
        if self.engine == "mysql":
            return f"JSON_UNQUOTE(NULLIF(JSON_EXTRACT({col}, '$.{key}'), CAST('null' AS JSON)))"
        return f"(({col})::json ->> '{key}')"

    # ----- 连接 -----

    def exists(self) -> bool:
        """库是否存在。SQLite 看文件；MySQL / PostgreSQL 由服务端管理，视为存在（表不在时读接口返回空）。"""
        return self.sqlite_path.exists() if self.engine == "sqlite" else True

    def connect(self, readonly: bool = False) -> Conn:
        if self.engine == "sqlite":
            if readonly:
                raw = sqlite3.connect(f"file:{self.sqlite_path.as_posix()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_S)
            else:
                self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
                raw = sqlite3.connect(self.sqlite_path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)
            raw.execute("PRAGMA foreign_keys = ON")
            return Conn(self, raw)
        s = self.settings
        port = s.db_port or DEFAULT_PORTS[self.engine]
        try:
            if self.engine == "mysql":
                raw = self._driver.connect(host=s.db_host, port=port, user=s.db_user, password=s.db_password, database=s.db_name,
                                           charset="utf8mb4", autocommit=True, connect_timeout=int(_BUSY_TIMEOUT_S),
                                           init_command="SET time_zone = '+00:00', "
                                                        "sql_mode = 'STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION,ONLY_FULL_GROUP_BY'")
            else:
                raw = self._driver.connect(host=s.db_host, port=port, user=s.db_user, password=s.db_password, dbname=s.db_name,
                                           autocommit=True, connect_timeout=int(_BUSY_TIMEOUT_S),
                                           options="-c TimeZone=UTC -c client_encoding=UTF8")
        except self.errors[0] as exc:
            # 驱动的异常文本不含密码，但这里仍只给引擎、地址与错误类型，避免把连接串带进日志
            raise DbError(f"连接 {self.label} 失败：{type(exc).__name__}: {str(exc)[:200]}") from exc
        return Conn(self, raw)

    def open(self) -> Conn:
        """写连接：首次调用时建表（幂等）。"""
        if not self._ready:
            conn = self.connect()
            try:
                self.migrate(conn)
            finally:
                conn.close()
            self._ready = True
        return self.connect()

    def open_ro(self) -> Conn | None:
        """读连接：库不存在（SQLite 文件没建）返回 None；连不上也返回 None（读接口按空态处理）。"""
        if not self.exists():
            return None
        try:
            return self.connect(readonly=True)
        except self.errors:
            return None

    @contextmanager
    def write_tx(self, conn: Conn) -> Iterator[Conn]:
        """写事务：整库写入串行（同二期 SQLite 的 BEGIN IMMEDIATE 口径），异常回滚。"""
        if self.engine == "sqlite":
            conn.execute("BEGIN IMMEDIATE")
        elif self.engine == "mysql":
            got = conn.execute("SELECT GET_LOCK(?, ?)", (_LOCK_NAME, int(_BUSY_TIMEOUT_S))).fetchone()
            if not got or got[0] != 1:
                raise DbError(f"等待写锁超时（{int(_BUSY_TIMEOUT_S)} 秒）")
            conn.execute("START TRANSACTION")
        else:
            conn.execute("BEGIN")
            conn.execute("SELECT pg_advisory_xact_lock(?)", (_PG_LOCK_KEY,))
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except self.errors:
                pass
            raise
        finally:
            if self.engine == "mysql":
                try:
                    conn.execute("SELECT RELEASE_LOCK(?)", (_LOCK_NAME,))
                except self.errors:
                    pass

    # ----- 建表与迁移 -----

    def schema_sql(self) -> str:
        return (self.settings.home / SCHEMA_FILES[self.engine]).read_text(encoding="utf-8")

    def statements(self) -> list[str]:
        """MySQL / PostgreSQL DDL 按分隔行切成语句（去掉只有注释的片段）。"""
        out = []
        for chunk in _STMT_SPLIT.split(self.schema_sql()):
            body = "\n".join(ln for ln in chunk.splitlines() if not ln.strip().startswith("--")).strip()
            if body:
                # 单条发送时去掉末尾分号（MySQL 单语句协议不收尾随分号；PostgreSQL 无所谓）
                out.append(body[:-1].rstrip() if body.endswith(";") else body)
        return out

    def tables(self, conn: Conn) -> set[str]:
        if self.engine == "sqlite":
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
        elif self.engine == "mysql":
            rows = conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()").fetchall()
        else:
            rows = conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()").fetchall()
        return {str(r[0]).lower() for r in rows}

    def migrate(self, conn: Conn) -> bool:
        """建表（幂等）。返回本次是否真的执行了 DDL。"""
        if self.engine == "sqlite":
            conn.raw.executescript(self.schema_sql())
            return True
        if {"incidents", "audit_log", "v_incident_ledger"} <= self.tables(conn):
            return False
        for stmt in self.statements():
            conn.execute(stmt)
        return True


def database(settings: Settings) -> Database:
    return Database(settings)
