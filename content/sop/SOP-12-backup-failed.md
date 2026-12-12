---
doc_id: SOP-12
title: 《备份任务失败》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: disk_full, dependency_down
auto_fix_allowed: partial
related_scenarios: S01, S07
---

# SOP-12 《备份任务失败》处置 SOP

## 适用症状

- 适用节点：hq-db-01（数据库逻辑备份 db-nightly）、prod-app-01（SaaS 数据备份 nightly-backup）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 备份表现：`backup status` 的 `last_result` 为 `failed`，且最近一次成功备份已超过 26 小时。
- 日志表现：备份日志出现 `ENOSPC`、`connection reset`、`checksum mismatch` 或 `auth failed` 中的一种。
- 不适用：备份根本没有执行（无执行记录），走 SOP-09。

## 排查步骤

1. 确认备份失败。执行 `nodectl --node hq-db-01 backup status --job db-nightly --last 3`。记录最近三次的结果。连续失败不少于 2 次才进入排查。
2. 找到第一条错误。执行 `nodectl --node hq-db-01 backup logs --job db-nightly --run last --first-error`。取第一条 ERROR 行，后续行多为连锁报错，不作为根因依据。
3. 按错误码分流：
   - `ENOSPC`：进入第 4 步。
   - `connection reset` 或 `timeout`：进入第 5 步。
   - `checksum mismatch` 或 `auth failed`：数据或凭据问题，直接转 SOP-14。
4. 核对备份卷空间。执行 `nodectl --node hq-db-01 metrics query disk_used_pct --volume backup --window 30m`。不低于 90% 时，备份卷确实已满。备份保留策略由人决定，本篇不删除任何备份，直接转 SOP-14。低于 90% 时，`ENOSPC` 与空间无关，转 SOP-14 核对配额。
5. 判断是否为瞬时故障。执行 `nodectl --node hq-db-01 probe port_open --target backup-store:9000 --timeout 3s`。端口当前可达，且第 4 步的备份卷使用率低于 80%，判定为瞬时网络中断，允许自动重跑一次。端口不可达时，属于依赖宕机，转 SOP-14。
6. 根因判定。第 3 步为连接类，第 5 步端口当前可达，备份卷低于 80%，判定为瞬时网络中断导致备份失败，可自动重跑一次。任一条件不满足，不自动重跑。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-db-01 backup snapshot --job db-nightly` | 记录最近一次成功备份的 run_id（SNAP_BK），只读 |
| 1 | `nodectl --node hq-db-01 backup run --job db-nightly --retry-once --target pending` | 备份输出写入 pending 区，不覆盖已成功的备份，`last_result` 为 `ok` 或 `failed` |
| 2 | `nodectl --node hq-db-01 backup verify --job db-nightly --run last` | 校验和通过，返回 `verified` |

`--target pending` 保证重跑产物不覆盖正式备份。校验通过后由值班人员决定是否转正，本篇不做转正操作。

## 风险提示

- 重跑会占用数据库读取资源与备份卷 I/O，只在业务低峰执行。
- 只允许重跑一次。第二次失败直接转人工，不得连续重试。
- 备份卷空间不足时不清理任何文件，包括旧备份与 pending 区文件。
- `backup verify` 失败时，pending 区产物不可用，立即执行回滚。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node hq-db-01 backup quarantine --run <pending_run_id>` | 失败或不完整的 pending 产物移入隔离区，不删除 |
| 2 | 步骤 1 | `nodectl --node hq-db-01 backup status --job db-nightly --last 1` | 最新有效备份仍为 SNAP_BK，状态与执行前一致 |

回滚后备份仍未成功，按 SOP-14 转人工，附上第 1 步至第 5 步的输出与隔离区路径。SNAP_BK 记录保留，不回滚。
