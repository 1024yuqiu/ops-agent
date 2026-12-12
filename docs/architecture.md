# ops-agent 架构设计

> 适用版本：处置闭环、执行侧四项企业接口、评测运行器与成绩单。本文随开发更新，只写现状与计划，不留历史版本。
> 全部数据为合成数据；运行环境只有本机（演示时为一次性沙箱机）上的进程级模拟节点。

## 1. 技术选型

| 选择 | 理由 |
|---|---|
| Python 3.11+ | Agent、MCP、SQLite、HTTP 服务一门语言写完；标准库够用，单机可跑。 |
| uv 管理环境与依赖 | 一条 `uv sync` 建好虚拟环境，`uv.lock` 锁版本，换沙箱机可原样复现。 |
| 官方 MCP Python SDK `mcp`（2.x，`MCPServer`） | 工具函数的类型注解直接生成输入/输出 JSON Schema；同时支持 stdio 与 Streamable HTTP。锁 `<3`，因为 2.x 与 1.x（FastMCP）API 不兼容，大版本升级要人工评估。 |
| pydantic 2 | 工具输入输出模型；参数校验在协议边界完成，例如回滚命令为空白的方案、带未知字段的探针直接被拒。MCP SDK 本身依赖它，显式声明只为锁住直接使用的大版本。 |
| SQLite 3.38+（标准库 `sqlite3`） | 事故记录与审计日志单文件存储，重置演示就是删库重建；内置 JSON 函数做字段级 JSON 校验。 |
| 标准库 `http.server` 做演示台后端（计划） | 单页 + 少量 JSON 接口，不值得引 Web 框架。若后续需要推送（SSE）再评估。 |
| `jsonschema`（仅 dev 组） | 只在自检与测试中校验场景文件，运行期不依赖。 |

运行期直接依赖只有 `mcp` 与 `pydantic`。SOP 检索选了纯标准库的本地词法检索（BM25），不引入向量库与嵌入模型，见第 11 节。

## 2. 目录布局

```
ops-agent/
├── pyproject.toml / uv.lock     依赖与入口（ops-agent-mcp）
├── .env.example                 配置示例（只有假值）
├── README.md
├── docs/
│   ├── architecture.md          本文
│   └── pitfalls.md              踩过的坑（一页版）
├── schemas/
│   ├── scenario.schema.json     故障场景定义 schema（含标准答案字段）
│   └── incident_audit.sql       事故/审计库 DDL
├── content/                     合成数据（只读输入）
│   ├── scenarios/               12 个故障场景（含标准答案）
│   ├── demo/                    演示剧本（两幕的场景与变体）
│   ├── eval/                    评测集 evalset.json（第 17 节）
│   └── sop/                     14 篇 SOP
├── scripts/
│   ├── smoke_test.py            冒烟自检（配置、MCP 服务与工具、schema、DDL、SOP 模板）
│   ├── nodes_selfcheck.py       模拟节点与观测面自检（探针、查询、落盘重启，临时目录里跑）
│   ├── patrol_selfcheck.py      巡检 / 告警去重 / Webhook 入口自检（临时目录里跑，见第 10 节）
│   └── diagnosis_selfcheck.py   诊断 Agent 端到端自检（注入 → 巡检 → 诊断 → 断言，临时目录里跑，见第 12 节）
├── src/opsagent/
│   ├── config.py                配置加载（环境变量 + 默认值）
│   ├── console/                 演示台（Web 单页）
│   ├── agent/                   Agent 层：patrol（巡检）/ alerts（告警规则与 Webhook 校验）/ incident_cli / diagnosis（诊断入口与引擎）/ playbooks（按 SOP 取证的规则）/ diag_types / mcp_client / controller
│   ├── mcp_server/              MCP 工具层：server / registry / models / tools/*
│   ├── services/                工具背后的服务层：observe（节点、指标、日志、配置）
│   ├── store/                   数据层：db（SQLite）/ incidents（告警与事故写入）/ diagnoses（诊断结论落库与查询）/ sop_index（SOP 本地检索）
│   ├── nodes/                   模拟节点层：model / baseline / store / series / probe / simulator / injector
│   ├── eval/                    评测运行器：evalset / runner / metrics / report（第 17 节）
│   └── safety/                  执行安全层：command_filter / snapshot
├── results/                     评测结果：eval-report.md / .json（正式口径）、history/（每轮全量评测）
└── var/                         运行期数据：事故库、节点状态（var/nodes/<node_id>/state.json）、快照、索引，不进仓库
```

`content/` 与 `src/` 分开：场景与 SOP 是数据，后续单由「易」档开发批量撰写，不碰代码。`var/` 全部可删，删了再跑即是干净的演示环境。

## 3. 分层职责与交互

```
            ┌──────────────────────────── 演示台（console）───────────────────────────┐
            │ 节点状态墙 │ 事故时间线 + 对账视图 │ 诊断/方案/审批区 │ 成绩单 │ 演示控制台 │
            └──────┬──────────────────────────────┬────────────────────────┬──────────┘
          读状态/审计 │                     审批（批准/拒绝） │              注入/重置 │
                   ▼                              ▼                        ▼
┌──────── Agent 层（agent）────────┐        事故/审计库 ◀──────────── 故障注入器（nodes.injector）
│ patrol → diagnosis → controller │         （store.db）
└───────────────┬─────────────────┘              ▲
        只经 MCP 调用 │                             │ 写审计
                   ▼                              │
┌──────────── MCP 工具层（mcp_server）──────────────┴──┐
│ 观测 │ SOP 检索 │ 方案/审批查询 │ 执行/验收 │ 事故记录 │
└──┬───────────┬──────────────────────┬──────────────┘
   │ 只读       │ 检索                   │ 一切执行
   ▼           ▼                       ▼
模拟节点     SOP 向量索引        执行安全层（safety：命令过滤 → 快照 → 执行/回滚）
（nodes）   （store.vector）                    │
   ▲                                          │ 只经 nodectl
   └──────────────────────────────────────────┘
```

| 层 | 职责 | 交互约束 |
|---|---|---|
| 演示台 | 展示节点、事故、对账、成绩单；承载审批动作；一键注入/重置 | 审批只在这里发生；MCP 层没有「批准」工具 |
| Agent 层 | patrol：巡检/告警接入、分级、同源去重、开事故。diagnosis：按告警规则定候选 SOP → 按 SOP 排查步骤逐项调只读工具取证 → 根因与证据链（第 12 节，确定性规则，不调模型）；再加带回滚的方案生成。controller：审批后快照、执行、验收、回滚的确定性流程 | 只经 MCP 调用取数，不直连节点状态；流程顺序写死在代码里，不让 LLM 临场决定；读不到场景标准答案 |
| MCP 工具层 | 13 个工具，统一返回 `ToolResult` 信封（status / tool / data / message） | 执行类工具只做校验与封装，动作转交执行安全层；工具清单由 registry 在启动时与任务书核对 |
| 数据层 | 事故/审计 SQLite、SOP 向量索引、节点指标与日志文件 | 审计表只追加（触发器禁止改删）；对账视图是成本与耗时数字的唯一来源 |
| 模拟节点层 | 4 台模拟节点（hq-app-01、hq-db-01、prod-app-01、ci-01），每台一个状态文件 `var/nodes/<node_id>/state.json`；健康探针、指标/日志/配置读取；故障注入器（后续单）按场景改状态并存注入记录 | 不连真实服务器；不起真实进程，服务、端口、磁盘容量都是状态文件里的模拟值 |
| 执行安全层 | 命令黑名单过滤、执行前快照、回滚与恢复校验 | 任何执行必经此层；没有关闭开关，没有演示后门 |

**审批门禁的两道校验**：`exec_step_run` 在服务端查方案状态，非 `approved` 直接返回 `status=rejected` 并写审计 `exec_denied`；通过后再过命令过滤，命中写 `filter_blocked`。幂等按步计：同一 `plan_id + step_no` 只许执行一次，执行器先查审计再动手，库里 `ux_audit_exec_once` 唯一索引兜底。

**快照随方案走**：`plan_propose` 的每步可带 `snapshot_keys`，执行控制器在执行该步前据此调 `snapshot_save`，审批人在方案卡上能看到要快照哪些配置项。

**MCP 返回的 `isError` 与 `status`**：协议层 `isError=true` 只表示参数校验失败或服务异常；门禁拒绝、过滤拦截都是 `isError=false` + `status=rejected`。Agent 侧按 `status` 分支。

**统一信封的理由**：门禁拒绝、过滤拦截、参数错误、骨架占位都要「结构化地说不」。用一个 `status` 字段表达，Agent 侧只写一套分支；审计日志的 `tool_status` 也直接取这个值。

**治理属性登记在工具元数据里**：每个工具注册时带 MCP 标准注解（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint=false`）和自定义 `_meta`（`opsagent/requires_approval`、`opsagent/module`、`opsagent/phase`），客户端和自检脚本都能读到「哪个工具需审批」。

## 4. 13 个工具的落点

| 工具 | 模块 | 需审批 | 实现阶段 | 实现时依赖 |
|---|---|---|---|---|
| node_list | `mcp_server/tools/observe.py` → `services/observe.py` | 否 | 已实现 | nodes.probe 健康探针；事故库只读（未闭环事故号） |
| metrics_query | `mcp_server/tools/observe.py` → `services/observe.py` | 否 | 已实现 | 节点状态文件里的指标序列 |
| logs_query | `mcp_server/tools/observe.py` → `services/observe.py` | 否 | 已实现 | 节点状态文件里的日志行 |
| config_get | `mcp_server/tools/observe.py` → `services/observe.py` | 否 | 已实现 | 节点状态文件里的配置项 |
| sop_search | `mcp_server/tools/knowledge.py` | 否 | 已实现 | store.sop_index（本地 BM25） |
| sop_get_doc | `mcp_server/tools/knowledge.py` | 否 | 已实现 | content/sop |
| plan_propose | `mcp_server/tools/plan.py` → `safety/executor.py` | 否（仅生成方案） | 已实现 | store.remediation（incidents.plan_json）、提交时命令过滤 |
| approval_status | `mcp_server/tools/plan.py` → `safety/executor.py` | —（查询） | 已实现 | store.remediation（超时作废） |
| snapshot_save | `mcp_server/tools/execution.py` → `safety/executor.py` | 否（方案内强制） | 已实现 | safety.snapshot |
| exec_step_run | `mcp_server/tools/execution.py` → `safety/executor.py` | **是** | 已实现 | 审批状态校验 → safety.command_filter → safety.channel（sim / ssh）→ nodectl |
| rollback_run | `mcp_server/tools/execution.py` → `safety/executor.py` | 否（原审批范围内） | 已实现 | safety.snapshot、safety.command_filter、safety.channel |
| verify_check | `mcp_server/tools/execution.py` → `services/verify.py` | 否 | 已实现 | nodes 探针接口 |
| incident_note | `mcp_server/tools/incident.py` | 否（仅记录） | 评测与成绩单 | store.db（incidents.handoff_json、audit_log） |

方案/执行类 6 个工具在处置闭环阶段接实（见第 14 节）；`incident_note` 仍是接口桩：参数按 schema 校验，返回 `status=not_implemented`、`data=null`。SOP 类 2 个工具读真实 SOP（见第 11 节）。观测类 4 个工具已读真实的模拟节点状态，返回结构沿用第 1 单定版；定版之外只有三处向后兼容的扩充：`NodeId` 校验由 `^node-\d+$` 放宽为 `^[a-z][a-z0-9-]*$`（设定集的节点名是 hq-app-01 这类），`MetricName` 枚举增加 SOP 用到的 `worker_busy`、`mem_rss_mb`、`log_bytes`、`log_rate_mb_per_min`，`metrics_query` 增加可选入参 `scope`（SOP 里的 `--service`、`--volume`、`--file`）。

## 5. 数据设计

### 5.1 故障场景（`schemas/scenario.schema.json`）

必填标准答案字段：`scenario_id`、`fault_type`、`root_cause`、`auto_fixable`、`expected_fix_actions`、`verify_probes`、`sop_refs`，另加必填 `title`。可选：`root_cause_keywords`（第 6 章根因程序化判定用）、`target_node`、`injection`（注入器动作与参数）、`notes`。

结构约束直接写进 schema：可自动修场景的每个预期动作都必须带非空回滚命令；不可自动修场景只能放人工建议动作。示例：`content/scenarios/S01-disk-full.json`。

场景文件只给故障注入器和评测运行器读，诊断 Agent 拿不到（它只能经 MCP 调用，而 MCP 没有读场景的工具）。

### 5.2 SOP 模板（`content/sop/_TEMPLATE.md`）

单行键值 front matter（`doc_id`、`title`、`fault_types`、`auto_fix_allowed` 等，零依赖可解析）+ 五个固定二级标题：适用症状 → 排查步骤 → 处置命令 → 风险提示 → 回滚方法。向量库按二级标题切片，片段带 `doc_id` 与 `section`，`sop_search` 的返回字段即由此而来。

### 5.3 事故/审计库（`schemas/incident_audit.sql`）

- `incidents`：一事故一行，覆盖发现来源、严重度、同源去重键、状态机、诊断结论与证据链、方案全文、审批四要素（审批人、理由、提交时间、决定时间）、快照、执行时间、验收结果、回滚与恢复、转人工证据包、注入记录关联、全程时间线。
  - 同源去重：部分唯一索引保证同一去重键未闭环时只有一条事故。只有 `resolved`（修好）和 `dismissed`（人工关闭或注入器复位）算闭环；`rolled_back`、`handoff`、审批被拒或作废时故障仍在，若算闭环，巡检会对同一故障反复开单、反复回滚。
  - CHECK 兜底：拒绝必须带非空理由；转人工证据包至少有概述与根因判断；关闭时间不早于发现时间（按 `julianday` 比较）；`fault_type` 与场景 schema 同一枚举。`updated_at` 由触发器维护。
- `audit_log`：一动作一行，覆盖工具调用（名称、参数、结果状态、完整返回）、模型调用（模型、输入/输出 token、折算成本与单价出处、完整输入输出原文）、耗时、方案步骤、命令原文、退出码、原始 stdout/stderr、过滤命中规则、审批决定与理由。触发器禁止 UPDATE、DELETE 和 `INSERT OR REPLACE` 覆盖（REPLACE 默认不触发 DELETE 触发器，需单独拦）。
- `v_incident_ledger`：对账视图，每事故一行汇总全程耗时、审批等待、模型调用次数、token、成本、执行步数、拦截次数。成绩单、评测报告、README 的数字都从这里取。库里没有节点状态表，「节点红了却没有未闭环事故」的漏单比对由评测与成绩单阶段的对账页把本视图与 `node_list` 实时结果在应用层对齐。

方案在处置闭环阶段之前先以 JSON 存在 `incidents.plan_json`。若处置闭环阶段需要同一事故多版方案（被拒后重提），再拆独立 `plans` 表。

## 6. 配置约定

- 全部配置走 `OPSAGENT_*` 环境变量，`src/opsagent/config.py` 统一读取，每项有默认值，非法值启动即报错（`ConfigError`）。
- 不解析 `.env` 文件；本地用 `uv run --env-file .env ...` 注入，沙箱机用 systemd `EnvironmentFile` 注入。
- 凭据只有 `OPSAGENT_LLM_API_KEY` 一项，只从环境变量读，不进 `repr`、不写日志；`.env.example` 只给假值。
- 网络监听默认只绑 `127.0.0.1`。MCP 服务没有认证层，`streamable-http` 传输绑定非回环地址时配置加载直接报错。
- 配置与 `schemas/`、`content/` 按仓库根目录定位，项目以源码检出 + `uv sync`（可编辑安装）方式运行，不打 wheel 分发。

## 7. 后续各阶段往哪里填

| 阶段 | 主要改动位置 |
|---|---|
| 模拟节点与故障注入后续单 | `content/sop/` 14 篇正文（已完成）；模拟节点、健康探针与观测类 4 个工具（已完成，见第 9 节）；`nodes/injector.py` 与 nodectl；`console/` 空架子；`store/vector.py` 灌数据脚本 |
| 巡检与诊断 | `agent/patrol.py`（巡检与告警接入已完成，见第 10 节；「持续 N 分钟」类条件待按多次探针结果判定）；`sop_search`、`sop_get_doc` 2 个工具已接实（巡检与诊断阶段第 2 单）；`agent/diagnosis.py` 诊断 Agent 已完成（巡检与诊断阶段第 3 单，见第 12 节），审计写入 `tool_call` / `diagnosis_concluded` |
| 处置闭环 | `safety/`（难档）；`agent/controller.py`（难档）；`plan_propose`、`approval_status`、`snapshot_save`、`exec_step_run`、`rollback_run`、`verify_check` 6 个工具接实；演示台审批页 |
| 评测与成绩单 | 评测运行器 `src/opsagent/eval/`、评测集 `content/eval/evalset.json`、`results/eval-report.md` 与同源 JSON、演示台成绩单页（已完成，见第 17 节）；待做：`incident_note` 接实、对账视图上屏、单事故 token 上限（`OPSAGENT_MAX_TOKENS_PER_INCIDENT`，接入模型调用时启用） |
| 演示与上线 | 演示视频；上线部署 |

## 8. 模拟节点与故障注入之后接沙箱部署

1. 沙箱机：一次性 Linux 云主机或本地虚拟机，只跑本仓库，不存放其他系统的数据与凭据；模型凭据用专用、可随时吊销的 key。
2. 部署：`git clone` → `uv sync --frozen`（按 `uv.lock` 原样复现）→ 写 `/etc/ops-agent.env`（从 `.env.example` 复制改值）。
3. 进程：systemd 拉起演示台与 Agent 进程；MCP 服务默认 stdio，由 Agent 进程以子进程拉起，不对外开端口。若需让外部 MCP 客户端接入，切 `OPSAGENT_MCP_TRANSPORT=streamable-http`，仍只绑 `127.0.0.1`，经 SSH 隧道或反向代理（加认证）访问。
4. 模拟节点：3–4 个节点进程同由 systemd 管理，工作目录在 `var/nodes/`，以低权限专用用户运行，nodectl 只能改各自工作目录。
5. 对外：只公开演示台，经反向代理加 HTTPS 与访问口令；演示台不暴露 MCP 执行接口。
6. 重置与销毁：一键重置 = 停进程 → 删 `var/` → 重新初始化；演示季结束直接销毁沙箱机。

## 9. 模拟节点与健康探针（模拟节点与故障注入阶段第 5 单）

### 9.1 状态文件

每台节点一个文件 `var/nodes/<node_id>/state.json`（UTF-8 无 BOM，LF）。正文除 `metrics`、`logs` 外缩进排版，指标一条序列一行、日志一条一行，方便直接打开核对。模型见 `nodes/model.py`（pydantic，`extra=forbid`，字段多一个少一个都报错）。

| 字段 | 内容 |
|---|---|
| `node_id` / `role` / `description` / `hosted_systems` | 节点名、角色（app / db-sim / ci）、说明、承载系统 |
| `services` | 服务清单：名、类型、状态（running / exited / stopped / failed）、运行时端口与 pid、运行账号、健康检查路径、是否 TLS、日志文件、线程池大小、内存上限、最近一次退出（信号或退出码） |
| `volumes` | 数据卷：挂载点、容量（模拟配额）、当前使用率、SMART 状态与重分配扇区数 |
| `certs` / `cert_store` | 服务在用证书（名称、到期日）；证书库里的替换证书（store_id、到期日、有效状态） |
| `log_files` | 日志文件的属主服务、最近一次轮转结果 |
| `jobs` / `backups` / `dependencies` / `files` | 计划任务（周期、上次/下次运行）、备份任务（最近结果）、外部依赖（可达性）、关键文件（校验和是否一致） |
| `config` / `config_aliases` | 配置项（平铺的点分键）；别名表（`pool.size`、`timeout_ms` 指向该节点的主服务） |
| `metrics` | 指标序列，见下 |
| `logs` | 模拟日志行：时间、级别、来源文件、正文，最多保留 2000 行 |

指标按**变化事件**存：`metrics[键] = [[时间, 值], ...]`，某时刻的值是不晚于它的最后一个事件。键是 `指标名`（节点级）或 `指标名@对象`（对象为服务名、卷名、日志文件路径）。查询时在时间窗内等步长取样（≤60 分钟每分钟一点，更长约 60 点），再并入窗口内的每个事件时刻，短促的尖峰不会被步长漏掉。故障注入只需追加几个事件就能画出「磁盘从 10 分钟前开始写满」的曲线。

两条约定：
- 服务的 `port`、`pool_size`、`mem_limit_mb` 是**运行时实际值**，`config` 里同名配置项是**配置文件里写的值**。平时相等；端口配置被改错但服务还没重启时两者不同，这正是 S06 场景需要的状态。
- 状态只经 `NodeState` 的写方法改（`set_metric`、`set_config`、`add_log`、`set_service_state`），`set_service_state` 会同步写好存活、端口、健康检查码、耗时等派生指标，状态与指标不自相矛盾。

### 9.2 存储与重启

- 读：每次从磁盘读最新文件，不缓存。MCP 服务、故障注入器、巡检以后是不同进程，各自改完对方马上可见。
- 写：`NodeStore.update(node_id, change)` 在 `var/nodes/.lock`（独占创建的锁文件，60 秒视为残留）内读 → 改 → 写临时文件 → `os.replace` 原子替换，不会写出半截文件。
- 初始化：`ensure_initialized()` 只给缺文件的节点写健康基线，已有状态绝不覆盖；工具层每次调用都会先确保初始化，所以冷启动后第一次 `node_list` 就是四台全绿。`reset()` 才会覆盖，由调用方（评测与成绩单阶段的「一键重置」）负责确认。
- 坏文件：不是合法 JSON 或字段不合模型，抛 `NodeStateError`，工具层返回 `status=error`，`node_list` 里该节点标 `unknown`；不会悄悄重建，免得把故障现场当成「没初始化」冲掉。
- 基线可复现：随机数种子固定为节点名，同一时刻生成的基线逐字相同。基线只含稳态数据，不含任何故障关键词。
- 节点数量：`OPSAGENT_NODE_COUNT` 取 3 时只启用前 3 台（不含 ci-01）。

### 9.3 健康探针（`nodes/probe.py`）

结论三档：`healthy`（无 warning 及以上）、`degraded`（有 warning）、`down`（有 critical）。`info` 级只记录，不影响结论。`node_list` 每次现场探测，不健康时 `message` 逐台写明原因。探针只判断此刻的值，「持续 N 分钟」这类时长条件由巡检与诊断阶段按多次探针结果判定。

| 规则 | 条件 | 级别 | 出处 |
|---|---|---|---|
| 服务未运行 | state ≠ running | critical | SOP-02 |
| 端口不可连 | 运行中服务 port_open = 0 | critical | |
| 健康检查无响应 | http_status = 0 | critical | SOP-03 |
| 健康检查报错 | http_status ≥ 500 / 其他非 200 | critical / warning | SOP-01 |
| 健康检查慢 | response_ms ≥ 2000 | warning | |
| 线程池占满 | worker_busy ≥ pool.size（仅有健康检查路径的服务） | warning | SOP-03 |
| CPU | cpu_pct ≥ 85 / ≥ 95 | warning / critical | SOP-04 |
| 内存 | mem_used_pct ≥ 85 / ≥ 95 | warning / critical | SOP-05 |
| 磁盘 | 任一卷使用率 ≥ 90 / ≥ 95 | warning / critical | SOP-01 |
| SMART | 任一卷 SMART ≠ PASSED | critical | S09 |
| 连接数 | conn_count ≥ 上限的 90% / 用满（仅数据库节点） | warning / critical | SOP-10 |
| 证书 | 剩余 ≤ 0 天 / 1–14 天 | critical / info | SOP-11 |
| 日志轮转 | 任一日志文件最近一次轮转结果 ≠ ok | warning | SOP-13 |
| 计划任务 | `scheduler.jobs.<名>.enabled` 为 false | warning | SOP-09 |
| 备份任务 | 最近一次结果 ≠ ok | warning | SOP-12 |
| 外部依赖 | 依赖不可达 | warning | S10 |
| 关键文件 | 校验和与记录不一致 | critical | S11 |

### 9.4 观测类工具的行为

- `metrics_query`：带 `scope` 取该对象；不带时有节点级序列用节点级（`cpu_pct`、`mem_used_pct`、`conn_count`），否则按指标含义汇总各对象（磁盘取最满的卷、进程存活与端口取最小值、健康检查码任一无响应即 0、响应耗时与忙线程取最大值、内存与日志大小求和）。`http_status` 为 0 表示无响应。对象不存在时返回 `status=error` 并列出可用对象。
- `logs_query`：关键字不区分大小写，匹配日志正文；超过 `limit` 时保留最近的 `limit` 行并置 `truncated`。
- `config_get`：键先按原样查，再查别名表，再补 `service.` 前缀（`saas-api.timeout_ms` 即 `service.saas-api.timeout_ms`）。找不到不算错误：`status=ok`、`value=null`，`message` 说明。`source` 按键前缀归到配置文件（`conf/<服务>.yaml`、`conf/logging.yaml`、`conf/scheduler.yaml` 等）。
- 未知节点、坏状态文件一律 `status=error`，不抛协议错误；参数格式不合（节点 id 含空格、指标名不在枚举内）仍由 MCP 参数校验拒绝。

## 10. 巡检、告警去重与 Webhook 入口（巡检与诊断阶段第 1 单）

### 10.1 结构

| 模块 | 职责 |
|---|---|
| `agent/patrol.py` | 巡检器：对全部节点 `NodeStore.load` + `probe.evaluate`，按规则生成告警并落库。单次（默认）与循环（`--loop`）两种模式。只读节点，不调用任何写状态的方法 |
| `agent/alerts.py` | 探针结论 → 告警（按规则名分组）；Webhook 载荷校验（`parse_webhook`） |
| `store/incidents.py` | 告警/事故的最小写入路径（`IncidentStore`）：去重落库、确认、关闭；只读列表 `list_incidents` 给演示台用 |
| `agent/incident_cli.py` | 事故 `list / ack / close` 命令行（演示台事故页只读，不加按钮） |
| `console/app.py` | `POST /api/webhook/alert`；`GET /api/incidents` 带告警计数、首次/最近发现时间、证据摘要、生命周期 |

不改 DDL：告警不另建表，一个告警 = 一行 `incidents`（`dedup_key = "<节点>:<规则>"`，`alert_count` 记次数），规则名、标题、首次/最近发现时间、证据摘要放 `evidence_json`（`items` 与 MCP `EvidencePack.evidence` 同形 `{kind, ref, summary}`），首次发现时间同时是 `detected_at`。每次告警都写 `audit_log`：新建记 `alert_received` + `incident_opened`，合并记 `alert_deduped`，确认记 `note`，关闭记 `incident_closed`。

命令：

```powershell
uv run python -m opsagent.agent.patrol                 # 单次巡检（跑一遍就退出）
uv run python -m opsagent.agent.patrol --loop          # 循环，间隔 OPSAGENT_PATROL_INTERVAL_S；--interval / --max-runs 可覆盖
uv run python -m opsagent.agent.incident_cli list      # 事故列表；ack <事故号>；close <事故号> --reason "..."
uv run python scripts/patrol_selfcheck.py              # 自检
```

### 10.2 告警规则与级别

- 规则名 = 探针原因的 `code`（`disk_high`、`service_not_running` 等），不改探针。同一节点同一规则下的多个命中对象（如两个卷、三个服务）合成一条告警，证据逐个对象一条，含命中的指标值（如「卷 data 使用率 98%（告警线 90%）」）。
- 探针 `info` 级（证书 14 天内到期预警）不出告警。
- 级别：探针 `critical` → 告警 `critical`（库内 `critical`），`warning` → `warning`（库内 `major`，因 DDL 枚举没有 warning）。一条告警含多个对象时取最高。

### 10.3 去重口径

| 项 | 规定 |
|---|---|
| 去重键 | 节点 + 规则名（Webhook 的规则名先去首尾空白、合并连续空白、转小写）。不同节点、不同规则一律不合并；巡检与 Webhook 同键的告警合并到同一事故 |
| 时间窗 | `OPSAGENT_ALERT_DEDUP_WINDOW_S`，默认 1800 秒，命令行 `--window` 可覆盖 |
| 合并 | 同键有未闭环事故，且新发现时刻 − 最近发现时刻 ≤ 时间窗：`alert_count + 1`，最近发现时间刷新，证据换成最新一次，级别只升不降。窗口按最近发现滑动，持续触发一直合并 |
| 超窗 | 间隔超过时间窗（故障消失又复现、巡检停过很久）：旧事故保持原状态等人处理，去重键改为 `<原键>#retired:<事故号>` 退出去重，另开新事故 |
| 已闭环 | `resolved` / `dismissed` 的事故不参与合并，再触发就是新事故 |
| 一轮巡检 | 同一（节点, 规则）只计一次，连跑两遍巡检计数各 +1，事故条数不变 |
| 并发 | 查找与写入在同一个 `BEGIN IMMEDIATE` 事务内，跨线程、跨进程串行；DDL 的部分唯一索引兜底 |

### 10.4 生命周期

不新增状态枚举，复用既有状态：

| 展示 | 库内 `status` | 怎么到达 |
|---|---|---|
| 新建 | `open` | 巡检或 Webhook 开单 |
| 已确认 | `diagnosing` | `incident_cli ack`；诊断 Agent 之后从此态接手 |
| 已关闭 | `dismissed`（人工关闭，写 `closed_at` 与理由；方案执行中 `executing` 与验收未通过 `verifying` 的事故不许人工关闭，等验收关闭或自动回滚结束）；`resolved` 留给验收通过的自动修复 | `incident_cli close --reason` |

`awaiting_approval` 等后续状态展示为「处置中」。复位故障后，巡检不会自动关闭既有事故（节点转绿但事故仍为新建），需人工关闭。

### 10.5 Webhook 告警入口（企业接口 #4）

`POST /api/webhook/alert`，JSON 载荷：

| 字段 | 要求 |
|---|---|
| `node` | 必填，已知节点号 |
| `rule` / `title` | 至少填一个。`rule` 是规则名（去重用），缺省取 `title` |
| `level` | 必填，`critical` 或 `warning`（不分大小写） |
| `description` | 必填，作为第一条证据 |
| `evidence` | 可选，字符串数组或 `{kind, ref, summary}` 数组，最多 20 条 |

返回：新建 `201`，并入已有事故 `200`，body 为 `{incident_id, created, deduped, alert_count, node_id, rule, level, status}`。错误：`400` 请求体空/不是合法 JSON，`401` 令牌缺失或错误，`403` 未绑回环地址且未配令牌，`413` 超过 64 KB，`415` Content-Type 不是 `application/json`，`422` 字段校验失败（`errors` 数组一次列全）。

安全：要求 `application/json`（浏览器跨站表单发不出）；设了 `OPSAGENT_WEBHOOK_TOKEN` 则必须带 `Authorization: Bearer <令牌>`；没设令牌时只在服务绑回环地址时开放。载荷只作数据入库，落库用参数化 SQL，页面用 `textContent` 渲染。

## 11. SOP 本地检索（巡检与诊断阶段第 2 单）

`sop_search` 是**本地词法检索**，纯标准库，不调任何外部服务，不下载模型。返回的 `score` 是 BM25 分数，**只用于同一次查询内的排序**，不是概率，也不能跨查询比较，与其他作品的向量相似度无可比性。

- **切块**：每篇 SOP 按二级标题（适用症状 / 排查步骤 / 处置命令 / 风险提示 / 回滚方法）切；某一章超过 600 字时按行再切。块带 `doc_id`、篇名、章节标题；front matter 与模板注释不入块（`related_scenarios` 等字段不参与检索）。共 14 篇、84 块。
- **分词**：中文取相邻双字（bigram，单字成段取单字），英文与数字按词、转小写，`log.rotate.enabled` 这类标识符按非字母数字切开。篇名与章节标题也参与打分。
- **打分**：BM25，k1=1.5、b=0.75。
- **索引**：`<data_dir>/sop_index.json`（默认 `var/`，已在 gitignore）。里面存 SOP 源文件摘要；索引缺失、损坏或 SOP 变了，`sop_search` 自动重建。`uv run python scripts/build_sop_index.py` 一键重建，源文件不变则产物一致。
- **`sop_get_doc`**：直接读 `content/sop/` 原文返回（含 front matter），`doc_id` 不存在时 `status=error`，`message` 给出可用范围。为此入参校验由正则放宽为非空字符串，由工具返回结构化错误。
- 自检：`scripts/sop_selfcheck.py`。

## 12. 诊断 Agent（巡检与诊断阶段第 3 单）

确定性流程，不接任何外部模型，跑通不依赖网络与额度。诊断代码里没有场景编号，不读场景定义，不直读节点状态文件，只经 MCP 只读工具取数（`agent/mcp_client.py` 以子进程 + stdio 拉起本仓库的 MCP 服务）。

### 12.1 模块

| 模块 | 职责 |
|---|---|
| `agent/diagnosis.py` | 服务层入口 `DiagnosisService`（`diagnose_incident` / `diagnose_node`）、编排引擎 `DiagnosisEngine`、命令行 |
| `agent/playbooks.py` | 告警规则 → 候选假设表（`RULE_HYPS`）、node_list 探针原因解析、11 个按 SOP 排查步骤取证的 playbook |
| `agent/diag_types.py` | 工具调用（含重试、同参数复用、连续失败计数）、证据、判定项、假设的数据结构 |
| `store/diagnoses.py` | 诊断落库与查询（只用既有两张表与枚举） |
| `console/app.py`、`static/app.js` | `GET /api/incidents` 带诊断摘要；`GET /api/incidents/<事故号>` 返回诊断全文；事故页 `/incidents?id=<事故号>` 只读展示 |

### 12.2 流程

1. 接单：读事故（节点、规则、告警时间）。只有 `open` / `diagnosing` 可诊断；`open` 推进到 `diagnosing`（生命周期「已确认」），写审计 `note`（event=diagnosis_started）。
2. 现场：`node_list` 取该节点此刻的全部探针原因，按探针原文格式解析成症状（规则名 + 对象）。
3. 报错原文：`logs_query` 取近 1 小时 ERROR/WARN 行（去重）。
4. 检索：`sop_search`，query = 告警原文 + 报错原文 + 指标名。
5. 定候选：`RULE_HYPS[规则]`；检索前 3 名命中的篇目若有对应 playbook，补进候选。
6. 取证：每个候选按对应 SOP 的排查步骤调工具，每一步写一条判定（pass / fail / unknown）。先做症状复现闸门，告警现象此刻看不到记 `not_reproduced`；SOP 根因判定那一步的条件全部成立才 `confirmed`；条件不全记 `inconclusive` 并写明缺什么。
7. 关联：节点上没被已确认根因解释的其余症状，也按其规则取证。两个以上互不解释的根因同时成立，判为多故障并发（`multi_fault`），按 SOP-14 转人工。
8. 结论：`confirmed`（根因已定）/ `insufficient_evidence`（证据不足、无法定根因，列缺失项，按 SOP-14 转人工）/ `no_anomaly`（节点健康且告警现象全部未复现，不下根因、不处置）。
9. 落库（见 12.4）。

工具调用：传输层异常重试，单次最多 3 次；工具明确返回的错误不重试。连续失败满 3 次即中止，结论为证据不足并转人工（SOP-14「诊断工具连续 3 次调用失败」）。

### 12.3 证据链结构

每条证据（`evidence[]`）：

| 字段 | 含义 |
|---|---|
| `id` | E1、E2… |
| `kind` | probe（node_list）/ metric / log / config / sop |
| `tool`、`call_id`、`audit_id` | 来源工具、本次诊断内的调用序号、审计行号 |
| `node_id`、`args` | 节点与调用参数原样 |
| `values` | `[{path, value, op}]`：工具返回里的取值路径与当时取到的值；`op=contains` 用于 node_list 的 message 与 SOP 正文 |
| `excerpt` | 关键值或日志原文摘录 |
| `step` | 对应的 SOP 排查步骤，如 `SOP-01 排查步骤 1` |
| `stance` | supports（支持结论）/ refutes（排除某方向）/ context（背景） |

回溯：按 `audit_id` 取审计行的 `tool_result_json`（工具返回原文），按 `values[].path` 重放，值必须相等（或包含）。`hypotheses[].checks[]` 是逐步判定，带 SOP 原文首句（取自 `sop_get_doc`）与证据编号。结论其余字段：`root_cause`、`fault_type`（场景同一枚举）、`excluded`、`missing`、`sop_refs`（篇目、章节、用途、检索名次、章节是否在原文中存在）、`disposition`（`auto_fix` / `handoff` / `none`、引用的 SOP 处置章节、转人工依据、执行前须核验的前提、建议人工动作；不含可执行方案，方案生成在处置闭环阶段）、`confidence`（level、说明、依据、缺口：只读工具查不到的 SOP 步骤如实列出）。

### 12.4 落库口径（不改 DDL、不加枚举）

- 每次工具调用尝试一行 `audit_log`：`tool_call`，actor `diagnosis_agent`，trace_id = 诊断号，带工具名、参数、状态、返回原文、耗时。
- 结论一行 `audit_log`：`diagnosis_concluded`，`payload_json` 是完整结论，这是诊断结论的正本；多次诊断各留一版，展示取最新。
- 事故表只写摘要列：`fault_type`、`root_cause`、`sop_refs_json`、`auto_fixable`。`evidence_json` 不动：它归巡检/告警，同源告警合并时会整体刷新。
- 建议方向为转人工：事故推进到 `handoff`，`handoff_json` 写证据包（与 MCP `EvidencePack` 同形），`closed_at` 记落档时间，另写一行 `handoff` 审计。其余结论事故停在 `diagnosing`（可自动修的等处置闭环阶段生成方案；未见异常的由人工关闭）。
- 转人工的事故不再诊断（SOP-14：转人工后 Agent 不再处理）。诊断期间事故被人工改了状态，结论只记审计，不改事故表。
- 转人工证据包由诊断直接写库：`incident_note` 工具仍是接口桩（评测与成绩单阶段接实），届时改为经该工具提交。

### 12.5 评测口径（转人工 / 自动修的分母）

口径说明：S05（配置项被误改）以 SOP 为准。SOP-07 排查步骤 2 规定「没有变更记录的改动视为未授权变更，转人工」，SOP-14 同口径，所以 S05 的 `auto_fixable` 为 `false`，归转人工类。后续评测按此计算：

- 转人工类：场景数据里 `auto_fixable=false` 的场景，S05 计入。转人工正确率的分母按此口径算。
- 可自动修类：只含 `auto_fixable=true` 的场景，S05 不计入。修复成功率的分母按此口径算。
- `diagnosis_selfcheck.py` 对两类同等硬断言：转人工类建议方向必须是 `handoff` 且事故状态为 `handoff`，可自动修类建议方向必须是 `auto_fix`。方向与场景标记不一致即失败，不再放行。
### 12.6 命令

```powershell
uv run python -m opsagent.agent.diagnosis run INC-20261211-0001                  # 对事故跑诊断（或 uv run ops-agent-diagnose run ...）
uv run python -m opsagent.agent.diagnosis run --node hq-app-01 --rule disk_high  # 不建事故，节点 + 规则
uv run python -m opsagent.agent.diagnosis show INC-20261211-0001 --json          # 查看最近一次结论
uv run python scripts/diagnosis_selfcheck.py                                      # 端到端自检（12 场景 + 反例）
```

## 13. Prometheus 数据源与通知出口（巡检与诊断阶段第 4 单）

两个企业接口：`metrics_query` 可切到 Prometheus 取数（企业接口 #2），事故事件可推到企业微信 / 钉钉 / 飞书 / SMTP（企业接口 #5）。两者都默认关闭，不开不影响第 1–3 单的任何口径。

### 13.1 模块

| 模块 | 职责 |
|---|---|
| `nodes/exporter.py` | 模拟节点 /metrics 暴露器：标准库 `http.server`，一个进程暴露全部节点，每次抓取现读状态文件，只读不缓存；默认监听 `127.0.0.1:9108` |
| `services/prometheus.py` | `PrometheusMetrics`：把 `metrics_query` 参数翻译成 PromQL，经 Prometheus HTTP API 取数，返回与本地模式同形的 `MetricResult` |
| `notify.py` | `Notifier`：四个通道一个发送接口，由 `OPSAGENT_NOTIFY_CHANNEL` 选择 |
| `config.py` | 新增 `OPSAGENT_METRICS_SOURCE`、`OPSAGENT_PROMETHEUS_*`、`OPSAGENT_NOTIFY_*`、`OPSAGENT_SMTP_*`（默认值见 `.env.example`） |

### 13.2 指标数据源

- 开关：`OPSAGENT_METRICS_SOURCE=local`（默认，读节点状态文件）或 `prometheus`。切换只影响 `metrics_query`，返回结构两种模式一致，调用方无感。
- 序列命名：`opsagent_<指标名>{node="<节点>"[,scope="<对象>"]}`；节点级序列没有 `scope` 标签；另有 `opsagent_exporter_node_readable{node}` 标示状态文件是否可读。
- 取数：`/api/v1/query_range`，窗口与步长同本地（`series.step_for`，≤60 分钟 1 分钟一点）。`scope` 为空时先取节点级序列，没有就把各对象序列按 `series.AGGREGATORS` 汇总（max / min / sum；健康检查码任一无响应即 0，否则取最大）。`scope` 非空时按与本地相同的规则匹配对象（完整一致，或日志文件不带扩展名的文件名一致）。
- 无效读数：值为 NaN / Inf 的点丢弃；丢弃后一个点也没有，按「没取到点」处理。
- 没取到点：抛 `MetricNotFound`，工具返回 `status=error`，并用 `/api/v1/query` 列出该节点该指标现有的对象。
- 不可达、HTTP 错误、`status != success`、返回体不是预期 JSON：抛 `PrometheusError`，工具返回 `status=error`。不回退本地，不返回空序列冒充成功。
- 与本地模式的差别：Prometheus 只保存被抓取之后的数据，窗口里早于首次抓取的时段没有点；本地模式的序列是状态文件里的完整历史。

### 13.3 通知出口

- 触发点接在 store 层，不改告警与诊断口径：`IncidentStore.raise_alert` 新建事故后发 `incident_opened`（并入已有事故不发）；`DiagnosisStore.conclude` 把事故推进到 `handoff` 后发 `handoff`。
- 只发摘要（事故号、节点、规则、级别、摘要或根因，各段截断），不发证据全文。
- 通道：wecom 与 dingtalk、feishu 为机器人 Webhook（钉钉、飞书支持加签与关键词），smtp 为 UTF-8 纯文本邮件（可选 STARTTLS / SSL 与登录）。
- 失败口径：任何发送异常都吞在 `notify()` 内，只写日志与审计（`audit_log` note，`event=notify_sent` / `notify_failed`），不影响主流程；错误文本里的 Webhook 地址、密钥、SMTP 密码会被抹掉；发送带超时。
- 自检：`scripts/metrics_selfcheck.py`（开关、暴露器、查询形状、不可达不回退，本地假 API）、`scripts/notify_selfcheck.py`（四通道 payload、本地 mock 接收、触发点、失败不影响主流程）。

## 14. 处置闭环

诊断结论为「可自动修」的事故走闭环；转人工类（S05、S09–S12）诊断后停在 handoff，`propose` 直接拒绝，不进闭环。流程顺序写死，不用模型决定。

### 14.1 模块

| 模块 | 职责 |
|---|---|
| `agent/planner.py` | 方案生成：按诊断的处置 SOP（`disposition.sop`）与取证事实（`disposition.facts`）出逐条命令 + 预期效果 + 回滚命令 + 快照项 + 验收探针。先经 `sop_get_doc` 核对「处置命令」「回滚方法」两章存在；SOP 写死的参数（内存上限 2048M、pool-reset 超时 30s）从原文取；回滚命令要写回的原值经 `config_get` 现查。任一步给不出回滚命令整份方案不生成。回滚顺序按 SOP 回滚方法表（步骤号升序 = forward，如 SOP-06；否则逆序） |
| `agent/controller.py` | 执行控制器：approval_status → snapshot_save → exec_step_run 逐步 → verify_check → 不通过 / 执行异常 rollback_run。只经 MCP |
| `agent/remediation.py` | 服务层与命令行 `ops-agent-remediate propose / execute / show / auto` |
| `safety/executor.py` | 执行安全层（`ExecutionGate`）：6 个工具背后的实现，审批门禁、幂等、顺序、快照前置、命令过滤、回滚与快照比对、证据包 |
| `safety/command_filter.py` | 命令安全过滤：黑名单（规范化文本 + 原文双匹配，20 条规则）→ 危险模式（shell 元字符）→ 只许 `nodectl --node <方案节点>`、nodectl 认得的命令、不越出工作目录（posix 与原文词元都查；正斜杠、反斜杠及混用都算路径分隔；拦绝对路径、盘符、`\` 开头与 UNC、`..` 段；百分号编码解码后再查）。没有关闭开关 |
| `safety/snapshot.py` | 执行前快照：方案 snapshot_keys 的配置原值 + 节点状态指纹；回滚后逐项比对 |
| `safety/channel.py` | 执行通道（企业接口 #7）：`sim`（进程内 nodectl）/ `ssh`（paramiko，密钥登录、RejectPolicy 强校验主机指纹）。只收执行安全层签发的 HMAC 票据，收到后独立复核命令过滤与方案审批状态。边界：快照、验收与回滚比对仍读本机模拟节点状态，真机需把它们改为经通道的只读 nodectl 命令 |
| `nodes/nodectl.py` | 节点命令行：SOP 处置/回滚命令的语法与效果；失败命令不落盘（先在副本上试执行） |
| `nodes/sshd.py` | 模拟节点 SSH 端点：只绑回环、只认公钥、只接 exec 且只认 nodectl |
| `services/verify.py` | 验收探针：场景 schema 的全部探针类型 + `node_rule_clear` / `node_healthy`（复跑健康探针） |
| `store/remediation.py` | 方案、审批、快照、执行、验收、回滚落库（只用既有两表与枚举，列映射见模块说明） |
| `console/app.py`、`static/approvals.html` | 审批页：方案卡、批准 / 驳回（驳回必填理由）、执行与审计逐条原始输出；批准后后台跑执行控制器 |

### 14.2 门禁与留痕

- 未批（pending / rejected / expired）：exec_step_run 与 snapshot_save 都拒绝，写 `exec_denied`；待批超过 `OPSAGENT_APPROVAL_TIMEOUT_S` 在 approval_status / 审批 / 执行时自动作废，写 `approval_expired`。
- 提交时：每条命令与回滚命令先过滤，命中写 `filter_blocked`（stage=propose），方案不落库；没有验收探针的方案拒收。
- 执行时：再过滤一遍（审批后方案被篡改也拦），命中写 `filter_blocked` + `exec_aborted`；非零退出写 `exec_aborted`，后续步骤拒绝。
- 幂等：同一方案同一步只执行一次。动手前在库里占位（审计 note，event=exec_claimed，整库写锁内先查后写，跨主机也只有一个调用能占到），占位后执行过、正在执行或上次中断未落结果的步骤一律不再执行；`<data_dir>/locks/<plan_id>.lock` 让同机的快照与执行串行，`ux_audit_exec_once` 兜底。须按顺序、须先存快照。
- 验收：`verify_check(plan_id)` 只按审批过的方案探针判定（调用方传的探针不算数），在全部步骤成功后写 `verify`；通过事故 resolved，同节点、同故障类型、规则已被复跑探针确认不再点亮的关联事故一并关闭（审计写依据）。方案可声明 SOP 写明允许暂留的症状（如 SOP-05 止血后节点内存告警），不进复跑探针，审批卡上可见。
- 回滚：只在原审批范围内、只做一次、事故须在执行中（含执行异常）或验收未通过（resolved、dismissed、handoff 等一律拒绝并写 `exec_denied`）；只回滚执行成功的步骤（失败那一步 nodectl 不落盘，残留由快照比对写回），按回滚顺序执行回滚命令（同样过滤、走通道、逐条写 `rollback`），配置仍与快照不符按快照值写回（审计 `step_no` 留空，`payload.event=restore_from_snapshot`），再比对；回滚中途异常后重试，已成功的回滚命令不重放；事故 `rolled_back`、`rollback_restored`、`handoff_json` 证据包（执行输出、未通过探针、回滚输出、建议人工动作），通知出口发「已回滚」。
- SSH 通道：连接失败（含连接超时、指纹不符、认证失败）退出码 255；命令已发出但结果没读回（读超时或会话中断）退出码 124，表示远端是否执行完不确定，回滚时按「已执行」处理，照样执行该步的回滚命令。

### 14.3 演示剧本

`content/demo/demo-script.json`（演示专用配置，不改场景与标准答案）：主幕 S01；回滚幕 S06 + 变体 `stale-tls-cert`（注入时把 `service.oa-web.tls.cert` 改成不存在的旧文件，探针与诊断看不到；恢复端口重启后 /health 500，验收失败回滚）。

## 15. 事故/审计库三引擎（处置闭环阶段，企业接口 #1）

`store/sql.py` 是适配层：业务代码只写一种 SQL（`?` 占位），适配层按引擎换占位符、抹平行类型；引擎差异只有时间排序、JSON 取值、写事务加锁（SQLite `BEGIN IMMEDIATE` / MySQL `GET_LOCK` / PostgreSQL `pg_advisory_xact_lock`）与自增主键取回。`IncidentStore`、`DiagnosisStore`、`RemediationStore`、演示台读接口、通知审计、`node_list` 的未闭环事故都经它。

DDL：`schemas/incident_audit.sql`（SQLite 正本，未改）、`schemas/mysql/incident_audit.sql`（8.0.16+）、`schemas/postgresql/incident_audit.sql`（16+）。同样的列、枚举、CHECK、只追加触发器与对账视图；MySQL 没有部分唯一索引，用 `ux_*` 虚拟生成列 + 唯一索引表达（读接口不外露）。首次连接自动迁移，已建则跳过。

## 16. 告警/资产与 CMDB 备接（处置闭环阶段，企业接口 #3、#6）

`integrations/monitor.py`（Zabbix JSON-RPC、夜莺 HTTP API → `IncidentStore.raise_alert`，与 Webhook 同一条去重路径）、`integrations/cmdb.py`（按节点名查资产，诊断服务出结论后写 `context.cmdb`，不参与判定）、`integrations/mocks.py`（按 `contracts/*.json` 校验请求的本地 mock）。默认全关。

## 17. 评测运行器与成绩单

| 模块 | 职责 |
|---|---|
| `content/eval/evalset.json` | 评测集：13 个用例（S01–S12 + 回滚幕 R01 = S06 + `stale-tls-cert`）、每个 3 次、判定口径（judging）、各标准答案源文件的 SHA-256（LF 归一）。标准答案正本仍是场景文件与演示剧本，评测集不复制答案 |
| `eval/evalset.py` | 读取与核对；`freeze --version --reason` 留痕修订（版本号递增、理由必填、写入 errata） |
| `eval/runner.py` | 逐用例逐次全程真跑：临时目录复位 → 注入 → 一轮巡检 → 每起事故诊断（MCP 子进程）→ 可修类方案、以审批人演示角色批准（审计 `via=eval`）、执行控制器；转人工类核对 handoff 与证据包；用场景 `verify_probes` 与执行前快照独立复核；读对账视图。异常的那次照样记录、按失败计 |
| `eval/metrics.py` | 只从逐次明细算指标：检测率、诊断正确率、处置闭环通过率、转人工正确率、SOP top-1 / top-3、回滚成功率、回滚幕复现率、每单成本（对账视图 llm_call token 与成本）、全程耗时 / 审批等待 / 每次运行耗时（均值与最近秩分位数）。每个指标带样本量与口径文字，展示用的 `display` 字符串在这里生成 |
| `eval/report.py` | 落盘与渲染：`results/history/<run_id>.json/.md` 每轮都留；`results/eval-report.json/.md` = history 最新一轮 + 各轮对照（代码按 run_id 时间序取，不手选）；README 成绩单段（标记之间）与演示台 `GET /api/scorecard` 都由同一份 JSON 渲染 |
| `scripts/run_eval.py` | 命令行：全量一轮进 history 并刷新三处；`--cases` 试跑只落 `results/tmp/`；`--publish-only` 只重建 |
| `scripts/scorecard_selfcheck.py` | 同源自检：评测集摘要一致、至少两轮全量、正式 = 最新、按明细重算指标逐项相同、报告 / README / 接口逐字同源、成绩单页带虚构标注 |

评测固定口径：SQLite 事故库、`sim` 执行通道、本地指标、通知与外部接入全关，与调用方环境变量无关。判定全部程序化（根因关键词、故障类型、探针、快照比对），不用模型当裁判。
