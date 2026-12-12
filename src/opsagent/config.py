"""配置加载：只读环境变量，每项都有默认值。

约定：
- 所有变量以 OPSAGENT_ 开头，清单与示例值见仓库根目录 .env.example。
- 本模块不解析 .env 文件（不引第三方依赖）；本地调试用 `uv run --env-file .env ...` 注入。
- 相对路径一律相对于仓库根目录（OPSAGENT_HOME）解析。
- 凭据（OPSAGENT_LLM_API_KEY、通知 Webhook 地址/密钥、SMTP 密码）只从环境变量读，不进 repr、不写日志。
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# src/opsagent/config.py → 仓库根目录
_REPO_ROOT = Path(__file__).resolve().parents[2]

McpTransport = Literal["stdio", "streamable-http"]
_TRANSPORTS: tuple[str, ...] = ("stdio", "streamable-http")
_LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LOOPBACK_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
METRICS_SOURCES: tuple[str, ...] = ("local", "prometheus")
NOTIFY_CHANNELS: tuple[str, ...] = ("none", "wecom", "dingtalk", "feishu", "smtp")
SMTP_SECURITIES: tuple[str, ...] = ("none", "starttls", "ssl")
DB_ENGINES: tuple[str, ...] = ("sqlite", "mysql", "postgresql")
EXEC_CHANNELS: tuple[str, ...] = ("sim", "ssh")
MONITOR_SOURCES: tuple[str, ...] = ("none", "zabbix", "nightingale")
CMDB_SOURCES: tuple[str, ...] = ("none", "http")


class ConfigError(ValueError):
    """环境变量取值非法。"""


@dataclass(frozen=True)
class Settings:
    """运行配置。字段与环境变量一一对应，见 load_settings()。"""

    home: Path
    data_dir: Path
    db_path: Path
    sop_dir: Path
    scenario_dir: Path
    log_level: str
    mcp_transport: McpTransport
    mcp_host: str
    mcp_port: int
    web_host: str
    web_port: int
    node_count: int
    approval_timeout_s: int
    max_tokens_per_incident: int
    llm_provider: str
    llm_model: str
    llm_base_url: str
    llm_api_key: str = field(repr=False)
    # 二期第 1 单：巡检与告警接入（有默认值，放最后，不影响既有按名构造 Settings 的代码）
    patrol_interval_s: int = 60
    alert_dedup_window_s: int = 1800
    webhook_token: str = field(default="", repr=False)
    # 二期第 4 单：指标数据源（local 本地模拟节点 / prometheus）与通知出口
    metrics_source: str = "local"
    prometheus_url: str = "http://127.0.0.1:9090"
    prometheus_timeout_s: int = 5
    exporter_host: str = "127.0.0.1"
    exporter_port: int = 9108
    notify_channel: str = "none"  # none / wecom / dingtalk / feishu / smtp
    notify_webhook_url: str = field(default="", repr=False)  # 机器人 Webhook 地址（含 key/token，不进 repr）
    notify_secret: str = field(default="", repr=False)  # 钉钉/飞书加签密钥
    notify_keyword: str = ""  # 钉钉/飞书「自定义关键词」安全设置；非空时消息正文必含该词
    notify_timeout_s: int = 5
    smtp_host: str = ""
    smtp_port: int = 25
    smtp_security: str = "none"  # none / starttls / ssl
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    smtp_from: str = ""
    smtp_to: tuple[str, ...] = ()
    # 三期：事故/审计库引擎（企业接口 #1）。sqlite 用 db_path；mysql / postgresql 用下面的连接参数
    db_engine: str = "sqlite"
    db_host: str = "127.0.0.1"
    db_port: int = 0  # 0 = 引擎默认端口（MySQL 3306 / PostgreSQL 5432）
    db_name: str = "opsagent"
    db_user: str = ""
    db_password: str = field(default="", repr=False)
    # 三期：执行通道（企业接口 #7）。sim = 本机模拟节点（进程内 nodectl）；ssh = 经 SSH 到 ssh_host 执行 nodectl
    exec_channel: str = "sim"
    ssh_host: str = "127.0.0.1"
    ssh_port: int = 22
    ssh_user: str = "opsagent"
    ssh_key_path: str = field(default="", repr=False)  # 私钥文件路径（不进 repr；私钥内容不进仓库、不进环境变量）
    ssh_known_hosts: str = ""  # 主机指纹文件；ssh 通道强制核对主机指纹，不自动信任
    ssh_timeout_s: int = 10
    ssh_nodectl: str = "nodectl"  # 远端 nodectl 可执行入口
    # 三期：告警/资产（企业接口 #3）与 CMDB（企业接口 #6）备接适配器；none = 不接
    monitor_source: str = "none"  # none / zabbix / nightingale
    monitor_url: str = ""
    monitor_token: str = field(default="", repr=False)
    monitor_timeout_s: int = 5
    cmdb_source: str = "none"  # none / http
    cmdb_url: str = ""
    cmdb_token: str = field(default="", repr=False)
    cmdb_timeout_s: int = 5

    @property
    def llm_configured(self) -> bool:
        """是否已配置模型调用（一期不调用模型，二期起需要）。"""
        return self.llm_provider != "none" and bool(self.llm_api_key)


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name, "").strip()
    return value if value else default


def _get_int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = _get(env, name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数，当前为 {raw!r}") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{name} 必须在 {lo}–{hi} 之间，当前为 {value}")
    return value


def _get_choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    value = _get(env, name, default)
    if value not in choices:
        raise ConfigError(f"{name} 只能取 {'/'.join(choices)}，当前为 {value!r}")
    return value


def _get_path(env: Mapping[str, str], name: str, default: Path, base: Path) -> Path:
    raw = env.get(name, "").strip()
    path = Path(raw) if raw else default
    return path if path.is_absolute() else (base / path).resolve()


def _check_integrations(s: Settings) -> None:
    """已选中的通道/数据源必须配齐；没选中的不检查。"""
    if s.metrics_source == "prometheus" and not s.prometheus_url.startswith(("http://", "https://")):
        raise ConfigError(f"OPSAGENT_PROMETHEUS_URL 必须以 http:// 或 https:// 开头，当前为 {s.prometheus_url!r}")
    if s.notify_channel in ("wecom", "dingtalk", "feishu"):
        if not s.notify_webhook_url.startswith(("http://", "https://")):
            raise ConfigError(f"OPSAGENT_NOTIFY_CHANNEL={s.notify_channel} 时 OPSAGENT_NOTIFY_WEBHOOK_URL 必填，且以 http(s):// 开头")
    elif s.notify_channel == "smtp":
        if not (s.smtp_host and s.smtp_from and s.smtp_to):
            raise ConfigError("OPSAGENT_NOTIFY_CHANNEL=smtp 时 OPSAGENT_SMTP_HOST / OPSAGENT_SMTP_FROM / OPSAGENT_SMTP_TO 必填")
    if s.db_engine != "sqlite" and not (s.db_host and s.db_name and s.db_user):
        raise ConfigError(f"OPSAGENT_DB_ENGINE={s.db_engine} 时 OPSAGENT_DB_HOST / OPSAGENT_DB_NAME / OPSAGENT_DB_USER 必填")
    if s.exec_channel == "ssh":
        if not (s.ssh_host and s.ssh_user and s.ssh_key_path and s.ssh_known_hosts):
            raise ConfigError("OPSAGENT_EXEC_CHANNEL=ssh 时 OPSAGENT_SSH_HOST / OPSAGENT_SSH_USER / OPSAGENT_SSH_KEY_PATH / "
                              "OPSAGENT_SSH_KNOWN_HOSTS 必填（只用密钥登录，主机指纹必须预先登记）")
    for name, source, url in (("OPSAGENT_MONITOR_URL", s.monitor_source, s.monitor_url), ("OPSAGENT_CMDB_URL", s.cmdb_source, s.cmdb_url)):
        if source != "none" and not url.startswith(("http://", "https://")):
            raise ConfigError(f"{name} 必须以 http:// 或 https:// 开头（当前数据源 {source}）")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """从环境变量读取配置；env 为空时读 os.environ（测试可传入字典）。"""
    env = os.environ if env is None else env

    home = _get_path(env, "OPSAGENT_HOME", _REPO_ROOT, _REPO_ROOT)
    data_dir = _get_path(env, "OPSAGENT_DATA_DIR", Path("var"), home)

    settings = Settings(
        home=home,
        data_dir=data_dir,
        db_path=_get_path(env, "OPSAGENT_DB_PATH", data_dir / "ops-agent.db", home),
        sop_dir=_get_path(env, "OPSAGENT_SOP_DIR", Path("content/sop"), home),
        scenario_dir=_get_path(env, "OPSAGENT_SCENARIO_DIR", Path("content/scenarios"), home),
        log_level=_get_choice(env, "OPSAGENT_LOG_LEVEL", "INFO", _LOG_LEVELS),
        mcp_transport=_get_choice(env, "OPSAGENT_MCP_TRANSPORT", "stdio", _TRANSPORTS),  # type: ignore[arg-type]
        mcp_host=_get(env, "OPSAGENT_MCP_HOST", "127.0.0.1"),
        mcp_port=_get_int(env, "OPSAGENT_MCP_PORT", 8765, 1, 65535),
        web_host=_get(env, "OPSAGENT_WEB_HOST", "127.0.0.1"),
        web_port=_get_int(env, "OPSAGENT_WEB_PORT", 8780, 1, 65535),
        node_count=_get_int(env, "OPSAGENT_NODE_COUNT", 4, 3, 4),
        approval_timeout_s=_get_int(env, "OPSAGENT_APPROVAL_TIMEOUT_S", 600, 30, 86400),
        max_tokens_per_incident=_get_int(env, "OPSAGENT_MAX_TOKENS_PER_INCIDENT", 200_000, 1_000, 10_000_000),
        llm_provider=_get(env, "OPSAGENT_LLM_PROVIDER", "none"),
        llm_model=_get(env, "OPSAGENT_LLM_MODEL", ""),
        llm_base_url=_get(env, "OPSAGENT_LLM_BASE_URL", ""),
        llm_api_key=env.get("OPSAGENT_LLM_API_KEY", "").strip(),
        patrol_interval_s=_get_int(env, "OPSAGENT_PATROL_INTERVAL_S", 60, 1, 86400),
        alert_dedup_window_s=_get_int(env, "OPSAGENT_ALERT_DEDUP_WINDOW_S", 1800, 1, 604800),
        webhook_token=env.get("OPSAGENT_WEBHOOK_TOKEN", "").strip(),
        metrics_source=_get_choice(env, "OPSAGENT_METRICS_SOURCE", "local", METRICS_SOURCES),
        prometheus_url=_get(env, "OPSAGENT_PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/"),
        prometheus_timeout_s=_get_int(env, "OPSAGENT_PROMETHEUS_TIMEOUT_S", 5, 1, 120),
        exporter_host=_get(env, "OPSAGENT_EXPORTER_HOST", "127.0.0.1"),
        exporter_port=_get_int(env, "OPSAGENT_EXPORTER_PORT", 9108, 1, 65535),
        notify_channel=_get_choice(env, "OPSAGENT_NOTIFY_CHANNEL", "none", NOTIFY_CHANNELS),
        notify_webhook_url=env.get("OPSAGENT_NOTIFY_WEBHOOK_URL", "").strip(),
        notify_secret=env.get("OPSAGENT_NOTIFY_SECRET", "").strip(),
        notify_keyword=env.get("OPSAGENT_NOTIFY_KEYWORD", "").strip(),
        notify_timeout_s=_get_int(env, "OPSAGENT_NOTIFY_TIMEOUT_S", 5, 1, 30),
        smtp_host=env.get("OPSAGENT_SMTP_HOST", "").strip(),
        smtp_port=_get_int(env, "OPSAGENT_SMTP_PORT", 25, 1, 65535),
        smtp_security=_get_choice(env, "OPSAGENT_SMTP_SECURITY", "none", SMTP_SECURITIES),
        smtp_user=env.get("OPSAGENT_SMTP_USER", "").strip(),
        smtp_password=env.get("OPSAGENT_SMTP_PASSWORD", ""),
        smtp_from=env.get("OPSAGENT_SMTP_FROM", "").strip(),
        smtp_to=tuple(a.strip() for a in env.get("OPSAGENT_SMTP_TO", "").split(",") if a.strip()),
        db_engine=_get_choice(env, "OPSAGENT_DB_ENGINE", "sqlite", DB_ENGINES),
        db_host=_get(env, "OPSAGENT_DB_HOST", "127.0.0.1"),
        db_port=_get_int(env, "OPSAGENT_DB_PORT", 0, 0, 65535),
        db_name=_get(env, "OPSAGENT_DB_NAME", "opsagent"),
        db_user=env.get("OPSAGENT_DB_USER", "").strip(),
        db_password=env.get("OPSAGENT_DB_PASSWORD", ""),
        exec_channel=_get_choice(env, "OPSAGENT_EXEC_CHANNEL", "sim", EXEC_CHANNELS),
        ssh_host=_get(env, "OPSAGENT_SSH_HOST", "127.0.0.1"),
        ssh_port=_get_int(env, "OPSAGENT_SSH_PORT", 22, 1, 65535),
        ssh_user=_get(env, "OPSAGENT_SSH_USER", "opsagent"),
        ssh_key_path=str(_get_path(env, "OPSAGENT_SSH_KEY_PATH", Path(""), home)) if env.get("OPSAGENT_SSH_KEY_PATH", "").strip() else "",
        ssh_known_hosts=str(_get_path(env, "OPSAGENT_SSH_KNOWN_HOSTS", Path(""), home)) if env.get("OPSAGENT_SSH_KNOWN_HOSTS", "").strip() else "",
        ssh_timeout_s=_get_int(env, "OPSAGENT_SSH_TIMEOUT_S", 10, 1, 120),
        ssh_nodectl=_get(env, "OPSAGENT_SSH_NODECTL", "nodectl"),
        monitor_source=_get_choice(env, "OPSAGENT_MONITOR_SOURCE", "none", MONITOR_SOURCES),
        monitor_url=_get(env, "OPSAGENT_MONITOR_URL", "").rstrip("/"),
        monitor_token=env.get("OPSAGENT_MONITOR_TOKEN", "").strip(),
        monitor_timeout_s=_get_int(env, "OPSAGENT_MONITOR_TIMEOUT_S", 5, 1, 60),
        cmdb_source=_get_choice(env, "OPSAGENT_CMDB_SOURCE", "none", CMDB_SOURCES),
        cmdb_url=_get(env, "OPSAGENT_CMDB_URL", "").rstrip("/"),
        cmdb_token=env.get("OPSAGENT_CMDB_TOKEN", "").strip(),
        cmdb_timeout_s=_get_int(env, "OPSAGENT_CMDB_TIMEOUT_S", 5, 1, 60),
    )
    _check_integrations(settings)
    # MCP 服务没有认证层，执行类工具不能暴露到本机以外：HTTP 传输只许绑回环地址。
    if settings.mcp_transport == "streamable-http" and settings.mcp_host not in _LOOPBACK_HOSTS:
        raise ConfigError(
            f"OPSAGENT_MCP_HOST={settings.mcp_host!r}：MCP 服务无认证，只许绑定 {'/'.join(_LOOPBACK_HOSTS)}；"
            "外部访问走 SSH 隧道或带认证的反向代理"
        )
    return settings
