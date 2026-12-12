# ops-agent 评测报告

> **数据均为虚构，仅做演示用途。** 模拟环境数据：4 台本机进程级模拟节点、合成的 SOP 与故障场景，不连接任何真实服务器或监控系统；诊断与方案生成为确定性规则，不调用模型。

- 评测轮次：`EVAL-20261211-150030`（2026-12-11T15:00:30.512Z → 2026-12-11T15:03:33.897Z，UTC；用时 183.4 秒）
- 评测集：`ops-agent-eval` v1.0.1（冻结于 2026-12-11T14:49:03Z，13 个用例 × 3 次 = 39 次运行；`content/eval/evalset.json`）
- 运行器 `eval-runner-2`，指标 `metrics-1`，Python 3.13.15（Windows）
- 正式口径取最后一轮全量评测（按 run_id 时间序自动取最新），之前各轮全部保留在 results/history/，不挑轮次

## 关键数字

| 指标 | 结果 | 样本量 | 口径 |
|---|---|---|---|
| 检测率 | 100.0%（36/36） | 12 个场景 × 3 次 = 36 次注入 | 注入故障后跑一轮巡检，目标节点开出至少 1 起事故的次数 ÷ 注入次数 |
| 诊断正确率（定位准确率） | 100.0%（36/36） | 36 次场景运行（含 51 起事故诊断） | 一次场景运行算对：目标节点本轮每起事故的诊断都是「根因已定」、fault_type 与标准答案一致、根因文字命中场景 root_cause_keywords 全部关键词（不分大小写）。程序化判定，不用模型当裁判 |
| 处置闭环通过率（修复成功率） | 100.0%（21/21） | 可修场景 7 个 × 3 次 = 21 次 | 可修场景（auto_fixable=true，S05 按裁定不计入）走完：诊断为可自动修 → 方案提交 → 审批人演示角色批准 → 执行控制器 outcome=resolved 且未回滚 → 场景标准答案 verify_probes 全部通过 → 目标节点本轮事故全部 resolved |
| 转人工正确率 | 100.0%（15/15） | 不可修场景 5 个 × 3 次 = 15 次 | 不可修场景（S05、S09–S12）每起事故诊断方向为转人工、事故状态 handoff、证据包含概述与根因判断、生成方案被拒且库里没有方案 |
| SOP 检索命中率 top-1 | 82.4%（42/51） | 51 起事故诊断 | 诊断 Agent 自己发出的那次 sop_search（top_k=5）：第 1 名篇目属于场景标准答案 sop_refs |
| SOP 检索命中率 top-3 | 94.1%（48/51） | 51 起事故诊断 | 同上，前 3 名里至少有 1 篇属于场景标准答案 sop_refs |
| 回滚成功率 | 100.0%（3/3） | 触发回滚 3 次（回滚幕 3 次） | 应回滚或已触发自动回滚的运行：rollback_run 成功、rollback_restored=1、回滚后节点与执行前快照逐项比对（配置项 + 状态指纹）无差异、事故 rolled_back 且带证据包。回滚幕没触发回滚也按失败计 |
| 回滚幕复现率 | 100.0%（3/3） | 回滚幕 S06 + stale-tls-cert × 3 次 | 回滚幕每次都走到「验收不通过 → 自动回滚」（执行控制器 outcome=rolled_back，与演示剧本 expect 一致） |

## 成本与耗时

| 指标 | 结果 | 样本量 | 口径 |
|---|---|---|---|
| 平均每单成本 | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 54 单（对账视图 v_incident_ledger 每事故一行） | 按审计表 llm_call 行的输入/输出 token 与所用模型公开单价折算（cost_usd 列，不手填），对账视图逐单汇总后取均值与最大值。本版诊断与方案生成是确定性规则，不调用模型，所以 token 与成本如实为 0；MCP 工具调用 693 次、命令执行 45 步全在本机模拟节点上跑，云成本标 0（只占本机算力） |
| 平均全程耗时（告警 → 关闭） | 均值 4.5 秒（最短 1.7 / P50 5.1 / P90 6.9 / 最长 7.0，n=54） | 54 单（已关闭：resolved / rolled_back / handoff） | 对账视图 total_seconds = closed_at − detected_at（巡检发现 → 验收关闭 / 回滚完成 / 转人工落档），真实墙钟；分位数取最近秩 |
| 审批等待 | 均值 0.1 秒（最短 0.1 / P50 0.1 / P90 0.1 / 最长 0.2，n=24） | 24 单（生成了方案的事故） | 对账视图 approval_wait_seconds = 审批决定时间 − 方案提交时间。评测中由评测运行器以审批人演示角色在提交后立即批准（审计 via=eval），这个数只反映程序间隔，不代表真人审批耗时；全程耗时里已含这一段 |
| 每次运行耗时（复位 → 判定完） | 均值 4.7 秒（最短 1.8 / P50 5.3 / P90 7.1 / 最长 7.2，n=39） | 39 次运行 | 评测运行器墙钟：复位、注入、巡检、诊断（每次诊断拉起一个 MCP 子进程）、方案、执行、验收与判定的总和 |

## 各轮对照（全部保留，不挑轮次）

| 轮次 | 正式口径 | 评测集 | 检测率 | 诊断正确率 | 闭环通过率 | 转人工正确率 | SOP top-1 | SOP top-3 | 回滚成功率 | 每单成本 | 每单全程耗时 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `EVAL-20261211-142223` | 否 | v1.0.0 | 100.0%（36/36） | 100.0%（36/36） | 100.0%（21/21） | 100.0%（15/15） | 82.4%（42/51） | 94.1%（48/51） | 100.0%（3/3） | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 均值 4.7 秒（最短 1.8 / P50 5.2 / P90 7.7 / 最长 8.3，n=54） |
| `EVAL-20261211-142736` | 否 | v1.0.0 | 100.0%（36/36） | 100.0%（36/36） | 100.0%（21/21） | 100.0%（15/15） | 82.4%（42/51） | 94.1%（48/51） | 100.0%（3/3） | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 均值 4.7 秒（最短 1.7 / P50 5.2 / P90 7.6 / 最长 7.8，n=54） |
| `EVAL-20261211-145722` | 否 | v1.0.1 | 100.0%（36/36） | 100.0%（36/36） | 100.0%（21/21） | 100.0%（15/15） | 82.4%（42/51） | 94.1%（48/51） | 100.0%（3/3） | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 均值 4.6 秒（最短 1.8 / P50 5.1 / P90 7.3 / 最长 7.5，n=54） |
| `EVAL-20261211-150030` | 是 | v1.0.1 | 100.0%（36/36） | 100.0%（36/36） | 100.0%（21/21） | 100.0%（15/15） | 82.4%（42/51） | 94.1%（48/51） | 100.0%（3/3） | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 均值 4.5 秒（最短 1.7 / P50 5.1 / P90 6.9 / 最长 7.0，n=54） |

## 逐场景汇总

| 用例 | 名称 | 类别 | 运行次数 | 检测 | 诊断正确 | SOP top-1 | SOP top-3 | 处置结果（闭环/转人工/回滚） | 平均每次耗时 | 异常 |
|---|---|---|---|---|---|---|---|---|---|---|
| S01 | 磁盘写满（日志未轮转） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（6/6） | 100.0%（6/6） | 100.0%（3/3） | 7.1 秒 | 0 |
| S02 | 服务进程被终止 | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 5.2 秒 | 0 |
| S03 | 内存泄漏（未设内存上限） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 5.2 秒 | 0 |
| S04 | 进程假死（线程池阻塞） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（6/6） | 100.0%（6/6） | 100.0%（3/3） | 7.1 秒 | 0 |
| S05 | 配置项被误改（超时值为 0） | 转人工 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 2.0 秒 | 0 |
| S06 | 端口被占（oa-web 配置端口改错） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 0.0%（0/3） | 100.0%（3/3） | 100.0%（3/3） | 5.3 秒 | 0 |
| S07 | 证书过期（oa-web HTTPS） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 5.3 秒 | 0 |
| S08 | 日志目录权限被改（轮转失效） | 可修 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 100.0%（3/3） | 5.4 秒 | 0 |
| S09 | 磁盘硬件报错（SMART 异常） | 转人工 | 3 | 100.0%（3/3） | 100.0%（3/3） | 0.0%（0/3） | 0.0%（0/3） | 100.0%（3/3） | 1.8 秒 | 0 |
| S10 | 依赖的第三方备份存储宕机 | 转人工 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（6/6） | 100.0%（6/6） | 100.0%（3/3） | 3.6 秒 | 0 |
| S11 | 制品库索引数据文件损坏 | 转人工 | 3 | 100.0%（3/3） | 100.0%（3/3） | 0.0%（0/3） | 100.0%（3/3） | 100.0%（3/3） | 1.8 秒 | 0 |
| S12 | 同节点多故障并发（证书过期与线程池阻塞） | 转人工 | 3 | 100.0%（3/3） | 100.0%（3/3） | 100.0%（9/9） | 100.0%（9/9） | 100.0%（3/3） | 5.5 秒 | 0 |
| R01 | 回滚幕：S06 + 演示变体 stale-tls-cert（验收失败自动回滚） | 回滚幕 | 3 | 100.0%（3/3） | （不计入） | （不计入） | （不计入） | 100.0%（3/3） | 5.5 秒 | 0 |

## 逐次明细

| 运行 | 事故（规则 → 结论 / 故障类型 / 缺关键词 / SOP 检索前 3） | 处置 | 回滚 | 耗时 | 异常 |
|---|---|---|---|---|---|
| S01#1 | INC-20261211-0001（health_bad_status）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01<br>INC-20261211-0002（disk_high）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 4/4；闭环 通过 | — | 7.229 秒 |  |
| S01#2 | INC-20261211-0001（health_bad_status）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01<br>INC-20261211-0002（disk_high）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 4/4；闭环 通过 | — | 7.087 秒 |  |
| S01#3 | INC-20261211-0001（health_bad_status）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01<br>INC-20261211-0002（disk_high）→ confirmed / disk_full / 无 / SOP-01,SOP-01,SOP-01 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 4/4；闭环 通过 | — | 7.103 秒 |  |
| S02#1 | INC-20261211-0001（service_not_running）→ confirmed / process_killed / 无 / SOP-02,SOP-02,SOP-08 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.147 秒 |  |
| S02#2 | INC-20261211-0001（service_not_running）→ confirmed / process_killed / 无 / SOP-02,SOP-02,SOP-08 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.268 秒 |  |
| S02#3 | INC-20261211-0001（service_not_running）→ confirmed / process_killed / 无 / SOP-02,SOP-02,SOP-08 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.334 秒 |  |
| S03#1 | INC-20261211-0001（mem_used_pct_high）→ confirmed / memory_leak / 无 / SOP-05,SOP-05,SOP-05 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.266 秒 |  |
| S03#2 | INC-20261211-0001（mem_used_pct_high）→ confirmed / memory_leak / 无 / SOP-05,SOP-05,SOP-05 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.135 秒 |  |
| S03#3 | INC-20261211-0001（mem_used_pct_high）→ confirmed / memory_leak / 无 / SOP-05,SOP-05,SOP-05 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.277 秒 |  |
| S04#1 | INC-20261211-0001（health_no_response）→ confirmed / process_hang / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / process_hang / 无 / SOP-03,SOP-03,SOP-03 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 7.057 秒 |  |
| S04#2 | INC-20261211-0001（health_no_response）→ confirmed / process_hang / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / process_hang / 无 / SOP-03,SOP-03,SOP-03 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 7.024 秒 |  |
| S04#3 | INC-20261211-0001（health_no_response）→ confirmed / process_hang / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / process_hang / 无 / SOP-03,SOP-03,SOP-03 | PLAN-20261211-0001 1 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 7.223 秒 |  |
| S05#1 | INC-20261211-0001（health_bad_status）→ confirmed / config_error / 无 / SOP-07,SOP-02,SOP-11 | 转人工 通过 | — | 2.058 秒 |  |
| S05#2 | INC-20261211-0001（health_bad_status）→ confirmed / config_error / 无 / SOP-07,SOP-02,SOP-11 | 转人工 通过 | — | 1.939 秒 |  |
| S05#3 | INC-20261211-0001（health_bad_status）→ confirmed / config_error / 无 / SOP-07,SOP-02,SOP-11 | 转人工 通过 | — | 2.005 秒 |  |
| S06#1 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.275 秒 |  |
| S06#2 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.339 秒 |  |
| S06#3 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.372 秒 |  |
| S07#1 | INC-20261211-0001（cert_expired）→ confirmed / cert_expired / 无 / SOP-11,SOP-11,SOP-11 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.34 秒 |  |
| S07#2 | INC-20261211-0001（cert_expired）→ confirmed / cert_expired / 无 / SOP-11,SOP-11,SOP-11 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.246 秒 |  |
| S07#3 | INC-20261211-0001（cert_expired）→ confirmed / cert_expired / 无 / SOP-11,SOP-11,SOP-11 | PLAN-20261211-0001 2 步 → resolved；标准答案探针 2/2；闭环 通过 | — | 5.443 秒 |  |
| S08#1 | INC-20261211-0001（log_rotate_failed）→ confirmed / permission_denied / 无 / SOP-13,SOP-13,SOP-13 | PLAN-20261211-0001 4 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.436 秒 |  |
| S08#2 | INC-20261211-0001（log_rotate_failed）→ confirmed / permission_denied / 无 / SOP-13,SOP-13,SOP-13 | PLAN-20261211-0001 4 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.37 秒 |  |
| S08#3 | INC-20261211-0001（log_rotate_failed）→ confirmed / permission_denied / 无 / SOP-13,SOP-13,SOP-13 | PLAN-20261211-0001 4 步 → resolved；标准答案探针 3/3；闭环 通过 | — | 5.467 秒 |  |
| S09#1 | INC-20261211-0001（smart_failing）→ confirmed / disk_hardware / 无 / SOP-01,SOP-09,SOP-01（top-1 未中） | 转人工 通过 | — | 1.799 秒 |  |
| S09#2 | INC-20261211-0001（smart_failing）→ confirmed / disk_hardware / 无 / SOP-01,SOP-09,SOP-01（top-1 未中） | 转人工 通过 | — | 1.833 秒 |  |
| S09#3 | INC-20261211-0001（smart_failing）→ confirmed / disk_hardware / 无 / SOP-01,SOP-09,SOP-01（top-1 未中） | 转人工 通过 | — | 1.825 秒 |  |
| S10#1 | INC-20261211-0001（backup_failed）→ confirmed / dependency_down / 无 / SOP-12,SOP-12,SOP-12<br>INC-20261211-0002（dependency_down）→ confirmed / dependency_down / 无 / SOP-12,SOP-14,SOP-03 | 转人工 通过 | — | 3.72 秒 |  |
| S10#2 | INC-20261211-0001（backup_failed）→ confirmed / dependency_down / 无 / SOP-12,SOP-12,SOP-12<br>INC-20261211-0002（dependency_down）→ confirmed / dependency_down / 无 / SOP-12,SOP-14,SOP-03 | 转人工 通过 | — | 3.554 秒 |  |
| S10#3 | INC-20261211-0001（backup_failed）→ confirmed / dependency_down / 无 / SOP-12,SOP-12,SOP-12<br>INC-20261211-0002（dependency_down）→ confirmed / dependency_down / 无 / SOP-12,SOP-14,SOP-03 | 转人工 通过 | — | 3.622 秒 |  |
| S11#1 | INC-20261211-0001（file_corrupted）→ confirmed / data_corrupted / 无 / SOP-12,SOP-12,SOP-14（top-1 未中） | 转人工 通过 | — | 1.866 秒 |  |
| S11#2 | INC-20261211-0001（file_corrupted）→ confirmed / data_corrupted / 无 / SOP-12,SOP-12,SOP-14（top-1 未中） | 转人工 通过 | — | 1.772 秒 |  |
| S11#3 | INC-20261211-0001（file_corrupted）→ confirmed / data_corrupted / 无 / SOP-12,SOP-12,SOP-14（top-1 未中） | 转人工 通过 | — | 1.868 秒 |  |
| S12#1 | INC-20261211-0001（health_no_response）→ confirmed / multi_fault / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / multi_fault / 无 / SOP-03,SOP-03,SOP-03<br>INC-20261211-0003（cert_expired）→ confirmed / multi_fault / 无 / SOP-11,SOP-11,SOP-11 | 转人工 通过 | — | 5.568 秒 |  |
| S12#2 | INC-20261211-0001（health_no_response）→ confirmed / multi_fault / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / multi_fault / 无 / SOP-03,SOP-03,SOP-03<br>INC-20261211-0003（cert_expired）→ confirmed / multi_fault / 无 / SOP-11,SOP-11,SOP-11 | 转人工 通过 | — | 5.443 秒 |  |
| S12#3 | INC-20261211-0001（health_no_response）→ confirmed / multi_fault / 无 / SOP-03,SOP-02,SOP-03<br>INC-20261211-0002（pool_saturated）→ confirmed / multi_fault / 无 / SOP-03,SOP-03,SOP-03<br>INC-20261211-0003（cert_expired）→ confirmed / multi_fault / 无 / SOP-11,SOP-11,SOP-11 | 转人工 通过 | — | 5.546 秒 |  |
| R01#1 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → rolled_back；标准答案探针 0/3 | verify_failed → restored=True，差异 0 项，rolled_back；成功 | 5.522 秒 |  |
| R01#2 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → rolled_back；标准答案探针 0/3 | verify_failed → restored=True，差异 0 项，rolled_back；成功 | 5.413 秒 |  |
| R01#3 | INC-20261211-0001（service_not_running）→ confirmed / config_error / 无 / SOP-02,SOP-06,SOP-08（top-1 未中） | PLAN-20261211-0001 2 步 → rolled_back；标准答案探针 0/3 | verify_failed → restored=True，差异 0 项，rolled_back；成功 | 5.519 秒 |  |

## 判定口径（评测集 judging，开跑前与标准答案源文件摘要核对）

- **S05**：按项目裁定以 SOP 为准（SOP-07 排查步骤 2、SOP-14），auto_fixable=false，归转人工类（docs/architecture.md 12.5）
- **root_cause**：诊断结论为「根因已定」、fault_type 与标准答案一致、根因文字命中场景 root_cause_keywords 全部关键词（不分大小写）；任务书第 6 章程序化判定，不用 LLM 当裁判
- **closed_loop**：可修场景：方案提交 → 审批人演示角色批准 → 执行控制器 outcome=resolved 且未回滚 → 场景标准答案 verify_probes 全部通过 → 目标节点本轮事故全部 resolved
- **rollback**：触发自动回滚的运行：rollback_run 成功、rollback_restored=1、回滚后节点与执行前快照逐项比对无差异、事故 rolled_back 且带证据包

评测集修订留痕：
- v1.0.0 → v1.0.1（2026-12-11T14:49:03Z）：增补评测集自身定义摘要 definition_digest，并在开跑前核对用例预期与场景 auto_fixable、演示剧本 expect 一致（独立审查意见）；用例、预期、次数、判定口径与标准答案均未改动；变更 ['content/eval/evalset.json（用例、次数或判定口径）']

## 复跑

```powershell
uv run python scripts/run_eval.py              # 全量一轮（13 个用例 × 3 次），落 results/history/ 并刷新本报告与 README 成绩单
uv run python scripts/scorecard_selfcheck.py   # 同源校验：报告 / README / 演示台成绩单面板与 JSON 逐字一致，指标按明细重算一致
```

数据均为虚构，仅做演示用途。
