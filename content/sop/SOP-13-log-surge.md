---
doc_id: SOP-13
title: 《日志暴涨与轮转失效》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: permission_denied, disk_full
auto_fix_allowed: partial
related_scenarios: S01, S06
---

# SOP-13 《日志暴涨与轮转失效》处置 SOP

## 适用症状

- 适用节点：hq-app-01（OA 协同日志 logs/oa-web.log）、prod-app-01（SaaS 日志 logs/saas-api.log）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 增长表现：`log_rate_mb_per_min` 当前值不低于 7 天同时段中位数的 5 倍。
- 轮转表现：`log rotate status` 的 `last_result` 为 `permission denied`，或最近 24 小时没有任何切分记录。
- 不适用：轮转开关本身为 `false`，走 SOP-01。日志没有暴涨，只是数据卷空间被业务数据占满，走 SOP-01 的业务增长分支。

## 排查步骤

1. 确认日志确实暴涨。执行 `nodectl --node hq-app-01 metrics query log_rate_mb_per_min --file logs/oa-web.log --window 1h`。当前值不低于 7 天同时段中位数的 5 倍，才确认。
2. 查看日志级别。执行 `nodectl --node hq-app-01 config get log.level`。返回 `debug` 或 `trace` 是根因候选。返回 `info` 或 `warn` 时，暴涨来自别处，转 SOP-14。
3. 查看轮转的真实结果。执行 `nodectl --node hq-app-01 log rotate status --file logs/oa-web.log`。`last_result` 为 `permission denied` 进入第 4 步。`target busy` 属于句柄占用，按 SOP-01 的规定转人工。`enabled=false` 按 SOP-01 处理。
4. 核对日志目录权限。执行 `nodectl --node hq-app-01 fs stat --path logs/`。属主应为 `oaweb`，权限为 `0750`。与此不符，判定为权限被改动，即 S06 场景。
5. 核对近期改动记录。执行 `nodectl --node hq-app-01 config diff --since 48h --keys log.level,log.dir`。若 `log.level` 的改动有对应的维护记录，属于有意调试，不自动改回，转 SOP-14。无记录时才进入自动处置。
6. 根因判定。第 1 步与第 2 步同时成立，且第 5 步无维护记录，判定为调试级别被遗留，导致暴涨。第 3 步为 `permission denied` 且第 4 步权限不符，判定为目录权限被改，导致轮转失效。两者可以同时存在，逐项处置。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-app-01 config snapshot --keys log.level` | 记录原值（SNAP_LEVEL） |
| 0 | `nodectl --node hq-app-01 fs snapshot --path logs/ --meta owner,mode` | 记录目录属主与权限（SNAP_PERM） |
| 1 | `nodectl --node hq-app-01 config set log.level info` | 配置读回值为 `info`，日志速率开始回落 |
| 2 | `nodectl --node hq-app-01 fs chown --path logs/ --owner oaweb --group oaweb` | 目录属主恢复为 `oaweb` |
| 3 | `nodectl --node hq-app-01 fs chmod --path logs/ --mode 0750` | 目录权限恢复为 `0750` |
| 4 | `nodectl --node hq-app-01 log rotate run --file logs/oa-web.log` | 轮转执行结果为 `ok` |
| 5 | `nodectl --node hq-app-01 metrics query log_rate_mb_per_min --file logs/oa-web.log --window 15m` | 当前速率不高于 7 天同时段中位数的 1.5 倍，验收通过 |

若第 4 步判定中权限一切正常，只执行步骤 0 与步骤 1，跳过权限相关的步骤 2 与步骤 3。

## 风险提示

- 日志级别只能改回 `info`，不改为 `warn` 或 `error`，避免在无人确认的情况下改变日志内容。
- 修改权限只针对 `logs/` 目录本身，不递归修改目录下的历史日志文件。
- 轮转只执行一次。步骤 4 的 `last_result` 不为 `ok` 时，立即停止，不反复重跑。
- 禁止删除或清空 `logs/` 下的任何文件，包括暴涨产生的大文件，排障证据不可丢。

## 回滚方法

回滚按步骤逆序执行。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 3 | `nodectl --node hq-app-01 fs chmod --path logs/ --mode <SNAP_PERM 中的 mode>` | 目录权限恢复为快照值 |
| 2 | 步骤 2 | `nodectl --node hq-app-01 fs chown --path logs/ --owner <SNAP_PERM 中的 owner> --group <SNAP_PERM 中的 group>` | 目录属主恢复为快照值 |
| 3 | 步骤 1 | `nodectl --node hq-app-01 config set log.level <SNAP_LEVEL 原值>` | 日志级别恢复为执行前的值 |

回滚后日志仍然暴涨或轮转仍然失败，属于预期结果。按 SOP-14 转人工，附上第 1 步至第 4 步的输出与快照记录。SNAP_LEVEL 与 SNAP_PERM 快照保留，不回滚。
