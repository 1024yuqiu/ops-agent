"""模拟节点层：4 台节点（hq-app-01、hq-db-01、prod-app-01、ci-01），全部在本机以状态文件形式存在。

- model.py      节点状态模型（服务、卷、证书、配置、指标序列、日志）与状态写入方法
- baseline.py   四台节点的健康基线（屿杉科技虚构设定集）
- store.py      状态文件存储：var/nodes/<node_id>/state.json，原子写、跨进程加锁、重启可恢复
- series.py     指标序列的采样与汇总
- probe.py      健康探针：服务状态 + 指标阈值 → healthy / degraded / down 与原因
- simulator.py  只读门面：探针、指标、日志、配置（MCP 观测类工具经服务层调用）
- injector.py   故障注入器（后续单）：按场景定义改节点状态，注入记录即标准答案
- nodectl       节点命令行（计划）：执行安全层只通过它作用到节点

不连接任何真实服务器；磁盘容量、进程、端口都是状态文件里的模拟值。
"""
