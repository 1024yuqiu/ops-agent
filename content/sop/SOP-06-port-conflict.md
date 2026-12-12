---
doc_id: SOP-06
title: 《端口占用冲突》处理 SOP
version: 1.0
updated: 2026-12-15
fault_types: config_error
auto_fix_allowed: partial
related_scenarios: S03
---

# SOP-06 《端口占用冲突》处理 SOP

## 适用症状

- 适用节点：hq-app-01（oa-web 监听 8080）、prod-app-01（saas-api 监听 8443）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 日志表现：服务启动报 `Address already in use` 或 `bind: EADDRINUSE`。
- 状态表现：`service status` 显示 `exited`，或 `running` 但探针连接到的是别的进程。
- 配置表现：`config get` 返回的端口与设计文档不一致。
- 不适用：端口未被占用、只是服务没起来的，走 SOP-02。

## 排查步骤

1. 确认端口被谁占用。执行 `nodectl --node hq-app-01 net listeners --port 8080`，记录占用进程的 pid 与所属服务名。
2. 核对配置端口。执行 `nodectl --node hq-app-01 config get service.oa-web.port`。与设计值 8080 不一致的，说明端口配置被改动，对应场景 S03，属于配置错误。
3. 判断占用者身份。占用者是本节点登记的其他服务，属于端口分配冲突；占用者是未登记进程，属于外部占用。
4. 核对变更记录。执行 `nodectl --node hq-app-01 logs query --keyword "config set service.oa-web.port" --window 24h`，确认改动时间与操作记录。
5. 根因判定。配置端口与设计值不一致、且占用者不是 oa-web 自身，判定为配置改错导致的端口冲突，可按本篇自动修复。占用者为未登记进程时，不自动处理，转人工。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-app-01 config snapshot --keys service.oa-web.port` | 返回 snapshot_id，记录改错后的原值（如 `8090`） |
| 1 | `nodectl --node hq-app-01 config set service.oa-web.port 8080` | 配置恢复为设计值 8080 |
| 2 | `nodectl --node hq-app-01 service restart --name oa-web --mode graceful` | oa-web 按新配置重新监听 8080 |
| 3 | `nodectl --node hq-app-01 net listeners --port 8080` | 8080 仅由 oa-web 监听，验收通过 |

步骤 0 为只读快照，步骤 1 到 3 按顺序执行。第 3 步的占用者若不是 oa-web，立即停止，转人工。

## 风险提示

- 改端口会影响依赖该端口的上游调用方，OA 协同的访问入口需要同时确认。
- 优雅重启 oa-web 会等待在途请求结束，最长约 60 秒，期间 OA 页面不可用。
- 禁止使用 `proc kill` 结束占用端口的未登记进程，外部占用需要人工确认归属。
- 若 8080 被另一个登记服务占用，不要改动它的端口，改动会影响其他服务，转人工协调。
- 若 `service restart` 失败，可能是 oa-web 启动时找不到端口，应先执行回滚，再转人工。

## 回滚方法

回滚按顺序执行。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node hq-app-01 config set service.oa-web.port 8090` | 端口配置恢复为快照值（改错后的值） |
| 2 | 步骤 2 | `nodectl --node hq-app-01 service restart --name oa-web --mode graceful` | oa-web 按快照配置重新监听 |

回滚后 oa-web 会重新使用改错的端口，8080 上的冲突可能再次出现，这是预期结果。故障仍在，但系统状态与快照一致，需转人工复核。步骤 0 的快照保留，不回滚。
