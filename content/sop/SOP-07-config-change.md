---
doc_id: SOP-07
title: 《配置变更规范与回滚要求》SOP
version: 1.0
updated: 2026-12-15
fault_types: config_error
auto_fix_allowed: yes
related_scenarios: S03
---

# SOP-07 《配置变更规范与回滚要求》SOP

## 适用症状

- 适用节点：hq-app-01、hq-db-01、prod-app-01、ci-01。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 服务表现：某次配置变更后，服务启动失败、`/health` 返回 500，或行为与变更前不同。
- 配置表现：`config diff` 显示与设计文档不一致的配置项。
- 不适用：没有任何配置变更记录、服务故障由资源耗尽引起的，走对应的资源类 SOP。

## 排查步骤

1. 列出近期变更。执行 `nodectl --node prod-app-01 config diff --since 2h`，记录每一处改动的配置项、变更前后的值与操作人。
2. 核对变更原因。执行 `nodectl --node prod-app-01 logs query --keyword "config set" --window 2h`，确认每一处改动都有对应的变更记录。没有记录的改动视为未授权变更，转人工。
3. 校验配置。执行 `nodectl --node prod-app-01 config validate --service saas-api`。校验失败说明配置本身不合法，直接进入回滚；校验通过则继续判断行为。
4. 比对设计值。把第 1 步的改动值与设计文档对比。若校验通过但值与设计不符，判定为配置改错。
5. 根因判定。校验失败或值与设计不符，且变更时间与故障开始时间吻合，判定为本次配置变更导致故障，可按本篇回滚到最近一次已知正常的快照。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node prod-app-01 config snapshot --keys saas-api.port,saas-api.timeout_ms` | 返回 snapshot_id（记为 SNAP_PRE），保存当前改错的配置，供回滚撤销用 |
| 1 | `nodectl --node prod-app-01 config restore --snapshot snap-20261214-2200` | 配置恢复为最近一次已知正常的快照 `snap-20261214-2200` |
| 2 | `nodectl --node prod-app-01 service reload --name saas-api` | saas-api 按恢复后的配置重载 |
| 3 | `nodectl --node prod-app-01 probe http --path /health --service saas-api --timeout 5s` | 返回 HTTP 200，验收通过 |

快照 ID 以执行时的实际值为准。步骤 0 保存的 SNAP_PRE 是回滚的依据，缺失则不执行步骤 1。

## 风险提示

- 规范要求：每次配置变更前必须先做快照；每次变更后必须执行 `config validate`；每次变更只改一个配置项，便于定位与回滚。
- 规范要求：每次变更必须在日志中留下原因与回滚命令，没有回滚命令的变更不允许提交。
- `config restore` 会覆盖当前全部被快照的配置项，执行前确认快照内容与当前配置的差异仅限本次改动。
- `service reload` 会短暂中断 saas-api 的长连接，约 10 秒。
- 若 `config restore` 报 `snapshot not found` 或 `checksum mismatch`，立即停止，转人工，不得手工改配置文件。

## 回滚方法

回滚按顺序执行，每次回滚后都要重新 `config validate`。

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node prod-app-01 config restore --snapshot SNAP_PRE` | 恢复到步骤 0 保存的改错前状态 |
| 2 | 步骤 2 | `nodectl --node prod-app-01 service reload --name saas-api` | saas-api 按回滚后的配置重载 |

回滚后，saas-api 会回到改错的状态，故障仍在。这是预期结果，系统状态与执行前快照一致，应按第 4 步判定转人工复核。SNAP_PRE 快照本身保留，不删除，供人工复核使用。
