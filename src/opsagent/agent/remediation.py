"""处置闭环服务与命令行（三期）：诊断（二期）→ 方案生成 → 审批（演示台）→ 执行控制器。

    uv run ops-agent-remediate propose <事故号>          # 按最近一次「可自动修」诊断生成方案并提交审批（经 MCP plan_propose）
    uv run ops-agent-remediate execute <方案号>          # 方案获批后跑执行控制器：快照 → 逐步执行 → 验收 → 失败回滚
    uv run ops-agent-remediate show <方案号>             # 方案、审批与执行审计
    uv run ops-agent-remediate auto <事故号> [--approve-as 陈默]
        # 自检/演示用：诊断 → 方案 → （审批）→ 执行。不带 --approve-as 时停在待审批，由演示台审批页人工批准；
        # 带上时以该演示角色走与审批页同一个审批入口（RemediationStore.decide），审计里 actor=approver。
可加 --data-dir、--json。转人工类事故不进闭环：诊断结论不是「可自动修」时 propose 直接报错退出。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from opsagent.agent.controller import Controller, RunReport
from opsagent.agent.mcp_client import McpToolClient, ToolClient
from opsagent.agent.planner import PLANNER_VERSION, Planner, PlanError
from opsagent.config import Settings, load_settings
from opsagent.store.diagnoses import latest_diagnosis
from opsagent.store.remediation import RemediationError, RemediationStore
from opsagent.store.sql import Database

APPROVERS = ("陈默",)  # 审批人演示角色（设定集：技术中心运维部负责人）


class RemediationService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings)
        self.store = RemediationStore(settings, self.db)

    async def _with_client(self, fn, client: ToolClient | None):
        if client is not None:
            return await fn(client)
        async with McpToolClient(self.settings, timeout_s=60.0) as mcp:
            return await fn(mcp)

    async def propose(self, incident_id: str, client: ToolClient | None = None) -> dict[str, Any]:
        diag = latest_diagnosis(self.db, incident_id)
        if diag is None:
            raise RemediationError(f"事故 {incident_id} 还没有诊断结论，先跑诊断")
        if (diag.get("disposition") or {}).get("direction") != "auto_fix":
            raise RemediationError(f"事故 {incident_id} 的诊断方向是「{(diag.get('disposition') or {}).get('direction_cn')}」，"
                                   "转人工类事故不进自动处置闭环")

        async def go(c: ToolClient) -> dict[str, Any]:
            draft = await Planner(c).build(diag)
            res = await c.call("plan_propose", {"incident_id": incident_id, "steps": draft.steps, "verify_probes": draft.probes,
                                                "summary": draft.summary, "sop_refs": draft.sop_refs, "rollback_order": draft.rollback_order,
                                                "residual_symptoms": draft.residual, "preconditions": draft.preconditions, "diagnosis_id": diag["diagnosis_id"]})
            return {"result": res, "draft": {"steps": draft.steps, "verify_probes": draft.probes, "summary": draft.summary,
                                             "sop_refs": draft.sop_refs, "preconditions": draft.preconditions, "rollback_order": draft.rollback_order,
                                             "planner": PLANNER_VERSION}}

        return await self._with_client(go, client)

    async def execute(self, plan_id: str, client: ToolClient | None = None) -> RunReport:
        view = self.store.plan(plan_id)
        plan = {**view.plan, "node_id": view.node_id}

        async def go(c: ToolClient) -> RunReport:
            return await Controller(c).execute(plan_id, plan)

        return await self._with_client(go, client)


def _settings(data_dir: str | None) -> Settings:
    settings = load_settings()
    if data_dir:
        path = Path(data_dir).resolve()
        settings = replace(settings, data_dir=path, db_path=path / "ops-agent.db")
    return settings


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="处置闭环：方案生成、执行控制器", epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("propose", "auto"):
        p = sub.add_parser(name)
        p.add_argument("incident_id")
        if name == "auto":
            p.add_argument("--approve-as", choices=APPROVERS)
    for name in ("execute", "show"):
        sub.add_parser(name).add_argument("plan_id")
    for p in sub.choices.values():
        p.add_argument("--data-dir")
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    settings = _settings(args.data_dir)
    svc = RemediationService(settings)
    out: Any
    try:
        if args.cmd == "propose":
            out = asyncio.run(svc.propose(args.incident_id))
        elif args.cmd == "execute":
            out = asyncio.run(svc.execute(args.plan_id)).to_json()
        elif args.cmd == "show":
            v = svc.store.plan(args.plan_id)
            out = {"plan": v.plan, "approval_state": v.approval_state, "approver": v.approver, "incident_status": v.incident_status,
                   "events": svc.store.events(args.plan_id)}
        else:
            from opsagent.agent.diagnosis import DiagnosisService  # noqa: PLC0415

            diag = asyncio.run(DiagnosisService(settings).diagnose_incident(args.incident_id))
            out = {"diagnosis": {"verdict": diag["verdict"], "direction": diag["disposition"]["direction"], "root_cause": diag["root_cause"]}}
            if diag["disposition"]["direction"] == "auto_fix":
                prop = asyncio.run(svc.propose(args.incident_id))
                out["propose"] = prop["result"]
                plan_id = (prop["result"].get("data") or {}).get("plan_id")
                if plan_id and args.approve_as:
                    svc.store.decide(plan_id, "approved", args.approve_as, None, via="cli")
                    out["execute"] = asyncio.run(svc.execute(plan_id)).to_json()
    except (RemediationError, PlanError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
