---
doc_id: SOP-05
title: 《内存占用异常与泄漏处置》SOP
version: 1.0
updated: 2026-12-15
fault_types: none
auto_fix_allowed: partial
related_scenarios: none
---

# SOP-05 《内存占用异常与泄漏处置》SOP

## 适用症状

- 适用节点：hq-app-01（crm-api）、prod-app-01（saas-worker）、hq-db-01（internal-db 连接缓存）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 指标表现：`mem_used_pct` ≥ 85% 持续 15 分钟记为告警；≥ 95% 记为严重。
- 日志表现：出现 `Out of memory` 或 `allocation failed` 字样。
- 服务表现：交换分区（swap）占用持续上升，接口延迟逐步变大。
- 不适用：内存高位平稳、没有增长趋势的，属于正常高占用，只记录，不按泄漏处置；进程已被 OOM 杀掉的，同时走 SOP-02。

## 排查步骤

1. 确认是否持续增长。执行 `nodectl --node prod-app-01 metrics query mem_rss_mb --service saas-worker --window 2h`。若 2 小时内曲线单向上升，斜率不低于 50 MB/小时，才是泄漏候选；若曲线在某个值附近平台化，判定为正常占用。
2. 找出占用最高的进程。执行 `nodectl --node prod-app-01 proc list --sort mem --limit 5`，确认 saas-worker 是否排在前列。
3. 查 OOM 记录。执行 `nodectl --node prod-app-01 logs query --keyword "Out of memory" --window 24h`。有命中且对应 saas-worker，说明已经发生过 OOM 杀进程，两篇一起处理。
4. 查限额配置。执行 `nodectl --node prod-app-01 config get service.saas-worker.mem_limit_mb`。返回 `unset` 说明没有限额，进程可以无限制占用宿主内存。限额值明显大于宿主可用内存时，属于配置错误，转 SOP-07。
5. 根因判定。增长斜率不低于 50 MB/小时、无回落、限额未设置，三条同时成立，判定为应用内存泄漏。泄漏的代码修复不在本篇范围，本篇只做限额止血。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node prod-app-01 config snapshot --keys service.saas-worker.mem_limit_mb` | 返回 snapshot_id，记录原值 `unset` |
| 1 | `nodectl --node prod-app-01 service set-mem-limit --name saas-worker --limit 2048M` | 设置内存上限 2048 MB，超过上限时由守护进程回收该 worker |
| 2 | `nodectl --node prod-app-01 metrics query mem_rss_mb --service saas-worker --window 30m` | 30 分钟内 `mem_rss_mb` 不超过 2048，验收通过 |

步骤 0 为只读快照。不做滚动回收 worker 的动作，该动作无法回滚，列为人工步骤，不在自动处置范围内。

## 风险提示

- 设置限额后，超限的 worker 会被回收，正在处理的任务会中断。执行前确认当前没有批量作业（`logs query --keyword "batch" --window 30m` 无命中）。
- 限额只是止血，泄漏仍然存在。限额触发频繁时，应转人工定位泄漏代码。
- 禁止把限额设为宿主物理内存的 90% 以上，否则宿主其他服务会被挤占。
- 禁止对 internal-db 直接设限额，数据库连接缓存的释放由数据库侧自己管理。
- 若 `set-mem-limit` 返回 `invalid limit`，说明宿主可用内存不足以支撑 2048 MB，停止本步，转人工。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node prod-app-01 service set-mem-limit --name saas-worker --limit unset` | 内存限额恢复为快照值 `unset` |

回滚后 saas-worker 不再受限额约束，内存可能再次增长，故障仍在。这是预期结果，必须转人工。步骤 0 的快照保留，不回滚。
