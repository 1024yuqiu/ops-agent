"""企业平台接入适配器（三期「备接」档）：Zabbix / 夜莺（告警与资产，企业接口 #3）、CMDB（资产查询，企业接口 #6）。

备接 = 适配器 + 接口契约（contracts/*.json）+ 对 mock 服务的契约测试（scripts/integrations_selfcheck.py）。
默认关闭（OPSAGENT_MONITOR_SOURCE=none、OPSAGENT_CMDB_SOURCE=none），不接任何真实系统；接真系统的步骤见 README。
数据均为虚构，仅做演示用途。
"""
