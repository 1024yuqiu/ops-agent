-- ops-agent 事故/审计数据库 DDL 草案（SQLite 3.38+，需 JSON 函数）
-- 版本 1：两张表——incidents（事故记录）、audit_log（审计日志），外加一张对账视图。
-- 时间一律存 UTC 的 ISO 8601 文本（如 2026-12-11T13:05:42.120Z）；比较先过 julianday()，不按文本比。
-- 覆盖任务书第 3 章第 15 项：每次事故的模型调用、token、耗时、审批记录、命令与原始输出全量落审计日志。
-- 对账视图每事故一行汇总状态、成本与耗时；与节点实时状态（node_list）的比对在应用层做（四期），
-- 用于发现「节点红了却没有未闭环事故」的漏单。演示「一键重置」= 删库后重跑本文件。
-- 方案（plan）在三期前先以 JSON 存在 incidents.plan_json；三期如需多版本方案再拆独立表。

PRAGMA user_version = 1;

-- ============================================================
-- 事故记录：一起故障一行，从告警发现到关闭/回滚/转人工。
-- ============================================================
CREATE TABLE IF NOT EXISTS incidents (
    incident_id            TEXT PRIMARY KEY
                           CHECK (incident_id GLOB 'INC-*'),          -- 如 INC-20261211-0001
    node_id                TEXT NOT NULL,                             -- 故障节点，如 hq-app-01
    source                 TEXT NOT NULL
                           CHECK (source IN ('patrol', 'alert')),     -- 巡检发现 / 告警触发
    severity               TEXT NOT NULL
                           CHECK (severity IN ('critical', 'major', 'minor', 'info')),
    dedup_key              TEXT NOT NULL,                             -- 同源去重键：节点 + 告警指纹
    alert_count            INTEGER NOT NULL DEFAULT 1 CHECK (alert_count >= 1),  -- 合并进本事故的同源告警数
    status                 TEXT NOT NULL DEFAULT 'open'
                           CHECK (status IN (
                               'open',               -- 已开单
                               'diagnosing',         -- 诊断中
                               'awaiting_approval',  -- 方案待审批
                               'executing',          -- 执行中
                               'verifying',          -- 验收中
                               'resolved',           -- 验收通过，已关闭
                               'rolled_back',        -- 已回滚，转人工复核
                               'handoff',            -- 不可自动修，已落转人工记录
                               'approval_rejected',  -- 方案被拒（理由见 approval_reason）
                               'approval_expired',   -- 审批超时作废
                               'dismissed'           -- 人工复核后关闭，或故障注入器复位后关闭
                           )),

    -- 诊断结论
    fault_type             TEXT                                       -- 诊断判定的故障类型，与场景 schema 的 fault_type 同一枚举
                           CHECK (fault_type IN (
                               'disk_full', 'process_killed', 'config_error', 'process_hang',
                               'cert_expired', 'permission_denied', 'cron_disabled', 'conn_exhausted', 'memory_leak',
                               'disk_hardware', 'dependency_down', 'data_corrupted', 'multi_fault'
                           )),
    root_cause             TEXT,                                      -- 根因表述
    evidence_json          TEXT CHECK (evidence_json IS NULL OR json_valid(evidence_json)),  -- 证据链（指标/日志/配置/SOP 出处）
    sop_refs_json          TEXT CHECK (sop_refs_json IS NULL OR json_valid(sop_refs_json)),  -- 引用的 SOP 篇目，如 ["SOP-01"]
    auto_fixable           INTEGER CHECK (auto_fixable IN (0, 1)),    -- 诊断判定是否可自动修；未判定为 NULL

    -- 方案与审批（审批动作只发生在演示台审批页）
    plan_id                TEXT CHECK (plan_id IS NULL OR plan_id GLOB 'PLAN-*'),
    plan_json              TEXT CHECK (plan_json IS NULL OR json_valid(plan_json)),  -- 方案全文：逐步命令、预期效果、回滚命令、快照项
    approval_state         TEXT CHECK (approval_state IN ('pending', 'approved', 'rejected', 'expired')),
    approver               TEXT,                                      -- 审批人（演示角色名）
    approval_reason        TEXT,                                      -- 拒绝/作废理由
    approval_requested_at  TEXT,                                      -- 方案提交审批时间
    approval_decided_at    TEXT,                                      -- 审批完成时间（批准/拒绝/作废）

    -- 执行、验收与回滚
    snapshot_id            TEXT,                                      -- 执行前快照
    executed_at            TEXT,                                      -- 方案首步开始执行时间（逐步幂等由 audit_log 唯一索引兜底）
    verify_passed          INTEGER CHECK (verify_passed IN (0, 1)),
    verify_result_json     TEXT CHECK (verify_result_json IS NULL OR json_valid(verify_result_json)),  -- 逐项探针结果
    rolled_back            INTEGER NOT NULL DEFAULT 0 CHECK (rolled_back IN (0, 1)),
    rollback_restored      INTEGER CHECK (rollback_restored IN (0, 1)),  -- 回滚后是否恢复到快照状态

    -- 转人工
    handoff_json           TEXT CHECK (handoff_json IS NULL OR json_valid(handoff_json)),  -- 证据包：概述、根因判断、已查证据、已排除项、建议人工动作

    -- 评测关联（只给评测运行器对答案用；诊断 Agent 不直连本库）
    injection_id           TEXT,                                      -- 对应的故障注入记录

    -- 时间线
    detected_at            TEXT NOT NULL
                           CHECK (julianday(detected_at) IS NOT NULL),  -- 告警/巡检发现时间（全程耗时起点）
    closed_at              TEXT,                                      -- 关闭/回滚完成/转人工落档时间（全程耗时终点）
    created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    -- 拒绝必须填理由（不许空白）
    CHECK (approval_state <> 'rejected' OR length(trim(coalesce(approval_reason, ''))) > 0),
    -- 转人工必须带证据包，且至少有概述与根因判断
    CHECK (status <> 'handoff' OR (
        handoff_json IS NOT NULL
        AND length(trim(coalesce(json_extract(handoff_json, '$.summary'), ''))) > 0
        AND json_extract(handoff_json, '$.root_cause') IS NOT NULL
    )),
    -- 按实际时刻比较，避免毫秒位数不同的文本比较误判
    CHECK (closed_at IS NULL OR julianday(closed_at) >= julianday(detected_at))
);

-- 同源去重：同一去重键在未闭环期间只允许一条事故。
-- 只有 resolved（修好）与 dismissed（人工关闭/复位）算闭环。rolled_back、handoff、审批被拒或作废时故障仍在，
-- 若把它们算作闭环，下一轮巡检会对同一故障反复开单、反复诊断回滚。
CREATE UNIQUE INDEX IF NOT EXISTS ux_incidents_open_dedup
    ON incidents (dedup_key)
    WHERE status NOT IN ('resolved', 'dismissed');

CREATE INDEX IF NOT EXISTS ix_incidents_node_status ON incidents (node_id, status);
CREATE INDEX IF NOT EXISTS ix_incidents_plan ON incidents (plan_id);

-- 自动维护 updated_at（调用方显式改了 updated_at 时不覆盖）。
CREATE TRIGGER IF NOT EXISTS trg_incidents_touch
AFTER UPDATE ON incidents
FOR EACH ROW WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE incidents SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE incident_id = NEW.incident_id;
END;

-- ============================================================
-- 审计日志：只追加，一个动作一行。可按 incident_id 逐字复盘一单。
-- ============================================================
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    incident_id     TEXT REFERENCES incidents (incident_id),         -- 系统级事件（注入、重置）可为空
    trace_id        TEXT,                                            -- 一轮处置/一次 Agent 运行的关联 id
    actor           TEXT NOT NULL
                    CHECK (actor IN (
                        'patrol',           -- 巡检/告警接入
                        'diagnosis_agent',  -- 诊断 Agent
                        'controller',       -- 执行控制器
                        'safety',           -- 执行安全层（过滤、快照、回滚）
                        'approver',         -- 审批人（演示角色）
                        'oncall',           -- 值班人（演示角色）
                        'injector',         -- 故障注入器
                        'evaluator',        -- 评测运行器
                        'system'            -- 重置等系统动作
                    )),
    event_type      TEXT NOT NULL
                    CHECK (event_type IN (
                        'alert_received', 'incident_opened', 'alert_deduped',
                        'tool_call', 'llm_call', 'diagnosis_concluded',
                        'plan_submitted', 'approval_decided', 'approval_expired',
                        'filter_blocked', 'exec_denied', 'snapshot_saved', 'exec_step', 'exec_aborted',
                        'verify', 'rollback', 'handoff', 'note', 'incident_closed',
                        'fault_injected', 'fault_reset', 'demo_reset'
                    )),

    -- MCP 工具调用（event_type = tool_call 时填）
    tool_name        TEXT,
    tool_args_json   TEXT CHECK (tool_args_json IS NULL OR json_valid(tool_args_json)),
    tool_status      TEXT CHECK (tool_status IN ('ok', 'not_implemented', 'rejected', 'error')),
    tool_result_json TEXT CHECK (tool_result_json IS NULL OR json_valid(tool_result_json)),  -- 工具返回的完整结果（逐字复盘用）

    -- 模型调用（event_type = llm_call 时填）：成本按所用模型公开单价折算，不许手填
    model           TEXT,
    tokens_in       INTEGER CHECK (tokens_in >= 0),
    tokens_out      INTEGER CHECK (tokens_out >= 0),
    cost_usd        REAL CHECK (cost_usd >= 0),
    pricing_ref     TEXT,                                            -- 折算所用单价的出处与日期
    request_text    TEXT,                                            -- 发给模型的完整输入（逐字复盘用）
    response_text   TEXT,                                            -- 模型完整输出

    -- 耗时（工具调用、模型调用、执行步骤通用）
    duration_ms     INTEGER CHECK (duration_ms >= 0),

    -- 方案、审批与执行
    plan_id         TEXT,
    step_no         INTEGER CHECK (step_no >= 1),
    command         TEXT,                                            -- 实际执行或被拦截的命令原文
    exit_code       INTEGER,
    stdout          TEXT,                                            -- 原始输出，不截断
    stderr          TEXT,
    filter_rule     TEXT,                                            -- 命中的黑名单规则（filter_blocked 时必填）
    snapshot_id     TEXT,
    decision        TEXT CHECK (decision IN (
                        'approved', 'rejected', 'expired',          -- 审批
                        'blocked', 'denied',                        -- 安全过滤拦截 / 未批准拒绝执行
                        'passed', 'failed'                          -- 验收
                    )),
    reason          TEXT,                                            -- 审批理由、拦截原因、失败原因

    payload_json    TEXT CHECK (payload_json IS NULL OR json_valid(payload_json)),  -- 其余结构化细节

    CHECK (event_type <> 'llm_call' OR (model IS NOT NULL AND tokens_in IS NOT NULL AND tokens_out IS NOT NULL)),
    CHECK (event_type <> 'tool_call' OR tool_name IS NOT NULL),
    CHECK (event_type <> 'filter_blocked' OR (command IS NOT NULL AND filter_rule IS NOT NULL)),
    CHECK (event_type <> 'exec_step' OR (plan_id IS NOT NULL AND step_no IS NOT NULL AND command IS NOT NULL)),
    CHECK (event_type <> 'approval_decided' OR (decision IS NOT NULL AND decision IN ('approved', 'rejected'))),
    CHECK (decision <> 'rejected' OR length(trim(coalesce(reason, ''))) > 0)
);

CREATE INDEX IF NOT EXISTS ix_audit_incident_ts ON audit_log (incident_id, ts);
CREATE INDEX IF NOT EXISTS ix_audit_event ON audit_log (event_type, ts);
CREATE INDEX IF NOT EXISTS ix_audit_plan_step ON audit_log (plan_id, step_no);

-- 幂等兜底：同一方案同一步只许有一条执行记录。
CREATE UNIQUE INDEX IF NOT EXISTS ux_audit_exec_once
    ON audit_log (plan_id, step_no)
    WHERE event_type = 'exec_step';

-- 审计只许追加：禁止改、禁止删、禁止用 INSERT OR REPLACE 覆盖已有行。重置演示数据靠删库重建。
-- （REPLACE 删除旧行时默认不触发 DELETE 触发器，所以单独拦截主键已存在的插入。）
CREATE TRIGGER IF NOT EXISTS trg_audit_no_replace
BEFORE INSERT ON audit_log
FOR EACH ROW WHEN NEW.audit_id IS NOT NULL AND EXISTS (SELECT 1 FROM audit_log WHERE audit_id = NEW.audit_id)
BEGIN
    SELECT RAISE(ABORT, 'audit_log 只许追加，禁止覆盖已有行');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log 只许追加，禁止 UPDATE');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log 只许追加，禁止 DELETE');
END;

-- ============================================================
-- 对账视图：每起事故一行，对齐状态、成本与两段耗时（全程 / 审批等待）。
-- 成绩单与评测报告的成本、耗时数字都从这里汇总，不手填。
-- ============================================================
CREATE VIEW IF NOT EXISTS v_incident_ledger AS
SELECT
    i.incident_id,
    i.node_id,
    i.status,
    i.severity,
    i.fault_type,
    i.auto_fixable,
    i.plan_id,
    i.approval_state,
    i.verify_passed,
    i.rolled_back,
    i.detected_at,
    i.closed_at,
    ROUND((julianday(i.closed_at) - julianday(i.detected_at)) * 86400.0, 3)                       AS total_seconds,
    ROUND((julianday(i.approval_decided_at) - julianday(i.approval_requested_at)) * 86400.0, 3)  AS approval_wait_seconds,
    COUNT(CASE WHEN a.event_type = 'llm_call' THEN 1 END)                                         AS llm_calls,
    COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.tokens_in END), 0)                    AS tokens_in,
    COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.tokens_out END), 0)                   AS tokens_out,
    ROUND(COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.cost_usd END), 0), 6)           AS cost_usd,
    COUNT(CASE WHEN a.event_type = 'exec_step' THEN 1 END)                                        AS exec_steps,
    COUNT(CASE WHEN a.event_type = 'filter_blocked' THEN 1 END)                                   AS filter_blocks
FROM incidents AS i
LEFT JOIN audit_log AS a ON a.incident_id = i.incident_id
GROUP BY i.incident_id;
