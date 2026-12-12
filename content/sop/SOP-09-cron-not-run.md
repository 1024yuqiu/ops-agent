---
doc_id: SOP-09
title: 《定时任务未执行》排查 SOP
version: 1.0
updated: 2026-12-15
fault_types: cron_disabled
auto_fix_allowed: yes
related_scenarios: S07
---

# SOP-09 《定时任务未执行》排查 SOP

## 适用症状

- 适用节点：prod-app-01（夜间备份调度 nightly-backup、报表任务 saas-report）、hq-app-01（OA 数据同步 oa-sync）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 调度表现：任务的计划执行时刻已过，`cron list` 中 `last_run` 比上一个周期早超过 2 个周期。
- 日志表现：调度日志中没有该任务的执行记录，也没有失败记录。
- 不适用：任务已执行但失败，走 SOP-12 或对应业务排查；调度器进程本身退出，走 SOP-02。

## 排查步骤

1. 确认任务确实漏跑。执行 `nodectl --node prod-app-01 cron list --job nightly-backup`。记录 `enabled`、`last_run`、`next_run`。`last_run` 早于上一个计划时刻超过 2 个周期，才确认漏跑。
2. 核对启用开关。执行 `nodectl --node prod-app-01 config get scheduler.jobs.nightly-backup.enabled`。返回 `false` 是根因候选。返回 `true` 继续第 3 步。
3. 检查调度器。执行 `nodectl --node prod-app-01 service status --name scheduler`。state 不是 `running` 时，问题在调度器进程，转 SOP-02，本篇不处理。
4. 查跳过记录。执行 `nodectl --node prod-app-01 logs query --keyword "skipped job nightly-backup" --window 26h`。`enabled=true` 却有跳过记录，说明调度器内部跳过，转 SOP-14。
5. 排除人工停用。执行 `nodectl --node prod-app-01 logs query --keyword "cron disable" --window 72h`。有人工停用记录的，属于维护操作，不自动启用，转 SOP-14，由人核对停用原因。
6. 根因判定。第 2 步为 `false`，第 3 步调度器 running，第 4 步无跳过记录，第 5 步无人工停用记录，判定为计划任务被误停用，导致本周期未执行。缺任何一条，不走自动处置。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node prod-app-01 cron show --job nightly-backup` | 返回任务定义（schedule、command、enabled），记录为快照 SNAP_CRON |
| 1 | `nodectl --node prod-app-01 config set scheduler.jobs.nightly-backup.enabled true` | 配置读回值为 `true` |
| 2 | `nodectl --node prod-app-01 cron run --job nightly-backup --dry-run` | 试运行通过，输出 `would run`，不产生备份文件 |
| 3 | `nodectl --node prod-app-01 cron list --job nightly-backup` | `enabled=true`，`next_run` 为下一个计划时刻，验收通过 |

步骤 0 只读。步骤 2 只做试运行，不补跑漏掉的周期。需要补跑时由值班人员确认业务窗口后手动执行，本篇不自动补跑。

## 风险提示

- 启用任务后，下一个计划时刻会真正执行备份。备份占用的 I/O 与磁盘空间，由 SOP-12 的排查路径覆盖。
- 同一周期只允许执行一次。若 `last_run` 已更新为本周期，立即停止，不再重复执行。
- 第 2 步读回值不是 `true`，视为配置写入异常，立即停止并回滚。
- 试运行失败时，不得改用正式执行代替试运行。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node prod-app-01 config set scheduler.jobs.nightly-backup.enabled false` | 快照中的原值 `false` |
| 2 | 步骤 1 | `nodectl --node prod-app-01 cron list --job nightly-backup` | 确认 `enabled=false`，与 SNAP_CRON 一致 |

回滚后任务再次不执行，属于预期结果。按 SOP-14 转人工，附上第 1 步至第 5 步的输出。SNAP_CRON 快照保留，不回滚。
