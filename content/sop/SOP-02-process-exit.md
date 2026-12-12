---
doc_id: SOP-02
title: 《服务进程异常退出》处理 SOP
version: 1.0
updated: 2026-12-15
fault_types: process_killed
auto_fix_allowed: yes
related_scenarios: S02
---

# SOP-02 《服务进程异常退出》处理 SOP

## 适用症状

- 适用节点：hq-app-01（oa-web、expense-api、crm-api）、prod-app-01（saas-api、saas-worker）、ci-01（ci-runner）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 状态表现：`service status` 显示 `exited`，或最近一次退出码不为 0。
- 探针表现：`/health` 返回连接被拒绝（connection refused），而不是超时。
- 日志表现：日志末尾出现 `terminated by signal` 或 `exit code` 字样。
- 不适用：进程仍在运行但不响应，走 SOP-03；进程反复启动又退出，属于启动失败，按第 5 步转人工。

## 排查步骤

1. 确认进程确实退出。执行 `nodectl --node prod-app-01 service status --name saas-api`。`state=exited` 才继续。
2. 区分退出原因。执行 `nodectl --node prod-app-01 service show --name saas-api --last-exit`。信号 `SIGKILL` 或 `SIGTERM` 说明进程被外部终止；若同时有内存告警，多为 OOM，转 SOP-05。退出码 1 或 2 说明进程自己异常退出，查启动日志。
3. 排除人为停止。执行 `nodectl --node prod-app-01 logs query --keyword "stop requested" --window 2h`。有停止记录的，属于维护操作，不自动拉起，转人工核对操作人。
4. 排除配置与端口问题。执行 `nodectl --node prod-app-01 config get service.saas-api.port` 与 `nodectl --node prod-app-01 net listeners --port 8443`。端口被其他进程占用的，转 SOP-06。
5. 排除反复崩溃。执行 `nodectl --node prod-app-01 logs query --keyword "service started" --window 5m`。5 分钟内启动 3 次及以上的，判定为崩溃循环，停止自动拉起，转人工（SOP-14）。
6. 根因判定。无停止记录、退出原因为外部信号且无 OOM 迹象、端口与配置正常、无崩溃循环，四条同时成立，判定为服务进程被终止，可自动拉起。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | 执行前记录第 1 步 `service status` 的输出 | 留存 `state=exited` 作为执行前快照 |
| 1 | `nodectl --node prod-app-01 service start --name saas-api` | 进程启动，`service status` 显示 `running` |
| 2 | `nodectl --node prod-app-01 probe http --path /health --service saas-api --timeout 5s` | 返回 HTTP 200，只读验证，不产生回滚需求 |

步骤 2 为只读探针，只用于验收，不改动系统。

## 风险提示

- 拉起进程会重新加载配置，若配置在故障前已被改动，启动后行为可能与故障前不同，执行后须复核 SOP-07。
- 只允许对 `service start` 使用，禁止直接对宿主执行 `kill -9` 或 `proc kill`。强杀会跳过收尾，留下残留的临时文件与锁。
- 若 `service start` 返回 `port in use`，停止本步，转 SOP-06。
- 同一服务 10 分钟内被自动拉起超过 2 次，立即停止，转人工。
- saas-api 是产品线对外生产实例，本篇所有动作都需要审批通过后执行。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node prod-app-01 service stop --name saas-api --mode graceful` | 服务停止，`state=exited`，与执行前快照一致 |

步骤 0 与步骤 2 不改动系统，不需要回滚。回滚后 `/health` 仍会连接被拒绝，这是预期结果，故障本身未消失，但系统状态与快照一致。若需要再次拉起，必须重新走审批流程。
