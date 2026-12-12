---
doc_id: SOP-01
title: 《磁盘空间告警》处置 SOP
version: 1.0
updated: 2026-12-15
fault_types: disk_full
auto_fix_allowed: yes
related_scenarios: S01
---

# SOP-01 《磁盘空间告警》处置 SOP

## 适用症状

- 适用节点：hq-app-01、prod-app-01、ci-01（日志卷与制品卷）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。hq-db-01 的数据卷只参照本篇判定告警，清理数据文件一律转人工（见 SOP-14）。
- 指标表现：data 卷 `disk_used_pct` ≥ 90% 持续 5 分钟记为告警；≥ 95% 记为严重，优先处置。
- 日志表现：应用日志出现 `No space left on device`，OA 协同或财务报销写入失败。
- 服务表现：`/health` 返回 500，写文件类接口超时。
- 不适用：磁盘使用率正常、但服务报权限错误的，走 SOP-07 或权限类排查；硬件 SMART 报错属于不可自动修场景，不走本篇。

## 排查步骤

1. 确认告警真实。执行 `nodectl --node hq-app-01 metrics query disk_used_pct --volume data --window 30m`。连续 5 分钟不低于 90% 才算确认；单点尖峰只记录，不处置。
2. 找占满来源。执行 `nodectl --node hq-app-01 metrics query log_bytes --file logs/oa-web.log --window 2h`。日志文件大小持续单向增长，说明占用来自应用日志。若日志增长平稳而数据卷仍高，说明是业务数据增长，本篇不处理，转人工。
3. 核对轮转开关。执行 `nodectl --node hq-app-01 config get log.rotate.enabled`。返回 `false` 是根因候选，对应场景 S01。返回 `true` 但文件从未切分，继续执行 `nodectl --node hq-app-01 service status --name log-rotate-job`，确认轮转任务是否停用（停用的转 SOP-10）。
4. 复核报错原文。执行 `nodectl --node hq-app-01 logs query --keyword "No space left on device" --window 1h`。有命中，才能把写满与写入失败对上。
5. 根因判定。第 2 步增长来源是应用日志、第 3 步轮转关闭、第 4 步有命中，三条同时成立，判定为日志未轮转导致写满。缺任何一条都不下结论，继续排查或转人工。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node hq-app-01 config snapshot --keys log.rotate.enabled` | 返回 snapshot_id，记录原值 `false`，执行前快照必做 |
| 1 | `nodectl --node hq-app-01 log rotate --file logs/oa-web.log --compress` | `logs/oa-web.log` 归档为 `logs/oa-web.log.1.gz`，data 卷使用率降到 80% 以下 |
| 2 | `nodectl --node hq-app-01 config set log.rotate.enabled true` | 轮转计划恢复，配置值变为 `true` |

步骤 0 只读快照，不改动系统。步骤 1、2 必须按顺序执行，且 2 不可省略：只释放空间而不恢复轮转，故障会复发。

## 风险提示

- 压缩归档会占用数分钟 CPU 与磁盘 I/O，只在业务低峰执行。
- 归档后的历史日志需要解压才能检索，执行后通知值班人员。
- 禁止直接删除 `logs/` 下的任何文件，也禁止对日志执行清空（truncate）。这会丢失排障证据，且无法回滚。
- `log rotate` 返回 `target busy` 时，说明应用仍持有该文件句柄。停止本步，转人工。
- 若 `config set` 之后 `log.rotate.enabled` 读回值不是 `true`，视为执行异常，立即停止并触发回滚。

## 回滚方法

回滚按步骤逆序执行。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 2 | `nodectl --node hq-app-01 config set log.rotate.enabled false` | 快照中的原值 `false` |
| 2 | 步骤 1 | `nodectl --node hq-app-01 log unrotate --file logs/oa-web.log` | 归档还原为 `logs/oa-web.log`，磁盘占用回到执行前水平 |

回滚后用验收探针复核。回滚会让磁盘重新变满，故障仍在，但系统状态必须与执行前快照一致。步骤 0 的快照本身保留，不回滚。
