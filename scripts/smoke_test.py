"""冒烟自检：可重复执行，不写任何持久文件。

    uv run python scripts/smoke_test.py

检查项：
1. 配置：默认值可加载；.env.example 的变量都有读取点且按示例值生效；非法值与非回环 HTTP 绑定报错。
2. MCP 服务：以子进程 + stdio 真实启动服务，列出工具，核对恰好 13 个、名称与任务书第 4 章一致，
   每个工具都带输入/输出 schema，只有 exec_step_run 标记需审批。
3. 工具调用：观测类 4 个工具（node_list、metrics_query、logs_query、config_get）读真实的模拟节点状态
   （临时数据目录）；sop_search / sop_get_doc 读真实 SOP（本地词法检索，细节见 scripts/sop_selfcheck.py）；
   方案/执行类 6 个工具三期已接实（细节见 scripts/remediation_selfcheck.py），incident_note 仍是接口桩（四期）；空白回滚命令被参数校验拒绝。
   观测类工具的完整行为（探针规则、落盘重启、时间序列）见 scripts/nodes_selfcheck.py。
4. 数据 schema：S01 示例场景通过 scenario.schema.json 校验；故意去掉回滚命令的变体校验失败。
5. DDL：在内存库建表成功；审计表禁止改、删、覆盖；同源去重与逐步幂等唯一索引生效；
   拒绝理由、转人工证据包、时间先后等约束生效；对账视图汇总正确。负向用例按错误信息匹配，防止误判通过。
6. SOP 模板：五个固定章节齐全且顺序正确。

全部通过退出码 0，任一失败退出码 1。
"""

import asyncio
import copy
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from jsonschema import Draft202012Validator  # noqa: E402
from mcp import Client, StdioServerParameters  # noqa: E402

from opsagent.config import ConfigError, load_settings  # noqa: E402
from opsagent.mcp_server.registry import EXPECTED_TOOLS  # noqa: E402
from opsagent.store.db import init_db  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


# ---------------- 1. 配置 ----------------


def parse_env_example(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def check_config() -> None:
    print("\n== 1. 配置 ==")
    defaults = load_settings({})
    check("默认配置可加载", defaults.mcp_transport == "stdio" and defaults.mcp_host == "127.0.0.1",
          f"transport={defaults.mcp_transport} host={defaults.mcp_host} db={defaults.db_path.relative_to(ROOT)}")

    example = parse_env_example(ROOT / ".env.example")
    config_src = (ROOT / "src" / "opsagent" / "config.py").read_text(encoding="utf-8")
    unknown = [k for k in example if f'"{k}"' not in config_src]
    check(".env.example 的变量在配置模块中都有读取点", not unknown,
          f"{len(example)} 个变量" + (f"，未知 {unknown}" if unknown else ""))
    loaded = load_settings(example)
    check("按 .env.example 示例值加载（取到的是示例值而非默认值）",
          loaded.llm_model == "example-model" and loaded.llm_base_url == example["OPSAGENT_LLM_BASE_URL"]
          and not loaded.llm_configured)
    check("API key 不进 repr", example["OPSAGENT_LLM_API_KEY"] not in repr(loaded))

    def config_error(env: dict[str, str]) -> bool:
        try:
            load_settings(env)
        except ConfigError:
            return True
        return False

    check("非法取值启动即报错", config_error({"OPSAGENT_MCP_PORT": "abc"}) and config_error({"OPSAGENT_NODE_COUNT": "9"}))
    check("HTTP 传输拒绝绑定非回环地址",
          config_error({"OPSAGENT_MCP_TRANSPORT": "streamable-http", "OPSAGENT_MCP_HOST": "0.0.0.0"})
          and not config_error({"OPSAGENT_MCP_TRANSPORT": "streamable-http"}))


# ---------------- 2 & 3. MCP 服务 ----------------

S01_PATH = ROOT / "content" / "scenarios" / "S01-disk-full.json"


def sample_args() -> dict[str, dict]:
    s01 = json.loads(S01_PATH.read_text(encoding="utf-8"))
    steps = [
        {k: a[k] for k in ("command", "expected_effect", "rollback_command", "snapshot_keys") if k in a}
        for a in s01["expected_fix_actions"]
    ]
    return {
        "node_list": {},
        "metrics_query": {"node_id": "hq-app-01", "metric": "disk_used_pct", "window_minutes": 15, "scope": "data"},
        "logs_query": {"node_id": "hq-app-01", "keyword": "service started", "window_minutes": 1440},
        "config_get": {"node_id": "hq-app-01", "key": "log.rotate.enabled"},
        "sop_search": {"query": "磁盘使用率 98% 日志未轮转", "top_k": 3},
        "sop_get_doc": {"doc_id": "SOP-01"},
        "plan_propose": {"incident_id": "INC-SMOKE-0001", "steps": steps, "verify_probes": s01["verify_probes"]},
        "approval_status": {"plan_id": "PLAN-SMOKE-0001"},
        "snapshot_save": {"node_id": "hq-app-01", "config_keys": ["log.rotate.enabled"]},
        "exec_step_run": {"plan_id": "PLAN-SMOKE-0001", "step_no": 1},
        "rollback_run": {"plan_id": "PLAN-SMOKE-0001"},
        "verify_check": {"node_id": "hq-app-01", "probes": s01["verify_probes"]},
        "incident_note": {
            "incident_id": "INC-SMOKE-0001",
            "note_type": "handoff",
            "evidence": {
                "summary": "冒烟自检样例",
                "root_cause": "样例",
                "evidence": [{"kind": "metric", "ref": "metrics_query:hq-app-01/disk_used_pct", "summary": "98%"}],
                "excluded": ["磁盘硬件故障"],
                "suggested_actions": ["人工复核"],
            },
        },
    }


OBSERVE_TOOLS = ("node_list", "metrics_query", "logs_query", "config_get")
SOP_TOOLS = ("sop_search", "sop_get_doc")


def server_params(data_dir: Path) -> StdioServerParameters:
    """以子进程启动 MCP 服务；节点状态写进临时数据目录，不碰仓库的 var/。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPSAGENT_")}
    env["PYTHONUTF8"] = "1"
    env["OPSAGENT_DATA_DIR"] = str(data_dir)
    return StdioServerParameters(command=sys.executable, args=["-m", "opsagent.mcp_server"], env=env, cwd=str(ROOT))


async def check_mcp(data_dir: Path) -> None:
    print("\n== 2. MCP 服务启动与工具清单（子进程 stdio） ==")
    async with Client(server_params(data_dir), read_timeout_seconds=30) as client:
        info = client.server_info
        check("服务启动并完成握手", info is not None, f"{info.name} {info.version}" if info else "")

        tools = (await client.list_tools()).tools
        names = [t.name for t in tools]
        print(f"     列出 {len(names)} 个工具：")
        for t in tools:
            meta = t.meta or {}
            flag = "需审批" if meta.get("opsagent/requires_approval") else "      "
            print(f"       - {t.name:<16} {flag}  {meta.get('opsagent/module', '')}")
        check("恰好 13 个工具", len(names) == 13, f"实际 {len(names)}")
        check("名称与任务书清单一致", sorted(names) == sorted(EXPECTED_TOOLS))
        check("每个工具都有说明、输入 schema 与输出 schema",
              all(t.description and t.input_schema and t.output_schema for t in tools))
        approval = sorted(t.name for t in tools if (t.meta or {}).get("opsagent/requires_approval"))
        check("只有 exec_step_run 标记需审批", approval == ["exec_step_run"], f"{approval}")

        print("\n== 3. 工具调用：观测类读真实节点；方案/执行类 6 个三期已接实；incident_note 仍是接口桩（四期） ==")
        args = sample_args()
        res = await client.call_tool("incident_note", args["incident_note"])
        sc = res.structured_content or {}
        check("incident_note 仍返回 not_implemented 占位结构（四期）", not res.is_error and sc.get("status") == "not_implemented"
              and sc.get("data") is None and sc.get("tool") == "incident_note", str(sc)[:160])
        want = {"plan_propose": "error", "approval_status": "error", "snapshot_save": "ok", "exec_step_run": "rejected",
                "rollback_run": "error", "verify_check": "ok"}
        bad = []
        for name, status in want.items():
            res = await client.call_tool(name, args[name])
            sc = res.structured_content or {}
            if res.is_error or sc.get("status") != status or sc.get("tool") != name:
                bad.append(f"{name}: is_error={res.is_error} {str(sc)[:120]}")
        check("三期 6 个工具接实：不存在的事故/方案给结构化 error、未知方案执行被 rejected、快照与验收探针读真实节点",
              not bad, "; ".join(bad))
        res = await client.call_tool("verify_check", args["verify_check"])
        sc = res.structured_content or {}
        check("verify_check：健康基线上 S01 的验收探针全部通过", (sc.get("data") or {}).get("all_passed") is True, sc.get("message", ""))

        res = await client.call_tool("sop_search", args["sop_search"])
        sc = res.structured_content or {}
        hits = (sc.get("data") or {}).get("hits", [])
        check("sop_search：返回 3 条真实片段，top-1 是 SOP-01",
              not res.is_error and sc.get("status") == "ok" and len(hits) == 3 and hits[0]["doc_id"] == "SOP-01"
              and all(h["title"] and h["section"] and h["snippet"] and h["score"] > 0 for h in hits), str(sc)[:200])
        res = await client.call_tool("sop_get_doc", args["sop_get_doc"])
        sc = res.structured_content or {}
        doc = sc.get("data") or {}
        check("sop_get_doc：SOP-01 返回全文",
              not res.is_error and sc.get("status") == "ok" and doc.get("doc_id") == "SOP-01" and "## 回滚方法" in doc.get("content", ""))
        res = await client.call_tool("sop_get_doc", {"doc_id": "SOP-99"})
        sc = res.structured_content or {}
        check("sop_get_doc：非法 doc_id 返回 status=error 与明确原因", sc.get("status") == "error" and sc.get("data") is None and "SOP-99" in sc.get("message", ""), str(sc)[:200])

        blank = copy.deepcopy(args["plan_propose"])
        blank["steps"][0]["rollback_command"] = "   "
        res = await client.call_tool("plan_propose", blank)
        check("空白回滚命令被参数校验拒绝", res.is_error)

        extra = copy.deepcopy(args["verify_check"])
        extra["probes"][0]["unknown_field"] = 1
        res = await client.call_tool("verify_check", extra)
        check("探针含未知字段被拒（与场景 schema 同样严格）", res.is_error)

        # 观测类：协议层调用，结构与第 1 单定版一致
        async def call(name: str, arguments: dict) -> dict:
            res = await client.call_tool(name, arguments)
            if res.is_error:
                return {"is_error": True, "text": str(res.content)[:200]}
            return res.structured_content or {}

        nl = await call("node_list", {})
        nodes = (nl.get("data") or {}).get("nodes", [])
        check("node_list：4 台节点、全 healthy、字段齐全",
              nl.get("status") == "ok" and [n["node_id"] for n in nodes] == ["hq-app-01", "hq-db-01", "prod-app-01", "ci-01"]
              and all(n["status"] == "healthy" and n["last_checked_at"] and n["open_incident_id"] is None for n in nodes),
              nl.get("message", ""))
        cfg = await call("config_get", {"node_id": "hq-app-01", "key": "pool.size"})
        check("config_get：hq-app-01 的 pool.size = 16", (cfg.get("data") or {}).get("value") == 16, str(cfg.get("data")))
        cfg = await call("config_get", {"node_id": "prod-app-01", "key": "service.saas-worker.mem_limit_mb"})
        check("config_get：prod-app-01 的 saas-worker 内存上限 = 2048M", (cfg.get("data") or {}).get("value") == "2048M")
        met = await call("metrics_query", {"node_id": "hq-app-01", "metric": "worker_busy", "scope": "crm-api"})
        pts = (met.get("data") or {}).get("points", [])
        check("metrics_query：crm-api 的 worker_busy 低于 pool.size(16)", bool(pts) and pts[-1]["value"] < 16, f"{len(pts)} 点")
        met = await call("metrics_query", {"node_id": "hq-app-01", "metric": "process_alive", "scope": "crm-api"})
        check("metrics_query：crm-api 进程存活 = 1", (met.get("data") or {}).get("points", [{}])[-1].get("value") == 1)
        logs = await call("logs_query", {"node_id": "hq-app-01", "keyword": "service started", "window_minutes": 1440})
        check("logs_query：能按关键字查到服务启动日志", len((logs.get("data") or {}).get("lines", [])) >= 3)
        miss = await call("metrics_query", {"node_id": "node-2", "metric": "cpu_pct"})
        check("未知节点返回 status=error（不是协议错误）并列出可用节点",
              miss.get("status") == "error" and "hq-app-01" in miss.get("message", ""), miss.get("message", ""))
        badid = await call("logs_query", {"node_id": "HQ APP", "keyword": "x"})
        check("节点 id 格式不合被参数校验拒绝", badid.get("is_error") is True)
        badmetric = await call("metrics_query", {"node_id": "hq-app-01", "metric": "not_a_metric"})
        check("指标名不在枚举内被参数校验拒绝", badmetric.get("is_error") is True)

    # 改节点状态（相当于故障注入器写状态），再起一个新的 MCP 服务进程，验证状态落盘后重启一致
    from opsagent.nodes.store import NodeStore

    store = NodeStore(data_dir / "nodes")
    store.update("hq-app-01", lambda s, t: s.set_metric("disk_used_pct@data", 98.0, t))
    store.update("hq-app-01", lambda s, t: s.set_config("log.rotate.enabled", False))
    print("\n== 3b. MCP 服务重启后读回落盘状态 ==")
    async with Client(server_params(data_dir), read_timeout_seconds=30) as client:
        nl = (await client.call_tool("node_list", {})).structured_content or {}
        hq = next(n for n in nl["data"]["nodes"] if n["node_id"] == "hq-app-01")
        check("重启后 node_list 反映落盘状态：hq-app-01 down，其余 healthy，message 写明磁盘原因",
              hq["status"] == "down" and sum(n["status"] == "healthy" for n in nl["data"]["nodes"]) == 3
              and "data" in nl["message"] and "98" in nl["message"], nl["message"])
        cfg = (await client.call_tool("config_get", {"node_id": "hq-app-01", "key": "log.rotate.enabled"})).structured_content
        check("重启后 config_get 读回改过的值 false", cfg["data"]["value"] is False)
        met = (await client.call_tool("metrics_query", {"node_id": "hq-app-01", "metric": "disk_used_pct", "scope": "data",
                                                         "window_minutes": 5})).structured_content
        check("重启后 metrics_query 读回 98%", met["data"]["points"][-1]["value"] == 98.0)

# ---------------- 4. 场景 schema ----------------


def check_scenario_schema() -> None:
    print("\n== 4. 场景 schema ==")
    schema = json.loads((ROOT / "schemas" / "scenario.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    check("scenario.schema.json 本身是合法 JSON Schema 2020-12", True)
    validator = Draft202012Validator(schema)

    s01 = json.loads(S01_PATH.read_text(encoding="utf-8"))
    errors = [e.message for e in validator.iter_errors(s01)]
    check("S01 磁盘写满样例通过校验", not errors, "; ".join(errors))

    broken = copy.deepcopy(s01)
    del broken["expected_fix_actions"][0]["rollback_command"]
    check("缺回滚命令的可自动修场景被拒", not validator.is_valid(broken))

    mismatch = copy.deepcopy(s01)
    mismatch["auto_fixable"] = False
    check("不可自动修场景不许带 auto 类动作", not validator.is_valid(mismatch))

    manual_in_auto = copy.deepcopy(s01)
    manual_in_auto["expected_fix_actions"][0] = {"kind": "manual", "step": 1, "description": "人工处理"}
    check("可自动修场景不许混入 manual 类动作", not validator.is_valid(manual_in_auto))


# ---------------- 5. DDL ----------------


def check_ddl() -> None:
    print("\n== 5. 事故/审计 DDL ==")
    conn = init_db(load_settings({}), ":memory:")
    conn.isolation_level = None  # 自动提交，失败语句不影响后续检查
    objs = {(r[0], r[1]) for r in conn.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    want = {("table", "incidents"), ("table", "audit_log"), ("view", "v_incident_ledger"),
            ("trigger", "trg_audit_no_update"), ("trigger", "trg_audit_no_delete"),
            ("trigger", "trg_audit_no_replace"), ("index", "ux_incidents_open_dedup"), ("index", "ux_audit_exec_once")}
    check("建表成功（2 表 + 对账视图 + 触发器 + 唯一索引）", want <= objs,
          f"sqlite {sqlite3.sqlite_version}，缺 {sorted(want - objs)}" if not want <= objs else f"sqlite {sqlite3.sqlite_version}")

    def run(sql: str, *params: object) -> None:
        conn.execute(sql, params)

    def fails_with(fragment: str, sql: str, *params: object) -> bool:
        """语句必须失败，且错误信息含指定片段（防止因无关错误误判通过）。"""
        try:
            conn.execute(sql, params)
        except sqlite3.DatabaseError as exc:
            return fragment in str(exc)
        return False

    new_incident = ("INSERT INTO incidents (incident_id, node_id, source, severity, dedup_key, detected_at) "
                    "VALUES (?, 'node-2', 'alert', 'major', ?, '2026-01-01T00:00:00.000Z')")
    run(new_incident, "INC-T-1", "node-2:disk")
    run("INSERT INTO audit_log (incident_id, actor, event_type, model, tokens_in, tokens_out, cost_usd, duration_ms) "
        "VALUES ('INC-T-1', 'diagnosis_agent', 'llm_call', 'example-model', 1200, 300, 0.0123, 850)")
    run("INSERT INTO audit_log (incident_id, actor, event_type, plan_id, step_no, command, exit_code, stdout) "
        "VALUES ('INC-T-1', 'controller', 'exec_step', 'PLAN-T-1', 1, 'nodectl --node node-2 log rotate', 0, 'ok')")

    check("审计表禁止 UPDATE", fails_with("禁止 UPDATE", "UPDATE audit_log SET tokens_in = 0"))
    check("审计表禁止 DELETE", fails_with("禁止 DELETE", "DELETE FROM audit_log"))
    check("审计表禁止 INSERT OR REPLACE 覆盖", fails_with(
        "禁止覆盖", "INSERT OR REPLACE INTO audit_log (audit_id, actor, event_type) VALUES (1, 'system', 'note')"))
    check("同一方案同一步只许一条执行记录", fails_with(
        "UNIQUE constraint failed: audit_log.plan_id",
        "INSERT INTO audit_log (incident_id, actor, event_type, plan_id, step_no, command) "
        "VALUES ('INC-T-1', 'controller', 'exec_step', 'PLAN-T-1', 1, 'nodectl --node node-2 log rotate')"))
    check("llm_call 审计缺 token 被拒", fails_with(
        "CHECK constraint failed",
        "INSERT INTO audit_log (actor, event_type, model) VALUES ('diagnosis_agent', 'llm_call', 'example-model')"))
    check("approval_decided 审计缺 decision 被拒", fails_with(
        "CHECK constraint failed", "INSERT INTO audit_log (actor, event_type) VALUES ('approver', 'approval_decided')"))

    dup = "UNIQUE constraint failed: incidents.dedup_key"
    check("同源未闭环事故不许重复开单", fails_with(dup, new_incident, "INC-T-2", "node-2:disk"))
    run("UPDATE incidents SET status = 'rolled_back', rolled_back = 1 WHERE incident_id = 'INC-T-1'")
    check("已回滚（故障仍在）仍算未闭环，不重复开单", fails_with(dup, new_incident, "INC-T-2", "node-2:disk"))
    run("UPDATE incidents SET status = 'resolved', closed_at = '2026-01-01T00:05:00.000Z' WHERE incident_id = 'INC-T-1'")
    try:
        run(new_incident, "INC-T-2", "node-2:disk")
        reopened = True
    except sqlite3.DatabaseError:
        reopened = False
    check("修好关闭后同源故障可重新开单", reopened)

    check("拒绝审批必须带理由", fails_with(
        "CHECK constraint failed", "UPDATE incidents SET approval_state = 'rejected' WHERE incident_id = 'INC-T-2'"))
    check("拒绝理由不许空白", fails_with(
        "CHECK constraint failed",
        "UPDATE incidents SET approval_state = 'rejected', approval_reason = '  ' WHERE incident_id = 'INC-T-2'"))
    check("转人工证据包不许为空对象", fails_with(
        "CHECK constraint failed", "UPDATE incidents SET status = 'handoff', handoff_json = '{}' WHERE incident_id = 'INC-T-2'"))
    check("关闭时间早于发现时间被拒（按时刻比较）", fails_with(
        "CHECK constraint failed",
        "UPDATE incidents SET closed_at = '2025-12-31T23:59:59.100Z' WHERE incident_id = 'INC-T-2'"))

    run("UPDATE incidents SET updated_at = '2000-01-01T00:00:00.000Z' WHERE incident_id = 'INC-T-2'")
    run("UPDATE incidents SET severity = 'minor' WHERE incident_id = 'INC-T-2'")
    touched = conn.execute("SELECT updated_at FROM incidents WHERE incident_id = 'INC-T-2'").fetchone()[0]
    check("updated_at 自动维护", touched != "2000-01-01T00:00:00.000Z", touched)

    row = conn.execute("SELECT llm_calls, tokens_in, tokens_out, cost_usd, exec_steps, total_seconds "
                       "FROM v_incident_ledger WHERE incident_id = 'INC-T-1'").fetchone()
    check("对账视图汇总模型调用、成本、执行步数与全程耗时", row == (1, 1200, 300, 0.0123, 1, 300.0), f"{row}")
    conn.close()


# ---------------- 6. SOP 模板 ----------------


def check_sop_template() -> None:
    print("\n== 6. SOP 模板 ==")
    text = (ROOT / "content" / "sop" / "_TEMPLATE.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+)$", text, flags=re.MULTILINE)
    expected = ["适用症状", "排查步骤", "处置命令", "风险提示", "回滚方法"]
    check("五个固定章节齐全且顺序正确", headings == expected, " → ".join(headings))


def main() -> int:
    check_config()
    with tempfile.TemporaryDirectory(prefix="opsagent-smoke-") as tmp:
        asyncio.run(check_mcp(Path(tmp)))
    check_scenario_schema()
    check_ddl()
    check_sop_template()
    print()
    if _failures:
        print(f"冒烟自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("冒烟自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
