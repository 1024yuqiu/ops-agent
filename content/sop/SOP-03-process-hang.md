---
doc_id: SOP-03
title: 《进程假死排查》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: process_hang
auto_fix_allowed: yes
related_scenarios: S04
---

# SOP-03 《进程假死排查》处置 SOP

## 适用症状

- 适用节点：hq-app-01（crm-api、oa-web）、prod-app-01（saas-api）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 状态表现：`service status` 显示 `running`，进程仍然存在。
- 探针表现：`/health` 超过 5 秒无响应，或直接超时。
- 指标表现：进程 CPU 接近 0，线程池占用 `worker_busy` 长时间等于 `pool.size`。
- 不适用：进程在运行但 CPU 很高，属于 SOP-04；进程已经退出，属于 SOP-02。

## 排查步骤

1. 确认进程在运行。执行 `nodectl --node hq-app-01 service status --name crm-api`，`state=running` 才继续。
2. 确认探针无响应。执行 `nodectl --node hq-app-01 probe http --path /health --service crm-api --timeout 5s`。超时或无响应即确认假死；返回 200 则不是本篇问题。
3. 排除 CPU 飙高导致的慢。执行 `nodectl --node hq-app-01 metrics query cpu_pct --service crm-api --window 10m`。CPU 持续不低于 80% 的，属于 SOP-04，不按假死处理。
4. 查线程池。执行 `nodectl --node hq-app-01 metrics query worker_busy --service crm-api --window 10m`。`worker_busy` 连续 5 分钟等于 `pool.size`，判定池耗尽。
5. 查阻塞记录。执行 `nodectl --node hq-app-01 logs query --keyword "worker blocked" --window 15m`。有命中说明工作线程卡在某个调用上。
6. 排除外部依赖。若阻塞调用指向外部依赖（数据库连接、第三方接口），按场景 10 的依赖宕机处理，转人工。本篇只处理应用自身的线程阻塞。
7. 根因判定。进程 `running`、探针超时、CPU 低于 20%、线程池占满、阻塞不指向外部依赖，五条同时成立，判定为线程池阻塞导致假死。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-app-01 config snapshot --keys service.crm-api.pool.size` | 返回 snapshot_id，记录原值 `16` |
| 1 | `nodectl --node hq-app-01 service pool-reset --name crm-api --timeout 30s` | 丢弃阻塞的工作线程并重建线程池，`worker_busy` 降到 0 |
| 2 | `nodectl --node hq-app-01 probe http --path /health --service crm-api --timeout 5s` | 返回 HTTP 200，验收通过 |

步骤 0 为只读快照。步骤 1 是唯一改动系统的动作，且只作用于 crm-api，不影响 oa-web。

## 风险提示

- `pool-reset` 会中断 30 秒内正在处理的请求，这些请求的客户端会收到失败，需要客户端重试。
- 重建线程池不解决阻塞本身。若阻塞原因未消除，几分钟内会再次假死，验收需要观察 10 分钟。
- 禁止对 hq-app-01 上的 OA 进程执行 `proc kill`，会丢失未提交的事务。
- 若 `pool-reset` 超过 30 秒未返回，立即停止，转人工。
- crm-api 承载客户管理数据，执行前须确认当前时段没有批量导入任务（`logs query --keyword "bulk import" --window 30m` 无命中）。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node hq-app-01 service pool-size --name crm-api --size 16` | `pool.size` 恢复为快照值 16 |

重建后的线程池无法还原成被阻塞的旧状态，回滚只能把配置恢复到快照值。回滚后探针仍然超时属于预期结果，此时按 SOP-14 转人工。步骤 0 的快照保留，不回滚。
