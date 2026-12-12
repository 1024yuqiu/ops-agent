---
doc_id: SOP-08
title: 《服务启动失败》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: process_killed, config_error
auto_fix_allowed: partial
related_scenarios: S02, S03
---

# SOP-08 《服务启动失败》处置 SOP

## 适用症状

- 适用节点：hq-app-01（OA 协同、CRM）、prod-app-01（SaaS 平台）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 状态表现：`service status` 的 state 为 `failed` 或 `stopped`，且 `started_at` 为空，服务从未进入 running。
- 日志表现：启动日志出现 `pidfile exists`、`address already in use` 或 `config parse error`。
- 不适用：服务曾经进入 running 之后才退出，走 SOP-02；服务已 running 但不响应，走 SOP-03。

## 排查步骤

1. 确认启动未成功。执行 `nodectl --node hq-app-01 service status --name oa-web`。state 为 `failed` 或 `stopped`，且 `started_at` 为空，才进入本篇。
2. 读取最近一次启动的失败信息。执行 `nodectl --node hq-app-01 service show --name oa-web --last-start`。记录退出码与第一条错误行。
3. 按错误行分流：
   - 出现 `pidfile exists`：进入第 4 步。
   - 出现 `address already in use`：端口冲突，转 SOP-06。
   - 出现 `config parse error`：配置不合法，转 SOP-07 做回滚判定。
   - 出现 `no such file` 且指向数据目录：文件缺失属于数据问题，转 SOP-14。
4. 核对 pid 文件指向的进程。执行 `nodectl --node hq-app-01 service pidfile --name oa-web`。返回 `pid_alive=false` 表示该进程号已不存在。返回 `pid_alive=true` 说明另一实例仍在运行，停止本篇，转 SOP-14。
5. 排除反复拉起。执行 `nodectl --node hq-app-01 logs query --keyword "start requested" --window 10m`。10 分钟内出现两次及以上启动请求，说明有人或某个任务在反复拉起，停止自动处置，转 SOP-14。
6. 根因判定。第 3 步分流为 pid 文件类，第 4 步 `pid_alive=false`，第 5 步无反复拉起，三条同时成立，判定为异常退出后遗留陈旧 pid 文件，阻止了启动。缺任何一条，不走自动处置。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-app-01 service pidfile --name oa-web --backup` | 原 pid 文件内容被备份，返回 snapshot_id，只读备份，执行前必做 |
| 1 | `nodectl --node hq-app-01 service pidfile --name oa-web --clear` | 陈旧 pid 文件被移除，pidfile 状态变为 `absent` |
| 2 | `nodectl --node hq-app-01 service start --name oa-web` | 服务启动，`service status` 显示 `running` |
| 3 | `nodectl --node hq-app-01 probe http --path /health --service oa-web --timeout 5s` | 返回 HTTP 200，验收通过 |

步骤 0 不改动系统。步骤 1 至 3 按顺序执行，第 1 步之前必须确认第 4 步的 `pid_alive=false` 仍然成立。

## 风险提示

- pid 文件只允许在 `pid_alive=false` 时清除。第 4 步结果不确定时，不清除。
- 清除后启动仍失败，立即停止，不循环重试。同一服务只允许一次自动启动。
- `service start` 超过 60 秒未返回，视为启动挂起，停止后按回滚方法退回。
- 数据目录或证书文件缺失时，不要自行创建空文件顶替，空文件会掩盖数据问题。
- 只有第 3 步分流为 pid 文件类时才走本篇的自动处置。其他分流一律转人工，不得套用本篇步骤。

## 回滚方法

回滚按步骤逆序执行。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 2 | `nodectl --node hq-app-01 service stop --name oa-web --mode graceful` | 服务停止，state 为 `stopped` |
| 2 | 步骤 1 | `nodectl --node hq-app-01 service pidfile --name oa-web --restore SNAP_PID` | pid 文件恢复为快照内容 |

回滚后服务仍无法启动，属于预期结果。按 SOP-14 转人工，证据包附上启动日志与 pid 文件快照。步骤 0 的快照保留，不回滚。
