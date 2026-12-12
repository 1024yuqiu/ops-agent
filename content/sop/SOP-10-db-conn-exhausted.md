---
doc_id: SOP-10
title: 《数据库连接数耗尽》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: conn_exhausted
auto_fix_allowed: yes
related_scenarios: S08
---

# SOP-10 《数据库连接数耗尽》处置 SOP

## 适用症状

- 适用节点：hq-db-01（内部系统数据库，模拟库），连接来源主要为 hq-app-01 上的 OA 协同与 CRM。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 指标表现：`conn_count` 连续 3 分钟不低于 180。max_connections 为 200，即 90% 水位。
- 日志表现：应用日志出现 `too many connections`，OA 协同、CRM 页面打开超时。
- 不适用：连接数高但多为活跃连接且在跑慢查询，属于数据库性能问题，转 SOP-14。

## 排查步骤

1. 确认连接数持续高位。执行 `nodectl --node hq-db-01 metrics query conn_count --window 10m`。连续 3 分钟不低于 180，才确认。短时尖峰只记录，不处置。
2. 按来源拆分连接。执行 `nodectl --node hq-db-01 conn list --group-by client --limit 10`，记录每个客户端占用的连接数。
3. 统计空闲连接。执行 `nodectl --node hq-db-01 conn list --state idle --idle-over 600s --client hq-app-01`。空闲超过 600 秒的连接占该客户端连接数的 60% 以上，判定为连接未释放。
4. 核对应用侧连接池上限。执行 `nodectl --node hq-app-01 config get service.oa-web.db.pool_max_idle`。返回 `unset` 或 `0`，说明连接池没有空闲回收上限。
5. 查报错原文。执行 `nodectl --node hq-db-01 logs query --keyword "too many connections" --window 15m`。有命中才能与连接耗尽对上。
6. 根因判定。第 1 步确认高位，第 3 步空闲占比达标，第 4 步或第 5 步至少一条成立，判定为应用连接未释放。若第 2 步的头部客户端不在登记清单中，或活跃连接占比超过 50%，不走自动处置，转 SOP-14。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-db-01 conn list --state idle --idle-over 600s --client hq-app-01 --export` | 导出被处理前的空闲连接清单，返回 snapshot_id（SNAP_CONN） |
| 1 | `nodectl --node hq-db-01 conn kill --state idle --idle-over 600s --client hq-app-01 --max 50` | 最多断开 50 个空闲超过 600 秒的连接，`conn_count` 降到 150 以下 |
| 2 | `nodectl --node hq-db-01 probe conn_count_below --threshold 150 --window 5m` | 连续 5 分钟 `conn_count` 低于 150，验收通过 |

`--max 50` 是单次上限，不得为加快释放而调高。若第 1 步后 `conn_count` 仍不低于 150，不再追加断开，直接转人工。

## 风险提示

- 断开连接不可撤销。被断开的会话里若有未提交事务，数据库会回滚该事务，因此只断开空闲连接。
- 只针对 hq-app-01 的空闲连接。其他客户端的连接，即使空闲，也不在本篇处置范围内。
- 同一次告警只允许执行一次 `conn kill`。第 2 步验收未通过，不再重复执行第 1 步。
- 应用侧报 `connection refused` 超过 2 分钟，说明连接池未能重建，执行回滚中的应用侧重启。

## 回滚方法

断开的连接无法还原，回滚的目标是让应用侧重新建立连接。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node hq-app-01 service restart --name oa-web --mode graceful` | oa-web 连接池重建，连接数回到正常业务水平 |
| 2 | 步骤 1 | `nodectl --node hq-db-01 probe conn_count_below --threshold 150 --window 5m` | 确认连接数在可接受范围，并与 SNAP_CONN 的记录对照 |

回滚后连接数再次升高，说明应用连接未释放的根因仍在，按 SOP-14 转人工，附上 SNAP_CONN 清单与第 1 步至第 5 步输出。
