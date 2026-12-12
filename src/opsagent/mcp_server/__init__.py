"""MCP 工具层：Agent 只经这里调用观测、检索、方案、执行与记录能力，不直连数据层与节点。

- server.py    服务入口（构建 MCPServer、注册工具、选择传输方式）
- registry.py  工具登记表与任务书清单核对
- models.py    统一返回信封 ToolResult 与各工具的输入输出模型
- tools/       13 个工具的实现（一期为接口桩）
"""
