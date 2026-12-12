-- ops-agent 事故/审计数据库 DDL —— MySQL 8.0.16+ 译本（企业接口 #1）
-- 正本是 schemas/incident_audit.sql（SQLite）。本文件与正本同构：同样两张表 + 对账视图，列名、枚举、约束、
-- 「审计只追加」触发器一一对应；只在 MySQL 没有的语法处换等价写法（见各处注释）。版本 1。
-- 时间仍存 UTC ISO 8601 文本（固定宽度毫秒，如 2026-12-11T13:05:42.120Z），与正本、应用层同一口径。
-- 语句之间用「-- @@」分隔行隔开（触发器体内有分号），由 opsagent.store.sql 逐条执行；全部语句可重复执行。
-- 数据均为虚构，仅做演示用途。

-- @@
CREATE TABLE IF NOT EXISTS incidents (
    incident_id            VARCHAR(64) NOT NULL PRIMARY KEY,
    node_id                VARCHAR(64) NOT NULL,
    source                 VARCHAR(16) NOT NULL,
    severity               VARCHAR(16) NOT NULL,
    dedup_key              VARCHAR(255) NOT NULL,
    alert_count            INT NOT NULL DEFAULT 1,
    status                 VARCHAR(32) NOT NULL DEFAULT 'open',

    fault_type             VARCHAR(32),
    root_cause             TEXT,
    evidence_json          LONGTEXT,
    sop_refs_json          TEXT,
    auto_fixable           TINYINT,

    plan_id                VARCHAR(64),
    plan_json              LONGTEXT,
    approval_state         VARCHAR(16),
    approver               VARCHAR(128),
    approval_reason        TEXT,
    approval_requested_at  VARCHAR(32),
    approval_decided_at    VARCHAR(32),

    snapshot_id            VARCHAR(64),
    executed_at            VARCHAR(32),
    verify_passed          TINYINT,
    verify_result_json     LONGTEXT,
    rolled_back            TINYINT NOT NULL DEFAULT 0,
    rollback_restored      TINYINT,

    handoff_json           LONGTEXT,
    injection_id           VARCHAR(64),

    detected_at            VARCHAR(32) NOT NULL,
    closed_at              VARCHAR(32),
    created_at             VARCHAR(32) NOT NULL DEFAULT (CONCAT(LEFT(DATE_FORMAT(UTC_TIMESTAMP(3), '%Y-%m-%dT%H:%i:%s.%f'), 23), 'Z')),
    updated_at             VARCHAR(32) NOT NULL DEFAULT (CONCAT(LEFT(DATE_FORMAT(UTC_TIMESTAMP(3), '%Y-%m-%dT%H:%i:%s.%f'), 23), 'Z')),

    -- 正本的部分唯一索引（WHERE status NOT IN ('resolved','dismissed')）在 MySQL 里用生成列 + 唯一索引表达：
    -- 闭环事故的生成列为 NULL，唯一索引不约束 NULL。
    ux_open_dedup_key      VARCHAR(255) GENERATED ALWAYS AS
                           (CASE WHEN status NOT IN ('resolved', 'dismissed') THEN dedup_key END) VIRTUAL,

    CONSTRAINT ck_incidents_id CHECK (incident_id LIKE 'INC-%'),
    CONSTRAINT ck_incidents_source CHECK (source IN ('patrol', 'alert')),
    CONSTRAINT ck_incidents_severity CHECK (severity IN ('critical', 'major', 'minor', 'info')),
    CONSTRAINT ck_incidents_alert_count CHECK (alert_count >= 1),
    CONSTRAINT ck_incidents_status CHECK (status IN (
        'open', 'diagnosing', 'awaiting_approval', 'executing', 'verifying', 'resolved',
        'rolled_back', 'handoff', 'approval_rejected', 'approval_expired', 'dismissed')),
    CONSTRAINT ck_incidents_fault_type CHECK (fault_type IN (
        'disk_full', 'process_killed', 'config_error', 'process_hang',
        'cert_expired', 'permission_denied', 'cron_disabled', 'conn_exhausted', 'memory_leak',
        'disk_hardware', 'dependency_down', 'data_corrupted', 'multi_fault')),
    CONSTRAINT ck_incidents_evidence_json CHECK (evidence_json IS NULL OR JSON_VALID(evidence_json)),
    CONSTRAINT ck_incidents_sop_refs_json CHECK (sop_refs_json IS NULL OR JSON_VALID(sop_refs_json)),
    CONSTRAINT ck_incidents_auto_fixable CHECK (auto_fixable IN (0, 1)),
    CONSTRAINT ck_incidents_plan_id CHECK (plan_id IS NULL OR plan_id LIKE 'PLAN-%'),
    CONSTRAINT ck_incidents_plan_json CHECK (plan_json IS NULL OR JSON_VALID(plan_json)),
    CONSTRAINT ck_incidents_approval_state CHECK (approval_state IN ('pending', 'approved', 'rejected', 'expired')),
    CONSTRAINT ck_incidents_verify_passed CHECK (verify_passed IN (0, 1)),
    CONSTRAINT ck_incidents_verify_json CHECK (verify_result_json IS NULL OR JSON_VALID(verify_result_json)),
    CONSTRAINT ck_incidents_rolled_back CHECK (rolled_back IN (0, 1)),
    CONSTRAINT ck_incidents_restored CHECK (rollback_restored IN (0, 1)),
    CONSTRAINT ck_incidents_handoff_json CHECK (handoff_json IS NULL OR JSON_VALID(handoff_json)),
    -- 正本 julianday(detected_at) IS NOT NULL：这里要求固定格式的 UTC ISO 8601 文本
    CONSTRAINT ck_incidents_detected_at CHECK (detected_at REGEXP '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?Z$'),
    CONSTRAINT ck_incidents_reject_reason CHECK (approval_state <> 'rejected' OR CHAR_LENGTH(TRIM(COALESCE(approval_reason, ''))) > 0),
    CONSTRAINT ck_incidents_handoff_pack CHECK (status <> 'handoff' OR (
        handoff_json IS NOT NULL
        AND CHAR_LENGTH(TRIM(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(handoff_json, '$.summary')), ''))) > 0
        AND COALESCE(JSON_TYPE(JSON_EXTRACT(handoff_json, '$.root_cause')), 'NULL') <> 'NULL')),
    -- 正本按 julianday 比较；这里按 DATETIME(6) 比较，同样不按文本比
    CONSTRAINT ck_incidents_closed_after CHECK (closed_at IS NULL OR
        CAST(REPLACE(REPLACE(closed_at, 'T', ' '), 'Z', '') AS DATETIME(6)) >= CAST(REPLACE(REPLACE(detected_at, 'T', ' '), 'Z', '') AS DATETIME(6))),

    UNIQUE KEY ux_incidents_open_dedup (ux_open_dedup_key),
    KEY ix_incidents_node_status (node_id, status),
    KEY ix_incidents_plan (plan_id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_bin;

-- @@
DROP TRIGGER IF EXISTS trg_incidents_touch;
-- @@
CREATE TRIGGER trg_incidents_touch BEFORE UPDATE ON incidents FOR EACH ROW
BEGIN
    IF NEW.updated_at = OLD.updated_at THEN
        SET NEW.updated_at = CONCAT(LEFT(DATE_FORMAT(UTC_TIMESTAMP(3), '%Y-%m-%dT%H:%i:%s.%f'), 23), 'Z');
    END IF;
END;

-- @@
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id         BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    ts               VARCHAR(32) NOT NULL DEFAULT (CONCAT(LEFT(DATE_FORMAT(UTC_TIMESTAMP(3), '%Y-%m-%dT%H:%i:%s.%f'), 23), 'Z')),
    incident_id      VARCHAR(64),
    trace_id         VARCHAR(128),
    actor            VARCHAR(32) NOT NULL,
    event_type       VARCHAR(32) NOT NULL,

    tool_name        VARCHAR(64),
    tool_args_json   LONGTEXT,
    tool_status      VARCHAR(32),
    tool_result_json LONGTEXT,

    model            VARCHAR(128),
    tokens_in        INT,
    tokens_out       INT,
    cost_usd         DOUBLE,
    pricing_ref      TEXT,
    request_text     LONGTEXT,
    response_text    LONGTEXT,

    duration_ms      BIGINT,

    plan_id          VARCHAR(64),
    step_no          INT,
    command          TEXT,
    exit_code        INT,
    stdout           LONGTEXT,
    stderr           LONGTEXT,
    filter_rule      VARCHAR(255),
    snapshot_id      VARCHAR(64),
    decision         VARCHAR(16),
    reason           TEXT,

    payload_json     LONGTEXT,

    -- 正本的部分唯一索引（WHERE event_type = 'exec_step'）同样用生成列 + 唯一索引表达
    ux_exec_once_key VARCHAR(100) GENERATED ALWAYS AS
                     (CASE WHEN event_type = 'exec_step' THEN CONCAT(plan_id, '#', step_no) END) VIRTUAL,

    CONSTRAINT fk_audit_incident FOREIGN KEY (incident_id) REFERENCES incidents (incident_id),
    CONSTRAINT ck_audit_actor CHECK (actor IN (
        'patrol', 'diagnosis_agent', 'controller', 'safety', 'approver', 'oncall', 'injector', 'evaluator', 'system')),
    CONSTRAINT ck_audit_event CHECK (event_type IN (
        'alert_received', 'incident_opened', 'alert_deduped',
        'tool_call', 'llm_call', 'diagnosis_concluded',
        'plan_submitted', 'approval_decided', 'approval_expired',
        'filter_blocked', 'exec_denied', 'snapshot_saved', 'exec_step', 'exec_aborted',
        'verify', 'rollback', 'handoff', 'note', 'incident_closed',
        'fault_injected', 'fault_reset', 'demo_reset')),
    CONSTRAINT ck_audit_tool_args CHECK (tool_args_json IS NULL OR JSON_VALID(tool_args_json)),
    CONSTRAINT ck_audit_tool_status CHECK (tool_status IN ('ok', 'not_implemented', 'rejected', 'error')),
    CONSTRAINT ck_audit_tool_result CHECK (tool_result_json IS NULL OR JSON_VALID(tool_result_json)),
    CONSTRAINT ck_audit_tokens_in CHECK (tokens_in >= 0),
    CONSTRAINT ck_audit_tokens_out CHECK (tokens_out >= 0),
    CONSTRAINT ck_audit_cost CHECK (cost_usd >= 0),
    CONSTRAINT ck_audit_duration CHECK (duration_ms >= 0),
    CONSTRAINT ck_audit_step_no CHECK (step_no >= 1),
    CONSTRAINT ck_audit_decision CHECK (decision IN ('approved', 'rejected', 'expired', 'blocked', 'denied', 'passed', 'failed')),
    CONSTRAINT ck_audit_payload CHECK (payload_json IS NULL OR JSON_VALID(payload_json)),
    CONSTRAINT ck_audit_llm CHECK (event_type <> 'llm_call' OR (model IS NOT NULL AND tokens_in IS NOT NULL AND tokens_out IS NOT NULL)),
    CONSTRAINT ck_audit_tool CHECK (event_type <> 'tool_call' OR tool_name IS NOT NULL),
    CONSTRAINT ck_audit_filter CHECK (event_type <> 'filter_blocked' OR (command IS NOT NULL AND filter_rule IS NOT NULL)),
    CONSTRAINT ck_audit_exec CHECK (event_type <> 'exec_step' OR (plan_id IS NOT NULL AND step_no IS NOT NULL AND command IS NOT NULL)),
    CONSTRAINT ck_audit_approval CHECK (event_type <> 'approval_decided' OR (decision IS NOT NULL AND decision IN ('approved', 'rejected'))),
    CONSTRAINT ck_audit_reject_reason CHECK (decision <> 'rejected' OR CHAR_LENGTH(TRIM(COALESCE(reason, ''))) > 0),

    UNIQUE KEY ux_audit_exec_once (ux_exec_once_key),
    KEY ix_audit_incident_ts (incident_id, ts),
    KEY ix_audit_event (event_type, ts),
    KEY ix_audit_plan_step (plan_id, step_no)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_bin;

-- 审计只许追加：禁止改、禁止删。MySQL 的 REPLACE 删除旧行时会触发 DELETE 触发器，所以 trg_audit_no_delete 也拦住了 REPLACE；
-- trg_audit_no_replace 与正本同名同义（插入的 audit_id 已存在即中止），与主键冲突一起构成双保险。
-- @@
DROP TRIGGER IF EXISTS trg_audit_no_replace;
-- @@
CREATE TRIGGER trg_audit_no_replace BEFORE INSERT ON audit_log FOR EACH ROW
BEGIN
    IF NEW.audit_id IS NOT NULL AND NEW.audit_id <> 0 AND EXISTS (SELECT 1 FROM audit_log WHERE audit_id = NEW.audit_id) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit_log 只许追加，禁止覆盖已有行';
    END IF;
END;
-- @@
DROP TRIGGER IF EXISTS trg_audit_no_update;
-- @@
CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON audit_log FOR EACH ROW
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit_log 只许追加，禁止 UPDATE';
-- @@
DROP TRIGGER IF EXISTS trg_audit_no_delete;
-- @@
CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON audit_log FOR EACH ROW
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit_log 只许追加，禁止 DELETE';

-- 对账视图：与正本同列同义。耗时按 DATETIME(6) 求差（正本按 julianday），聚合结果显式转成整数 / 浮点，三引擎读出同型。
-- @@
CREATE OR REPLACE VIEW v_incident_ledger AS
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
    CAST(ROUND(TIMESTAMPDIFF(MICROSECOND, CAST(REPLACE(REPLACE(i.detected_at, 'T', ' '), 'Z', '') AS DATETIME(6)),
                                          CAST(REPLACE(REPLACE(i.closed_at, 'T', ' '), 'Z', '') AS DATETIME(6))) / 1000000, 3) AS DOUBLE)
        AS total_seconds,
    CAST(ROUND(TIMESTAMPDIFF(MICROSECOND, CAST(REPLACE(REPLACE(i.approval_requested_at, 'T', ' '), 'Z', '') AS DATETIME(6)),
                                          CAST(REPLACE(REPLACE(i.approval_decided_at, 'T', ' '), 'Z', '') AS DATETIME(6))) / 1000000, 3) AS DOUBLE)
        AS approval_wait_seconds,
    CAST(COUNT(CASE WHEN a.event_type = 'llm_call' THEN 1 END) AS SIGNED)                             AS llm_calls,
    CAST(COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.tokens_in END), 0) AS SIGNED)        AS tokens_in,
    CAST(COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.tokens_out END), 0) AS SIGNED)       AS tokens_out,
    CAST(ROUND(COALESCE(SUM(CASE WHEN a.event_type = 'llm_call' THEN a.cost_usd END), 0), 6) AS DOUBLE) AS cost_usd,
    CAST(COUNT(CASE WHEN a.event_type = 'exec_step' THEN 1 END) AS SIGNED)                            AS exec_steps,
    CAST(COUNT(CASE WHEN a.event_type = 'filter_blocked' THEN 1 END) AS SIGNED)                       AS filter_blocks
FROM incidents AS i
LEFT JOIN audit_log AS a ON a.incident_id = i.incident_id
GROUP BY i.incident_id;
