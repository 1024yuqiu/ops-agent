"""ops-agent：服务器运维 Agent 演示作品。

分层（详见 docs/architecture.md）：
- console     演示台（Web 单页）
- agent       Agent 层：巡检/告警接入、诊断 Agent、执行控制器
- mcp_server  MCP 工具层：13 个工具，Agent 只经此层访问数据与执行面
- store       数据层：事故/审计库、SOP 向量索引、指标与日志存储
- nodes       模拟节点层：进程级模拟服务与故障注入器
- safety      执行安全层：命令安全过滤、快照与回滚

全部数据为合成数据，不连接任何真实服务器或监控系统。
"""

__version__ = "0.1.0"
