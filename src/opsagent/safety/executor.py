"""执行安全层（三期）：方案提交、审批查询、执行前快照、逐步执行、回滚、验收——MCP 方案/执行类 6 个工具背后的实现。

任何执行必经这里，顺序写死：
    exec_step_run：方案存在 → 审批超时检查 → 审批状态必须 approved（否则 exec_denied）→ 事故状态允许 → 幂等（同步只执行一次）
                   → 按顺序（前一步成功）→ 已存执行前快照 → 命令安全过滤（命中 filter_blocked 并中止方案）
                   → 签发票据 → 执行通道（通道再独立复核过滤与审批）→ 写 exec_step（唯一索引兜底）→ 非零退出写 exec_aborted
    rollback_run： 在原审批范围内（approved）、只回滚一次、事故须在执行中或验收未通过（resolved / dismissed / handoff 等一律拒绝） → 已执行的步骤按 SOP 回滚顺序（方案 rollback_order：默认逆序）执行回滚命令（每条同样过滤、走通道）
                   → 与快照比对，配置项有差异按快照值写回 → 再比对得出 restored → 事故标「已回滚，转人工复核」并附证据包
    plan_propose： 每步必须有非空回滚命令、至少一个验收探针 → 每条命令与回滚命令先过一遍安全过滤（命中即拒并记审计）→ 落库待批
同一方案的执行与回滚在 <data_dir>/locks/<plan_id>.lock 文件锁内串行（跨进程），先查后写，DDL 唯一索引再兜底。
没有关闭过滤或跳过审批的开关。
"""

from __future__ import annotations

import os
import shlex
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opsagent.config import Settings, load_settings
from opsagent.mcp_server.models import (
    ApprovalData,
    ExecStepData,
    PlanProposeData,
    ProbeResult,
    RollbackData,
    RollbackStepResult,
    SnapshotData,
    ToolResult,
    VerifyData,
)
from opsagent.nodes.nodectl import render_value
from opsagent.nodes.store import NodeStateError, NodeStore, UnknownNodeError
from opsagent.notify import Notifier, NotifyMessage
from opsagent.safety import command_filter, snapshot as snap
from opsagent.safety.channel import UNCERTAIN_EXIT, ExecChannel, build_channel, issue
from opsagent.services.verify import run_probes
from opsagent.store.remediation import PlanView, RemediationError, RemediationStore

_LOCK_TIMEOUT_S = 30.0
_LOCK_STALE_S = 300.0
_OPEN_FOR_EXEC = ("awaiting_approval", "executing")
_OPEN_FOR_ROLLBACK = ("executing", "verifying")  # 只有执行中（含执行异常）与验收未通过的事故能回滚；与 resolved 同口径拒绝 dismissed 等已关闭状态


class GateBusy(RuntimeError):
    pass


class ExecutionGate:
    def __init__(self, settings: Settings | None = None, store: RemediationStore | None = None,
                 channel: ExecChannel | None = None, nodes: NodeStore | None = None) -> None:
        self.settings = settings or load_settings()
        self.store = store or RemediationStore(self.settings)
        self.nodes = nodes or NodeStore.from_settings(self.settings)
        self.nodes.ensure_initialized()  # 与观测类工具同口径：只给缺状态文件的节点写基线，已有状态不动
        self.channel = channel or build_channel(self.settings, self._approval_state)
        self.notifier = Notifier.from_settings(self.settings)

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ExecutionGate:
        return cls(settings)

    def _approval_state(self, plan_id: str) -> str | None:
        try:
            return self.store.plan(plan_id).approval_state
        except RemediationError:
            return None

    # ----- 锁 -----

    @contextmanager
    def _plan_lock(self, plan_id: str) -> Iterator[None]:
        folder = Path(self.settings.data_dir) / "locks"
        folder.mkdir(parents=True, exist_ok=True)
        lock = folder / f"{plan_id}.lock"
        deadline = time.monotonic() + _LOCK_TIMEOUT_S
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > _LOCK_STALE_S:
                        lock.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise GateBusy(f"方案 {plan_id} 正被另一个执行占用") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)

    # ----- plan_propose -----

    def propose(self, incident_id: str, steps: list[dict[str, Any]], verify_probes: list[dict[str, Any]] | None = None,
                summary: str = "", sop_refs: list[str] | None = None, preconditions: list[str] | None = None,
                diagnosis_id: str | None = None, generated_by: str = "agent", rollback_order: str = "reverse",
                residual_symptoms: dict[str, str] | None = None) -> ToolResult[PlanProposeData]:
        tool = "plan_propose"
        if not steps:
            return ToolResult[PlanProposeData](status="rejected", tool=tool, message="方案没有步骤")
        for i, st in enumerate(steps, 1):
            for field_name in ("command", "expected_effect", "rollback_command"):
                if not str(st.get(field_name) or "").strip():
                    return ToolResult[PlanProposeData](status="rejected", tool=tool,
                                                       message=f"第 {i} 步缺 {field_name}：没有回滚命令（或命令、预期效果）的方案不许提交审批")
        if not verify_probes:
            return ToolResult[PlanProposeData](status="rejected", tool=tool, message="方案没有验收探针：无法自动验收的方案不许提交审批")
        try:
            conn = self.store._open()  # noqa: SLF001  只读一行
            try:
                inc = self.store.incident(conn, incident_id)
            finally:
                conn.close()
        except RemediationError as exc:
            return ToolResult[PlanProposeData](status="error", tool=tool, message=str(exc))
        node_id = inc["node_id"]
        for i, st in enumerate(steps, 1):
            for field_name in ("command", "rollback_command"):
                v = command_filter.check(st[field_name], node_id)
                if not v.allowed:
                    self.store.record_blocked(None, None, i, st[field_name], v.rule or "unknown", v.reason, incident_id=incident_id,
                                              stage=f"propose:{field_name}")
                    return ToolResult[PlanProposeData](status="rejected", tool=tool,
                                                       message=f"第 {i} 步{'回滚命令' if field_name == 'rollback_command' else '命令'}"
                                                               f"被安全过滤拦下（{v.rule}）：{v.reason}；方案不予提交")
        norm_steps = [{"step_no": i, "command": st["command"].strip(), "expected_effect": st["expected_effect"].strip(),
                       "rollback_command": st["rollback_command"].strip(), "snapshot_keys": list(st.get("snapshot_keys") or [])}
                      for i, st in enumerate(steps, 1)]
        keys = list(dict.fromkeys(k for st in norm_steps for k in st["snapshot_keys"]))
        plan = {"summary": summary, "sop_refs": sop_refs or [], "preconditions": preconditions or [], "diagnosis_id": diagnosis_id,
                "generated_by": generated_by, "steps": norm_steps, "snapshot_keys": keys, "verify_probes": verify_probes,
                "rollback_order": rollback_order if rollback_order in ("reverse", "forward") else "reverse",
                "residual_symptoms": residual_symptoms or {}}
        try:
            plan_id = self.store.submit(incident_id, plan)
        except RemediationError as exc:
            return ToolResult[PlanProposeData](status="rejected", tool=tool, message=str(exc))
        return ToolResult[PlanProposeData](status="ok", tool=tool, data=PlanProposeData(plan_id=plan_id),
                                           message=f"方案 {plan_id} 已提交，待审批（{len(norm_steps)} 步，执行前快照 {len(keys)} 个配置项）")

    # ----- approval_status -----

    def approval(self, plan_id: str) -> ToolResult[ApprovalData]:
        try:
            v = self.store.expire_if_due(plan_id)
        except RemediationError as exc:
            return ToolResult[ApprovalData](status="error", tool="approval_status", message=str(exc))
        return ToolResult[ApprovalData](status="ok", tool="approval_status",
                                        data=ApprovalData(plan_id=plan_id, state=v.approval_state or "pending", approver=v.approver,  # type: ignore[arg-type]
                                                          reason=v.approval_reason, decided_at=v.decided_at),
                                        message=f"事故 {v.incident_id} 状态 {v.incident_status}")

    # ----- snapshot_save -----

    def snapshot(self, node_id: str, config_keys: list[str], plan_id: str | None = None) -> ToolResult[SnapshotData]:
        if plan_id is None:
            return self._snapshot(node_id, config_keys, None)
        try:
            with self._plan_lock(plan_id):  # 与执行同一把锁：快照不会和第 1 步交错
                return self._snapshot(node_id, config_keys, plan_id)
        except GateBusy as exc:
            return ToolResult[SnapshotData](status="rejected", tool="snapshot_save", message=str(exc))

    def _snapshot(self, node_id: str, config_keys: list[str], plan_id: str | None) -> ToolResult[SnapshotData]:
        tool = "snapshot_save"
        view: PlanView | None = None
        if plan_id:
            try:
                view = self.store.expire_if_due(plan_id)
            except RemediationError as exc:
                return ToolResult[SnapshotData](status="error", tool=tool, message=str(exc))
            if view.node_id != node_id:
                return ToolResult[SnapshotData](status="rejected", tool=tool, message=f"方案 {plan_id} 属于节点 {view.node_id}，不是 {node_id}")
            if view.approval_state != "approved":
                self.store.record_denied(view, plan_id, None, f"未批准的方案不做执行前快照（审批状态 {view.approval_state}）")
                return ToolResult[SnapshotData](status="rejected", tool=tool, message=f"方案 {plan_id} 未批准（{view.approval_state}）")
            if self.store.executed_steps(plan_id) or self.store.has_event(plan_id, "note", "exec_claimed"):
                return ToolResult[SnapshotData](status="rejected", tool=tool, message=f"方案 {plan_id} 已开始执行，执行前快照不能重拍")
            config_keys = list(dict.fromkeys([*view.plan.get("snapshot_keys", []), *config_keys]))
        try:
            state = self.nodes.load(node_id)
        except (UnknownNodeError, NodeStateError) as exc:
            return ToolResult[SnapshotData](status="error", tool=tool, message=str(exc))
        data = snap.capture(state, config_keys, self.nodes.clock(), plan_id)
        if data["missing_keys"]:
            return ToolResult[SnapshotData](status="error", tool=tool, message=f"配置项不存在：{', '.join(data['missing_keys'])}")
        snap.write_file(self.settings.data_dir, data)
        if view is not None:
            self.store.save_snapshot(view, data)
        return ToolResult[SnapshotData](status="ok", tool=tool,
                                        data=SnapshotData(snapshot_id=data["snapshot_id"], node_id=node_id, config_keys=list(data["config"]),
                                                          taken_at=data["taken_at"]),
                                        message=f"已保存 {len(data['config'])} 个配置项原值与节点状态指纹（{len(data['fingerprint'])} 项）")

    # ----- exec_step_run -----

    def exec_step(self, plan_id: str, step_no: int) -> ToolResult[ExecStepData]:
        tool = "exec_step_run"

        def no(msg: str, status: str = "rejected") -> ToolResult[ExecStepData]:
            return ToolResult[ExecStepData](status=status, tool=tool, message=msg)  # type: ignore[arg-type]

        try:
            with self._plan_lock(plan_id):
                try:
                    view = self.store.expire_if_due(plan_id)
                except RemediationError as exc:
                    self.store.record_denied(None, plan_id, step_no, str(exc))
                    return no(str(exc))
                if view.approval_state != "approved":
                    reason = f"审批门禁：方案 {plan_id} 审批状态为 {view.approval_state}，未批准的方案拒绝执行"
                    self.store.record_denied(view, plan_id, step_no, reason)
                    return no(reason)
                if view.incident_status not in _OPEN_FOR_EXEC:
                    reason = f"事故 {view.incident_id} 状态为 {view.incident_status}，不能再执行方案步骤"
                    self.store.record_denied(view, plan_id, step_no, reason)
                    return no(reason)
                steps = view.steps
                if not 1 <= step_no <= len(steps):
                    return no(f"方案 {plan_id} 只有 {len(steps)} 步，没有第 {step_no} 步", "error")
                step = steps[step_no - 1]
                done = self.store.executed_steps(plan_id)
                if step_no in done:
                    reason = f"幂等：方案 {plan_id} 第 {step_no} 步已执行过（退出码 {done[step_no]['exit_code']}），同一方案只许执行一次"
                    self.store.record_denied(view, plan_id, step_no, reason, step["command"])
                    return no(reason)
                if self.store.has_event(plan_id, "exec_aborted") or self.store.has_event(plan_id, "rollback"):
                    reason = f"方案 {plan_id} 已中止或已回滚，不能继续执行"
                    self.store.record_denied(view, plan_id, step_no, reason, step["command"])
                    return no(reason)
                for k in range(1, step_no):
                    if k not in done or done[k]["exit_code"] != 0:
                        reason = f"须按顺序执行：第 {k} 步未执行或未成功"
                        self.store.record_denied(view, plan_id, step_no, reason, step["command"])
                        return no(reason)
                if not view.snapshot_id:
                    reason = "执行前快照未保存：先调 snapshot_save（plan_id 同此方案）"
                    self.store.record_denied(view, plan_id, step_no, reason, step["command"])
                    return no(reason)
                verdict = command_filter.check(step["command"], view.node_id)
                if not verdict.allowed:
                    self.store.record_blocked(view, plan_id, step_no, step["command"], verdict.rule or "unknown", verdict.reason)
                    self.store.record_aborted(view, step_no, f"第 {step_no} 步命令被安全过滤拦截（{verdict.rule}），方案中止")
                    return no(f"安全过滤拦截（{verdict.rule}）：{verdict.reason}")
                res = self.channel.run(issue(plan_id, step_no, view.node_id, step["command"], "step")) if self.store.claim_step(
                    view, step_no, step["command"]) else None
                if res is None:
                    reason = f"幂等：方案 {plan_id} 第 {step_no} 步已被占用（执行过、正在执行或上次执行中断），不重复执行；中断的须人工核对"
                    self.store.record_denied(view, plan_id, step_no, reason, step["command"])
                    return no(reason)
                if res.refused:
                    self.store.record_denied(view, plan_id, step_no, res.stderr, step["command"])
                    return no(res.stderr)
                try:
                    self.store.record_step(view, step_no, step["command"], res.exit_code, res.stdout, res.stderr, res.duration_ms, res.channel)
                except self.store.db.integrity_errors:
                    return no(f"幂等：方案 {plan_id} 第 {step_no} 步已有执行记录")
                if res.exit_code != 0:
                    self.store.record_aborted(view, step_no, f"第 {step_no} 步退出码 {res.exit_code}，立即停止：{res.stderr[:300]}")
        except GateBusy as exc:
            return no(str(exc))
        data = ExecStepData(plan_id=plan_id, step_no=step_no, command=step["command"], exit_code=res.exit_code, stdout=res.stdout,
                            stderr=res.stderr, duration_ms=res.duration_ms)
        status = "ok" if res.exit_code == 0 else "error"
        return ToolResult[ExecStepData](status=status, tool=tool, data=data,  # type: ignore[arg-type]
                                        message=f"经 {res.channel} 通道执行，退出码 {res.exit_code}")

    # ----- verify_check -----

    def verify(self, node_id: str, probes: list[dict[str, Any]], plan_id: str | None = None) -> ToolResult[VerifyData]:
        tool = "verify_check"
        view: PlanView | None = None
        if plan_id:
            try:
                view = self.store.plan(plan_id)
            except RemediationError as exc:
                return ToolResult[VerifyData](status="error", tool=tool, message=str(exc))
            if view.node_id != node_id:
                return ToolResult[VerifyData](status="rejected", tool=tool, message=f"方案 {plan_id} 属于节点 {view.node_id}，不是 {node_id}")
        if view is not None:
            probes = list(view.plan.get("verify_probes") or [])  # 记入事故的验收只按审批过的方案探针判定，调用方传的探针不算数
        try:
            result = run_probes(self.nodes, node_id, probes)
        except (UnknownNodeError, NodeStateError) as exc:
            return ToolResult[VerifyData](status="error", tool=tool, message=str(exc))
        if view is not None:
            done = self.store.executed_steps(plan_id)
            if view.incident_status == "executing" and len(done) == len(view.steps) and all(d["exit_code"] == 0 for d in done.values()):
                self.store.record_verify(view, result)  # 方案全部步骤执行成功后的验收：写入事故记录（通过即关闭事故）
            else:
                result["recorded"] = False
        data = VerifyData(node_id=node_id, all_passed=result["all_passed"],
                          results=[ProbeResult(probe_id=r["probe_id"], passed=r["passed"], observed=r["observed"], expected=r["expected"])
                                   for r in result["results"]])
        failed = [r["probe_id"] for r in result["results"] if not r["passed"]]
        return ToolResult[VerifyData](status="ok", tool=tool, data=data,
                                      message="全部通过" if not failed else f"未通过：{', '.join(failed)}")

    # ----- rollback_run -----

    def rollback(self, plan_id: str, trigger: str = "verify_failed") -> ToolResult[RollbackData]:
        tool = "rollback_run"

        def no(msg: str, status: str = "rejected") -> ToolResult[RollbackData]:
            return ToolResult[RollbackData](status=status, tool=tool, message=msg)  # type: ignore[arg-type]

        try:
            with self._plan_lock(plan_id):
                try:
                    view = self.store.plan(plan_id)
                except RemediationError as exc:
                    return no(str(exc), "error")
                if view.approval_state != "approved":
                    reason = f"回滚只在原审批范围内：方案 {plan_id} 审批状态为 {view.approval_state}"
                    self.store.record_denied(view, plan_id, None, reason)
                    return no(reason)
                if self.store.has_event(plan_id, "rollback", "rollback_done"):
                    return no(f"方案 {plan_id} 已回滚过，回滚只做一次")
                done = self.store.executed_steps(plan_id)
                if not done:
                    return no(f"方案 {plan_id} 还没有执行任何步骤，没有可回滚的改动")
                if view.incident_status not in _OPEN_FOR_ROLLBACK:  # resolved / dismissed / handoff 等已关闭或不在执行中的事故一律不回滚
                    reason = (f"事故 {view.incident_id} 已验收通过关闭，不回滚" if view.incident_status == "resolved" else
                              f"事故 {view.incident_id} 状态为 {view.incident_status}（已关闭或不在执行/验收中），不回滚")
                    self.store.record_denied(view, plan_id, None, reason)
                    return no(reason)
                results: list[RollbackStepResult] = []
                notes: list[str] = []
                # 失败的那一步 nodectl 没落盘，不回滚；残留差异由快照比对兜底。
                # 退出码 124（SSH 命令已发出但结果没读回）是「不确定是否执行」：按已执行处理，照样跑它的回滚命令
                ok_steps = [n for n, d in done.items() if d["exit_code"] in (0, UNCERTAIN_EXIT)]
                for n, d in done.items():
                    if d["exit_code"] == UNCERTAIN_EXIT:
                        notes.append(f"第 {n} 步结果不确定（退出码 {UNCERTAIN_EXIT}，远端可能已执行），按已执行处理并执行其回滚命令")
                    elif d["exit_code"] != 0:
                        notes.append(f"第 {n} 步执行失败（退出码 {d['exit_code']}），不执行其回滚命令，差异由快照比对与写回处理")
                order = sorted(ok_steps) if view.plan.get("rollback_order") == "forward" else sorted(ok_steps, reverse=True)
                redone = self._rolled_back_steps(plan_id)  # 上次回滚中途异常（没写 rollback_done）时已成功回滚的步骤，重试不再重放
                for step_no in order:
                    cmd = view.steps[step_no - 1]["rollback_command"]
                    if step_no in redone:
                        notes.append(f"第 {step_no} 步的回滚命令在上次中断的回滚里已成功执行（退出码 0），本次不重放")
                        results.append(RollbackStepResult(step_no=step_no, command=cmd, exit_code=0, output="（上次中断的回滚已执行，未重放）"))
                        continue
                    out = self._run_guarded(view, step_no, cmd, "rollback_step")
                    results.append(RollbackStepResult(step_no=step_no, command=cmd, exit_code=out[0], output=out[1]))
                    if out[0] != 0:
                        notes.append(f"第 {step_no} 步的回滚命令退出码 {out[0]}：{out[1][:200]}")
                restored, diff = self._restore_from_snapshot(view, results, notes)
                pack = self._evidence_pack(view, done, results, restored, diff, trigger, notes)
                self.store.finish_rollback(view, restored, diff, trigger, pack)
        except GateBusy as exc:
            return no(str(exc))
        if self.notifier is not None:
            self.notifier.notify(NotifyMessage("rolled_back", view.incident_id, view.node_id, view.plan.get("rule", "") or plan_id,
                                               "critical", pack["summary"]), actor="safety", trace_id=plan_id)
        return ToolResult[RollbackData](status="ok", tool=tool,
                                        data=RollbackData(plan_id=plan_id, snapshot_id=view.snapshot_id, steps=results, restored=restored),
                                        message=("已恢复到执行前快照" if restored else "已回滚，与快照仍有差异：" + "；".join(diff[:5]))
                                                + "；事故标记为已回滚，转人工复核")

    def _rolled_back_steps(self, plan_id: str) -> set[int]:
        return {int(e["step_no"]) for e in self.store.events(plan_id) if e["event_type"] == "rollback" and e["step_no"] is not None
                and e["exit_code"] == 0 and (e["payload"] or {}).get("event") == "rollback_step"}

    def _run_guarded(self, view: PlanView, step_no: int | None, cmd: str, kind: str) -> tuple[int, str]:
        verdict = command_filter.check(cmd, view.node_id)
        if not verdict.allowed:
            self.store.record_blocked(view, view.plan_id, step_no, cmd, verdict.rule or "unknown", verdict.reason, stage=kind)
            return 126, f"安全过滤拦截（{verdict.rule}）：{verdict.reason}"
        res = self.channel.run(issue(view.plan_id, step_no or 0, view.node_id, cmd, "rollback" if kind == "rollback_step" else "restore"))
        self.store.record_rollback_step(view, step_no, cmd, res.exit_code, res.stdout, res.stderr, res.duration_ms, kind)
        return res.exit_code, (res.stdout or res.stderr)

    def _restore_from_snapshot(self, view: PlanView, results: list[RollbackStepResult], notes: list[str]) -> tuple[bool, list[str]]:
        snapshot = self.store.snapshot(view.snapshot_id) if view.snapshot_id else None
        if snapshot is None:
            return False, ["没有执行前快照，无法比对"]
        cfg_diff, _ = snap.diff(snapshot, self.nodes.load(view.node_id))
        if cfg_diff:  # 回滚命令之后配置仍与快照不一致：按快照原值写回（同样过滤、走通道、记审计）
            state = self.nodes.load(view.node_id)
            for key, old in snapshot["config"].items():
                if state.config.get(key) != old:
                    cmd = f"nodectl --node {view.node_id} config set {shlex.quote(key)} {shlex.quote(render_value(old))}"
                    out = self._run_guarded(view, None, cmd, "restore_from_snapshot")  # 不属于任何方案步骤：审计 step_no 留空，按 payload.event 区分
                    results.append(RollbackStepResult(step_no=0, command=cmd, exit_code=out[0], output=out[1]))
            notes.append("回滚命令执行后配置与快照不一致，已按快照原值写回：" + "；".join(cfg_diff))
        cfg_diff, fp_diff = snap.diff(snapshot, self.nodes.load(view.node_id))
        diff = cfg_diff + fp_diff
        return not diff, diff

    def _evidence_pack(self, view: PlanView, done: dict[int, dict[str, Any]], results: list[RollbackStepResult], restored: bool,
                       diff: list[str], trigger: str, notes: list[str]) -> dict[str, Any]:
        events = self.store.events(view.plan_id)
        verify = next((e for e in reversed(events) if e["event_type"] == "verify"), None)
        failed = [r for r in ((verify or {}).get("payload") or {}).get("results", []) if not r.get("passed")]
        conn = self.store._open()  # noqa: SLF001
        try:
            inc = self.store.incident(conn, view.incident_id)
        finally:
            conn.close()
        trig_cn = {"verify_failed": "验收探针未通过", "exec_failed": "执行异常"}.get(trigger, trigger)
        evidence = [{"kind": "other", "ref": f"exec_step {view.plan_id}#{n}", "summary": f"$ {d['command']} → 退出码 {d['exit_code']}；"
                     f"{(d['stdout'] or d['stderr'] or '')[:300]}"} for n, d in sorted(done.items())]
        evidence += [{"kind": "probe", "ref": f"verify_check {view.plan_id}/{r['probe_id']}",
                      "summary": f"{r['probe_id']}（{r.get('type')} {r.get('target')}）期望 {r.get('expected')!r}，实测 {r.get('observed')!r}"[:500]}
                     for r in failed]
        evidence += [{"kind": "other", "ref": f"rollback {view.plan_id}#{r.step_no}", "summary": f"$ {r.command} → 退出码 {r.exit_code}；{r.output[:300]}"}
                     for r in results]
        summary = (f"{view.node_id} 事故 {view.incident_id} 按方案 {view.plan_id}（{len(view.steps)} 步，审批人 {view.approver}）自动修复，"
                   f"{trig_cn}" + (f"（{'、'.join(r['probe_id'] for r in failed)}）" if failed else "") +
                   f"，已按回滚命令回滚{'并恢复到执行前快照 ' + str(view.snapshot_id) if restored else '，但与快照仍有差异'}。"
                   "故障仍在，转人工复核。")
        return {"summary": summary, "root_cause": inc.get("root_cause") or "（诊断根因见事故记录）", "evidence": evidence[:200],
                "excluded": [], "suggested_actions": [
                    f"人工核对验收失败原因：{'；'.join(str(r.get('observed')) for r in failed)[:300]}" if failed else "人工核对执行异常原因（见执行输出）",
                    "确认原因后由值班人员重新诊断或手工处置；再次自动执行须重新提交方案并审批",
                    *([f"回滚后仍有差异：{'；'.join(diff[:5])}"] if diff else []), *notes]}
