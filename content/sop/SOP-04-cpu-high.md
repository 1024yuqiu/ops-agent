---
doc_id: SOP-04
title: 《CPU 使用率飙高排查》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: none
auto_fix_allowed: partial
related_scenarios: none
---

# SOP-04 《CPU 使用率飙高排查》处置 SOP

## 适用症状

- 适用节点：hq-app-01、prod-app-01、ci-01（CI 构建高峰最常见）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 指标表现：`cpu_pct` ≥ 85% 持续 10 分钟记为告警；≥ 95% 持续 5 分钟记为严重。
- 服务表现：接口响应时间明显变长，但探针仍然返回 200。
- 不适用：CPU 高但进程卡住、几乎不占 CPU 的，属于 SOP-03；CPU 正常但内存飙高的，属于 SOP-05。

## 排查步骤

1. 确认告警持续。执行 `nodectl --node ci-01 metrics query cpu_pct --window 30m`。不满足持续时长的，只记录，不处置。
2. 找出占用最高的进程。执行 `nodectl --node ci-01 proc list --sort cpu --limit 5`，记录 pid、进程名与占用比例。
3. 确认进程归属。对第一名执行 `nodectl --node ci-01 proc show --pid 4721`，看它属于哪个服务或哪个构建任务。查不到归属的进程，视为异常进程。
4. 排除计划内批量任务。执行 `nodectl --node ci-01 logs query --keyword "job started" --window 30m`。若占用来自排队中的构建任务，属于正常高峰，记录后等待，不处置。
5. 查看是否死循环。对异常进程执行 `nodectl --node ci-01 logs query --keyword "retry" --window 10m`。日志大量重复同一行，说明进程在空转。
6. 判断范围。前 5 名进程全是正常业务服务、且均无重复日志，属于整体容量不足，不是单点故障，转人工扩容评估。
7. 根因判定。单进程占用持续超过 60%，且满足下列任一条：无归属、日志重复、非计划内任务。判定为单进程异常占用。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node ci-01 proc show --pid 4721 --field nice` | 返回原优先级 `0`，作为快照 |
| 1 | `nodectl --node ci-01 proc renice --pid 4721 --value 10` | 进程优先级降低，其他构建任务获得 CPU 时间 |
| 2 | `nodectl --node ci-01 metrics query cpu_pct --window 10m` | 10 分钟内 `cpu_pct` 回落到 85% 以下，验收通过 |

本篇不结束异常进程，只降低优先级。是否终止进程由值班人员在审批页决定。

## 风险提示

- 降低优先级只能缓解，不能消除根因。若异常进程仍持续占用，需要转人工处理。
- 禁止对 pid 小于 1000 的系统进程执行 `proc renice`，也禁止对数据库进程执行。
- 禁止使用 `proc kill` 结束不明归属的进程，这类进程可能正在写入构建产物。
- 第 4 步判定为批量任务时，不做任何改动，避免打断正在排队的构建。
- 进程 pid 在执行前后可能已经退出，若 `renice` 返回 `no such process`，视为已解决，记录后结束本篇。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node ci-01 proc renice --pid 4721 --value 0` | 进程优先级恢复为快照值 `0` |

若进程已经退出，回滚命令同样返回 `no such process`，此时记录为无需回滚。回滚后 CPU 占用可能再次升高，这是预期结果，故障仍在，需要转人工。步骤 0 只读，不回滚。
