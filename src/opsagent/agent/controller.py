"""执行控制器（三期）：方案获批后的确定性流程，顺序写死在代码里，不交给 LLM 决定。只经 MCP 工具动手。

    approval_status == approved（否则不动手，原样返回）
      → snapshot_save(plan_id)（执行前快照，方案内强制）
      → exec_step_run 逐步执行（任一步被拒、报错或退出码非 0 立即停）
      → 执行异常：rollback_run(trigger=exec_failed)
      → 全部成功：verify_check(plan_id) 按方案探针验收
           → 通过：事故关闭（resolved，由 verify_check 落库）
           → 不通过：rollback_run(trigger=verify_failed) 自动回滚并告警留痕，事故标「已回滚，转人工复核」

同一方案只许执行一次（幂等）由执行安全层保证；控制器重复调用只会拿到 rejected。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from opsagent.agent.mcp_client import ToolClient


@dataclass
class RunReport:
    plan_id: str
    outcome: str  # not_approved / resolved / rolled_back / rollback_failed / error
    approval: dict[str, Any] | None = None
    snapshot: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    verify: dict[str, Any] | None = None
    rollback: dict[str, Any] | None = None
    messages: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"plan_id": self.plan_id, "outcome": self.outcome, "approval": self.approval, "snapshot": self.snapshot,
                "steps": self.steps, "verify": self.verify, "rollback": self.rollback, "messages": self.messages}


class Controller:
    def __init__(self, client: ToolClient) -> None:
        self.client = client

    async def execute(self, plan_id: str, plan: dict[str, Any]) -> RunReport:
        rep = RunReport(plan_id, "error")
        appr = await self.client.call("approval_status", {"plan_id": plan_id})
        rep.approval = appr.get("data")
        if appr.get("status") != "ok" or (appr.get("data") or {}).get("state") != "approved":
            rep.outcome = "not_approved"
            rep.messages.append(f"方案未批准（{(appr.get('data') or {}).get('state')}）：{appr.get('message')}，不执行")
            return rep
        node = plan["node_id"]
        keys = plan.get("snapshot_keys") or [k for s in plan["steps"] for k in s.get("snapshot_keys", [])] or ["log.level"]
        sn = await self.client.call("snapshot_save", {"node_id": node, "config_keys": keys, "plan_id": plan_id})
        rep.snapshot = sn.get("data")
        if sn.get("status") != "ok":
            rep.messages.append(f"执行前快照失败：{sn.get('message')}，不执行")
            return rep
        failed = False
        for st in plan["steps"]:
            r = await self.client.call("exec_step_run", {"plan_id": plan_id, "step_no": st["step_no"]})
            rep.steps.append({"step_no": st["step_no"], "status": r.get("status"), "message": r.get("message"), **(r.get("data") or {})})
            if r.get("status") != "ok":
                failed = True
                rep.messages.append(f"第 {st['step_no']} 步 {r.get('status')}：{r.get('message')}，立即停止")
                break
        if not failed:
            v = await self.client.call("verify_check", {"node_id": node, "probes": plan["verify_probes"], "plan_id": plan_id})
            rep.verify = v.get("data")
            if v.get("status") == "ok" and (v.get("data") or {}).get("all_passed"):
                rep.outcome = "resolved"
                rep.messages.append("验收通过，事故关闭")
                return rep
            rep.messages.append(f"验收未通过：{v.get('message')}，自动回滚")
        rb = await self.client.call("rollback_run", {"plan_id": plan_id, "trigger": "exec_failed" if failed else "verify_failed"})
        rep.rollback = rb.get("data")
        rep.outcome = "rolled_back" if rb.get("status") == "ok" else "rollback_failed"
        rep.messages.append(f"回滚 {rb.get('status')}：{rb.get('message')}")
        return rep
