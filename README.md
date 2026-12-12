# ops-agent：服务器运维 Agent

> **数据均为虚构，仅做演示用途。** 演示背景是虚构公司「屿杉科技有限公司」；全部节点、SOP、故障、日志、人员均为合成数据。运行环境只有本机进程级模拟节点，不连接任何真实服务器或监控系统。

**解决什么问题**：服务器出故障时，让 Agent 先查证据、对照运维手册（SOP）定根因；能自动修的走「诊断 → 人工审批 → 受控执行 → 自动验收 → 失败自动回滚」全闭环，修不了的留一条带证据包的转人工记录。重点是让 Agent 闯不了祸：审批门禁、命令安全过滤、执行前快照、自动回滚、全链路审计。

**给谁看**：招聘方与技术面试官。仓库、演示台与评测报告可以逐项对照着问。

**怎么跑起来**：`uv sync` → `uv run ops-agent-web` 打开 http://127.0.0.1:8780/ → 「场景控制区」一键注入故障（详见下文「三幕演示走法」）。

**在线演示**：https://ops.lazysudo.cn （成绩单：https://ops.lazysudo.cn/report）

**演示视频**：已录制（约 4 分 10 秒），在线演示见文首链接。

> **先说清口径**：本项目的诊断与修复方案都是确定性规则，不调用大模型。成绩单里的各项 100%，是在 12 个自编场景（S01–S12）上跑出来的结果，样本范围就这些，不代表真实生产环境的成绩。

## 成绩单

<!-- scorecard:begin -->

> 模拟环境评测数据，数据均为虚构，仅做演示用途。由 `results/eval-report.json` 生成（轮次 `EVAL-20261211-150030`，评测集 v1.0.1，13 个用例 × 3 次），请勿手改；口径与逐场景明细见 [results/eval-report.md](results/eval-report.md)。

| 指标 | 结果 | 样本量 |
|---|---|---|
| 检测率 | 100.0%（36/36） | 12 个场景 × 3 次 = 36 次注入 |
| 诊断正确率（定位准确率） | 100.0%（36/36） | 36 次场景运行（含 51 起事故诊断） |
| 处置闭环通过率（修复成功率） | 100.0%（21/21） | 可修场景 7 个 × 3 次 = 21 次 |
| 转人工正确率 | 100.0%（15/15） | 不可修场景 5 个 × 3 次 = 15 次 |
| SOP 检索命中率 top-1 | 82.4%（42/51） | 51 起事故诊断 |
| SOP 检索命中率 top-3 | 94.1%（48/51） | 51 起事故诊断 |
| 回滚成功率 | 100.0%（3/3） | 触发回滚 3 次（回滚幕 3 次） |
| 回滚幕复现率 | 100.0%（3/3） | 回滚幕 S06 + stale-tls-cert × 3 次 |
| 平均每单成本 | $0.000000/单（最贵一单 $0.000000；模型调用 0 次、token 0+0） | 54 单（对账视图 v_incident_ledger 每事故一行） |
| 平均全程耗时（告警 → 关闭） | 均值 4.5 秒（最短 1.7 / P50 5.1 / P90 6.9 / 最长 7.0，n=54） | 54 单（已关闭：resolved / rolled_back / handoff） |
| 审批等待 | 均值 0.1 秒（最短 0.1 / P50 0.1 / P90 0.1 / 最长 0.2，n=24） | 24 单（生成了方案的事故） |

<!-- scorecard:end -->

成绩单的数字三处同源：本段、演示台「成绩单」页（`/report`，读 `GET /api/scorecard`）和 [results/eval-report.md](results/eval-report.md) 都由 `results/eval-report.json` 渲染；`scripts/scorecard_selfcheck.py` 逐字核对三处，并按逐次明细重算全部指标。

## 项目说明

- 4 台模拟节点（hq-app-01、hq-db-01、prod-app-01、ci-01），各有健康探针与指标、日志、配置；故障注入器可一键注入 12 种故障、一键复位。
- 巡检与 Webhook 告警开事故，同节点同规则在时间窗内合并去重。
- 诊断 Agent 只经 MCP 工具取数（查指标、查日志、查配置、检索 SOP），按 SOP 排查步骤逐项取证，给出根因 + 可回溯到工具原始返回的证据链；没有证据不下结论。
- 7 个场景可自动修：按 SOP「处置命令 / 回滚方法」生成方案（每步强制带回滚命令）→ 审批页人工批准或驳回（驳回必填理由，超时自动作废）→ 命令安全过滤 → 执行前快照 → 逐步执行 → 复跑探针验收 → 不通过按回滚命令退回快照，事故标「已回滚，转人工复核」。
- 5 个场景转人工（S05 按 SOP-07 / SOP-14 裁定为未授权变更，S09–S12 超出自动处置范围）：诊断后落一条带证据包的转人工记录，不生成方案。
- 全部能力做成 13 个 MCP 工具；方案、审批、执行、验收、回滚的流程顺序写死在代码里。诊断与方案生成都是确定性规则，**不调用任何模型**。
- **MCP 版本说明**：本项目使用 MCP SDK 2.x（`pyproject.toml` 锁定 `mcp>=2.3,<3`）；同系列的 kb-ticket-agent 使用 1.x。两者按各自依赖兼容性选型，都走标准 MCP 协议，可独立运行。

## 三幕演示走法

演示剧本固定在 `content/demo/demo-script.json`，演示与评测共用同一套场景定义和标准答案。

1. **开场**：`uv run python scripts/inject_fault.py --reset` 复位，`uv run ops-agent-web` 打开演示台。「节点总览」4 台全绿，导航栏最后一项是「成绩单」入口。
2. **主幕：故障自动修复全闭环（S01 磁盘写满）**
   - 「场景控制区」点主幕的「注入」，hq-app-01 变红。
   - 跑一轮巡检开事故：`uv run python -m opsagent.agent.patrol`；对事故跑诊断：`uv run python -m opsagent.agent.diagnosis run <事故号>`。
   - 「事故列表」点事故号，看根因、证据链（指标值、日志原文、SOP 篇目与章节）和建议方向，点「按 SOP 生成修复方案并提交审批」。
   - 「方案审批」页逐条看命令、预期效果、回滚命令、快照项和验收探针，以审批人陈默点「批准并执行」。执行区滚动显示每条命令的原始输出、执行前快照和验收结果，事故关闭。
3. **回滚幕：修不好就退回去（S06 + 演示变体 stale-tls-cert）**
   - 先复位，再点回滚幕的「注入」：端口配置被改错，同时 oa-web 的证书路径被悄悄改成不存在的旧文件（探针与诊断都看不到）。
   - 诊断、方案、审批照常走。执行后 /health 返回 500，验收不通过，系统按回滚命令自动退回执行前快照，事故标「已回滚，转人工复核」，并附证据包。
4. **收尾：成绩单**：打开「成绩单」页，逐项讲每个数字的口径与样本量，数字来自评测实跑。

## 架构

```
演示台（节点总览 / 场景控制区 / 事故 / 方案审批 / 成绩单）── 审批只在这里发生
        │
Agent 层：巡检 patrol → 诊断 diagnosis（按 SOP 取证）→ 方案 planner → 执行控制器 controller（确定性流程）
        │ 只经 MCP 调用
MCP 工具层（13 个工具，统一 ToolResult 信封）
        │                        │
模拟节点（只读观测）     执行安全层：审批门禁 → 命令安全过滤 → 执行前快照 → 执行通道（sim / ssh）→ 验收 → 回滚
                                         │ 只经 nodectl
数据层：事故/审计库（SQLite / MySQL / PostgreSQL，审计只追加）、SOP 本地检索索引（BM25）、节点状态文件
```

详细设计见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

需要 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/)。

```powershell
uv sync                                          # 建虚拟环境并安装依赖（dev 组含 MySQL / PostgreSQL 驱动）
uv run ops-agent-web                             # 演示台 http://127.0.0.1:8780/（离线可开）
uv run python scripts/inject_fault.py --scenario S01   # 命令行：复位后注入 S01；--reset 复位，--status 看状态
uv run python -m opsagent.agent.patrol          # 单次巡检（--loop 循环）
uv run python -m opsagent.agent.diagnosis run <事故号>  # 诊断；show <事故号> 查看结论
uv run ops-agent-remediate propose <事故号>       # 生成方案并提交审批；execute <方案号> 获批后执行；show <方案号>
uv run ops-agent-mcp                             # 以 stdio 方式启动 MCP 服务
uv run --env-file .env ops-agent-web             # 带本地配置启动（先把 .env.example 复制为 .env）
```

## 配置

全部配置走 `OPSAGENT_*` 环境变量，示例见 `.env.example`（只有假值），默认值在 `src/opsagent/config.py`。常用开关：

| 开关 | 取值 | 说明 |
|---|---|---|
| `OPSAGENT_DB_ENGINE` | `sqlite`（默认）/ `mysql` / `postgresql` | 事故/审计库引擎。切 MySQL / PostgreSQL 时设 `OPSAGENT_DB_HOST/PORT/NAME/USER/PASSWORD`，首次连接按 `schemas/<引擎>/incident_audit.sql` 自动建表 |
| `OPSAGENT_EXEC_CHANNEL` | `sim`（默认）/ `ssh` | 执行通道。`ssh` 需 `OPSAGENT_SSH_HOST/PORT/USER/KEY_PATH/KNOWN_HOSTS`；只用密钥登录，主机指纹必须预先登记 |
| `OPSAGENT_METRICS_SOURCE` | `local`（默认）/ `prometheus` | `metrics_query` 数据源；`prometheus` 时设 `OPSAGENT_PROMETHEUS_URL`，不可达直接报错、不回退 |
| `OPSAGENT_NOTIFY_CHANNEL` | `none` / `wecom` / `dingtalk` / `feishu` / `smtp` | 通知出口，发送失败只记日志与审计 |
| `OPSAGENT_MONITOR_SOURCE`、`OPSAGENT_CMDB_SOURCE` | `none` / `zabbix` / `nightingale`；`none` / `http` | 告警/资产与 CMDB 备接 |
| `OPSAGENT_APPROVAL_TIMEOUT_S` | 秒，默认 600 | 待批方案超时自动作废 |
| `OPSAGENT_WEBHOOK_TOKEN` | 字符串 | Webhook 告警入口令牌；演示台绑非回环地址时必须设 |

### 三引擎与本地实例

数据库驱动已在 dev 组。MySQL 需 8.0.16+；开了 binlog 时建触发器要 `log_bin_trust_function_creators=1`，或由 DBA 账号执行 DDL。PostgreSQL 需 16+。本地演示实例的起停方法如下，路径和口令换成你自己的，数据目录放在仓库外，只绑 127.0.0.1：

```powershell
# PostgreSQL 16（首次：initdb -D <PG数据目录> -U postgres -A scram-sha-256 --pwfile=<口令文件>，再建 opsagent 库与同名账号）
pg_ctl -D <PG数据目录> -o "-p 56432 -h 127.0.0.1" -l <日志文件> start
pg_ctl -D <PG数据目录> stop
# MySQL 8.4（首次：mysqld --initialize-insecure --datadir=<MySQL数据目录>，再建 opsagent 库与账号并授权 opsagent.*）
Start-Process mysqld -ArgumentList "--datadir=<MySQL数据目录>","--port=34406","--bind-address=127.0.0.1","--log-bin-trust-function-creators=1" -WindowStyle Hidden
mysqladmin -h 127.0.0.1 -P 34406 -u root -p shutdown
```

三引擎自检读这几个变量（口令只放本机环境，不进仓库）：`OPSAGENT_SELFCHECK_MYSQL=127.0.0.1:34406:opsagent`、`OPSAGENT_SELFCHECK_PG=127.0.0.1:56432:opsagent`，以及对应的 `OPSAGENT_SELFCHECK_MYSQL_PASSWORD`、`OPSAGENT_SELFCHECK_PG_PASSWORD`。

### SSH 通道

本机模拟节点 SSH 端点：`uv run ops-agent-sshd --port 2222 --host-key <主机私钥> --authorized-keys <公钥清单>`（只绑回环、只认公钥、只接 nodectl）。切真机：目标机装好本仓库并让 `nodectl` 可执行（或用 `OPSAGENT_SSH_NODECTL` 指向它），为执行账号放公钥，把主机指纹写进 `OPSAGENT_SSH_KNOWN_HOSTS` 指向的文件，再设 `OPSAGENT_EXEC_CHANNEL=ssh`。命令仍须先过审批与安全过滤，通道收到后会再独立复核一遍。SSH 模式下快照与探针的边界见「已知限制」。

### 企业接口

| # | 接口 | 档位 | 验证 |
|---|---|---|---|
| 1 | 事故/审计库 SQLite / MySQL / PostgreSQL | 真实现 | `db_engines_selfcheck.py`，本地 MySQL 8.4 与 PostgreSQL 16 实例 |
| 2 | Prometheus 指标查询 | 真实现 | `metrics_selfcheck.py`（模拟节点 `/metrics` 暴露器：`uv run python -m opsagent.nodes.exporter`） |
| 3 | Zabbix / 夜莺告警与资产 | 备接 | `integrations_selfcheck.py`，契约 `contracts/zabbix-api.json`、`contracts/nightingale-api.json` |
| 4 | 通用 Webhook 告警入口 `POST /api/webhook/alert` | 真实现 | `patrol_selfcheck.py` |
| 5 | 企业微信 / 钉钉 / 飞书机器人与 SMTP 通知 | 真实现 | `notify_selfcheck.py`，本地 mock 接收端 |
| 6 | CMDB 资产查询 | 备接 | `integrations_selfcheck.py`，契约 `contracts/cmdb-api.json` |
| 7 | SSH 执行通道 | 真实现 | `ssh_channel_selfcheck.py`，本地模拟节点 SSH 端点 |

**接 Zabbix / 夜莺**：在监控系统建只读 API 令牌（Zabbix 6.4+ API token；夜莺用户令牌），主机名与本系统节点名一致，或在告警上打 `opsagent_rule=<规则>` 标签以便与巡检去重合并；设 `OPSAGENT_MONITOR_SOURCE/URL/TOKEN`；`uv run python -m opsagent.integrations.monitor pull` 拉一次告警入库（走 Webhook 同一条去重路径），`assets` 看资产。可先用 `uv run python -m opsagent.integrations.mocks zabbix` 起 mock 演练。

**接 CMDB**：对端提供 `GET /api/v1/assets?hostname=<节点名>`（Bearer 令牌，字段见 `contracts/cmdb-api.json`），或在 `opsagent/integrations/cmdb.py` 改字段映射；设 `OPSAGENT_CMDB_SOURCE=http` 与 URL、令牌。诊断结论会带 `context.cmdb`，CMDB 不可达只记错误，不影响诊断。

## 评测与复跑

评测集 `content/eval/evalset.json`（v1.0.1）以 12 个故障场景 + 回滚幕为底，共 13 个用例，每个跑 3 次。评测集只登记用例和标准答案出处，并记下各标准答案源文件与评测集自身定义（用例、预期、次数、判定口径）的 SHA-256；开跑前逐个核对，并核对用例预期与场景、演示剧本一致，任何一处不符就拒绝运行。确有错题时，用 `uv run python -m opsagent.eval.evalset freeze --version <新版本> --reason "<理由>"` 留痕修订。

```powershell
uv run python scripts/run_eval.py                    # 全量一轮（39 次运行，约 3–4 分钟），落 results/history/，并刷新报告与本页成绩单
uv run python scripts/run_eval.py --cases S01,R01    # 试跑部分用例：只落 results/tmp/，不进成绩单
uv run python scripts/run_eval.py --publish-only     # 不跑，只按 results/history/ 重建正式报告与成绩单段
uv run python scripts/scorecard_selfcheck.py         # 三处同源校验 + 按明细重算指标
uv run python -m opsagent.eval.evalset check         # 只核对评测集冻结摘要
```

每一轮全量评测都留在 `results/history/`。正式口径由代码取最新一轮，报告里附各轮对照。

## 自检

```powershell
uv run python scripts/smoke_test.py             # MCP 服务、13 个工具、schema、DDL
uv run python scripts/nodes_selfcheck.py        # 模拟节点与探针
uv run python scripts/patrol_selfcheck.py       # 巡检、告警去重、Webhook 入口
uv run python scripts/sop_selfcheck.py          # SOP 检索
uv run python scripts/diagnosis_selfcheck.py    # 诊断 Agent 端到端（12 场景 + 反例）
uv run python scripts/metrics_selfcheck.py      # Prometheus 数据源
uv run python scripts/notify_selfcheck.py       # 通知出口
uv run python scripts/inject_selfcheck.py       # 故障注入器
uv run python scripts/remediation_selfcheck.py  # 处置闭环：全闭环、回滚幕、未批被拒、黑名单（含反斜杠穿越）、dismissed 拦回滚
uv run python scripts/db_engines_selfcheck.py   # 三引擎（需本地实例）
uv run python scripts/ssh_channel_selfcheck.py  # SSH 执行通道
uv run python scripts/integrations_selfcheck.py # Zabbix / 夜莺 / CMDB 契约测试
uv run python scripts/scorecard_selfcheck.py    # 成绩单三处同源
```

全部自检都在临时目录里跑，不碰仓库的 `var/`，不联网，也不需要模型额度。

## 已知限制

- **SSH 模式的边界**：切到 `ssh` 后，只有方案命令（执行与回滚）经 SSH 下发；执行前快照、验收探针和回滚后的快照比对仍读本机模拟节点状态。演示与自检里 SSH 端点作用的就是这份状态，所以结果一致。接真机前，要把这三项改成经通道调用的只读 nodectl 命令。
- **本地数据库实例只作演示**：三引擎自检用的 MySQL / PostgreSQL 是本机临时实例，只绑回环，口令只在本机环境；不是生产部署方案。
- **不调用模型**：诊断与方案生成都是确定性规则，所以成绩单的模型调用、token 与成本如实为 0。审计表与对账视图已留好 `llm_call` 的 token 与成本列，`OPSAGENT_MAX_TOKENS_PER_INCIDENT` 目前没有调用方。
- **评测里的审批等待不代表真人**：评测运行器以审批人演示角色在方案提交后立即批准（审计 `via=eval`），审批等待只反映程序间隔。
- **评测环境**：数字来自本机模拟节点。场景与 SOP 由本项目自造，评测集只覆盖这 12 个场景与回滚幕，不代表真实生产环境的表现。
- `incident_note` 工具仍是接口桩：转人工证据包由诊断直接写库。
- 命令安全过滤宁可多拦：配置值以反斜杠开头或含 `..` 路径段（例如正则 `"\d+"`）也会被当作路径越界拦下。
- 已批准的方案没有执行时限：延迟很久才执行时，提案期采集的回滚原值可能过时。
- Prometheus 模式的「持续 5 分钟」判定没有校验首末点的时间跨度；SMTP 加密连接未显式传默认 SSL 上下文。接真系统前要补。

## 文档

- [架构设计](docs/architecture.md)
- [踩过的坑（一页版）](docs/pitfalls.md)
- [评测报告](results/eval-report.md)

数据均为虚构，仅做演示用途。
