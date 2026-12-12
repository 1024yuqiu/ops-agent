"""数据层：只被 MCP 工具层、执行安全层与演示台后端访问，Agent 不直连。

- db.py      事故/审计数据库（SQLite），表结构见 schemas/incident_audit.sql
- vector.py  SOP 片段向量索引（一期后续单灌数据，二期接检索）
- 指标与日志：模拟节点写本地文件，二期视需要加轻量时序表
"""
