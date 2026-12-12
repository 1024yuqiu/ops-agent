"""服务层：MCP 工具背后的业务逻辑。

工具函数（opsagent.mcp_server.tools）只做参数声明与转发，真正读节点、拼返回结构都在这里，
这样不起 MCP 服务也能直接调用和测试。服务层只经 opsagent.nodes 门面访问节点，不碰状态文件。
"""
