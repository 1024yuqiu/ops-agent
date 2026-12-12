---
doc_id: SOP-XX
title: 《篇名》处置 SOP
version: 1.0
updated: YYYY-MM-DD
fault_types: disk_full, ...
auto_fix_allowed: yes
related_scenarios: S01, ...
---

<!--
SOP 文档模板（合成数据，风格仿公开运维文档，不得引用任何真实环境）。

使用约定：
1. 复制本文件为 content/sop/SOP-XX-<英文短名>.md，例如 SOP-01-disk-space.md；
   以下划线开头的文件（如本模板）不会被灌进向量库。
2. 文件头 front matter 只允许单行「键: 值」，多值用英文逗号分隔，便于零依赖解析。
   - doc_id：SOP-01 至 SOP-14，与任务书第 5 章篇目编号一致
   - fault_types：本篇覆盖的故障类型，取值同 schemas/scenario.schema.json 的 fault_type
   - auto_fix_allowed：yes / no / partial，与 SOP-14《自动处置范围与转人工判定标准》保持一致
3. 正文五个二级标题固定、顺序固定，向量库按二级标题切片，标题文字不要改。
4. 命令只写针对模拟节点的 nodectl 命令；每条处置命令在「回滚方法」里都要有对应回滚。
-->

# SOP-XX 《篇名》处置 SOP

## 适用症状

- 告警/指标表现：如「数据卷使用率 ≥ 90% 持续 5 分钟」。
- 日志表现：如 `No space left on device` 之类的关键报错原文。
- 服务表现：如健康检查返回 500、接口超时。
- 不适用情形：哪些看起来相似但应走其他 SOP（写明篇目 id）。

## 排查步骤

1. 第一步查什么、用哪个工具（如 `metrics_query disk_used_pct`），判定标准是什么。
2. 第二步查什么（如 `logs_query` 关键字），看到什么说明什么。
3. 第三步核对配置（如 `config_get log.rotate.enabled`）。
4. 根因判定：满足哪些条件即可下结论；证据不足时继续排查或转人工，不得臆断。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 1 | `nodectl --node <node_id> ...` | 执行后应看到的变化 |
| 2 | `nodectl --node <node_id> ...` | 执行后应看到的变化 |

执行前须先对涉及的配置项做快照（snapshot_save）。

## 风险提示

- 每条命令可能带来的副作用（如归档日志后历史日志需解压才能查看）。
- 禁止事项：哪些操作在本场景下绝不能做（如直接删除数据目录）。
- 需转人工的情形：出现哪些迹象时停止自动处置（参见 SOP-14）。

## 回滚方法

| 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|
| 1 | `nodectl --node <node_id> ...` | 快照中的原状态 |
| 2 | `nodectl --node <node_id> ...` | 快照中的原状态 |

回滚后用验收探针复核：故障可以仍在，但系统状态必须与执行前快照一致。
