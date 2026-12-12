"""执行通道（三期，企业接口 #7）：把一条已放行的 nodectl 命令送到节点上执行。

两种通道，由 OPSAGENT_EXEC_CHANNEL 切换：
- sim（默认）：本机模拟节点，进程内调用 nodectl（opsagent.nodes.nodectl.NodeCtl）；
- ssh：经 SSH 到 OPSAGENT_SSH_HOST 执行远端 nodectl（paramiko；只用密钥登录，主机指纹必须预先登记在
  OPSAGENT_SSH_KNOWN_HOSTS 里，未知主机直接拒绝，不自动信任）。自检与演示时指向本机的模拟节点 SSH 端点
  （opsagent.nodes.sshd）。切真机时方案命令的下发只改配置（主机、端口、账号、私钥路径、主机指纹文件）；
  但执行前快照、验收探针与回滚后的快照比对仍读本机模拟节点状态（safety.executor 的 NodeStore），
  接真机前还须把这三项改成经本通道调用的只读 nodectl 命令。

通道层不许绕过审批与安全过滤：
1. 只收执行安全层签发的 Ticket（HMAC 签名，密钥是进程内随机数；签发只在 safety.executor 审批校验与过滤通过后发生）。
   这一条防的是「拼一个票据对象直接调通道」；Python 进程内拦不住有意调用 issue() 的代码，所以还有下面两条独立复核；
2. 收到后自己再过一遍命令安全过滤（命中即拒，不依赖上游已经过滤过）；
3. 回库核对一次方案审批状态（approved 才执行）。
任何一条不满足返回 ChannelResult(refused=True)，不碰节点。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import shlex
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from opsagent.config import Settings
from opsagent.safety import command_filter

_TICKET_KEY = secrets.token_bytes(32)  # 进程内随机，每次启动不同；不落盘、不进日志
KINDS = ("step", "rollback", "restore")
UNCERTAIN_EXIT = 124  # SSH：命令已发出但结果没读回（读超时 / 会话中断），远端可能已执行；执行安全层回滚时按已执行处理


@dataclass(frozen=True)
class Ticket:
    plan_id: str
    step_no: int
    node_id: str
    command: str
    kind: str  # step / rollback / restore
    signature: str = field(repr=False, default="")

    def payload(self) -> bytes:
        return "\x1f".join((self.plan_id, str(self.step_no), self.node_id, self.command, self.kind)).encode()


def _sign(t: Ticket) -> str:
    return hmac.new(_TICKET_KEY, t.payload(), hashlib.sha256).hexdigest()


def issue(plan_id: str, step_no: int, node_id: str, command: str, kind: str) -> Ticket:
    """签发执行票据。只应由 safety.executor 在审批校验与命令过滤都通过后调用。"""
    if kind not in KINDS:
        raise ValueError(f"票据类型只能是 {KINDS}")
    t = Ticket(plan_id, step_no, node_id, command, kind)
    return Ticket(plan_id, step_no, node_id, command, kind, _sign(t))


def verify_ticket(t: Ticket) -> bool:
    return bool(t.signature) and hmac.compare_digest(t.signature, _sign(t))


@dataclass
class ChannelResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    channel: str
    refused: bool = False


class ApprovalLookup(Protocol):
    def __call__(self, plan_id: str) -> str | None: ...


class ExecChannel:
    name = "base"

    def __init__(self, approval_lookup: ApprovalLookup) -> None:
        self._approval = approval_lookup

    def run(self, ticket: Ticket) -> ChannelResult:
        refused = self._guard(ticket)
        if refused:
            return ChannelResult(126, "", refused, 0, self.name, refused=True)
        t0 = time.perf_counter()
        code, out, err = self._exec(ticket)
        return ChannelResult(code, out, err, int((time.perf_counter() - t0) * 1000), self.name)

    def _guard(self, t: Ticket) -> str | None:
        if not isinstance(t, Ticket) or not verify_ticket(t):
            return "通道拒绝：没有执行安全层签发的有效票据（不许绕过审批与安全过滤直接调通道）"
        verdict = command_filter.check(t.command, t.node_id)
        if not verdict.allowed:
            return f"通道拒绝：命令安全过滤不通过（{verdict.rule}：{verdict.reason}）"
        state = self._approval(t.plan_id)
        if state != "approved":
            return f"通道拒绝：方案 {t.plan_id} 审批状态为 {state}，不是 approved"
        return None

    def _exec(self, t: Ticket) -> tuple[int, str, str]:  # pragma: no cover - 子类实现
        raise NotImplementedError


class SimChannel(ExecChannel):
    """本机模拟节点：进程内执行 nodectl。"""

    name = "sim"

    def __init__(self, approval_lookup: ApprovalLookup, settings: Settings) -> None:
        super().__init__(approval_lookup)
        from opsagent.nodes.nodectl import NodeCtl  # noqa: PLC0415
        from opsagent.nodes.store import NodeStore  # noqa: PLC0415

        self._ctl = NodeCtl(NodeStore.from_settings(settings))

    def _exec(self, t: Ticket) -> tuple[int, str, str]:
        r = self._ctl.run(t.command)
        return r.exit_code, r.stdout, r.stderr


class SshChannel(ExecChannel):
    """经 SSH 执行远端 nodectl。密钥登录、主机指纹强校验、超时；一条命令一个会话。"""

    name = "ssh"

    def __init__(self, approval_lookup: ApprovalLookup, settings: Settings) -> None:
        super().__init__(approval_lookup)
        self.s = settings

    def remote_command(self, command: str) -> str:
        argv = shlex.split(command, posix=True)
        return shlex.join([*shlex.split(self.s.ssh_nodectl, posix=True), *argv[1:]])

    def _exec(self, t: Ticket) -> tuple[int, str, str]:
        import paramiko  # noqa: PLC0415

        s = self.s
        client = paramiko.SSHClient()
        try:
            client.load_host_keys(s.ssh_known_hosts)
        except OSError as exc:
            return 255, "", f"SSH 通道：读不到主机指纹文件：{exc}"
        client.set_missing_host_key_policy(paramiko.RejectPolicy())  # 未登记的主机一律拒绝，不自动信任
        try:
            client.connect(s.ssh_host, port=s.ssh_port, username=s.ssh_user, key_filename=s.ssh_key_path,
                           look_for_keys=False, allow_agent=False, timeout=s.ssh_timeout_s,
                           auth_timeout=s.ssh_timeout_s, banner_timeout=s.ssh_timeout_s)
        except paramiko.BadHostKeyException as exc:
            client.close()
            return 255, "", f"SSH 通道：主机指纹不符，拒绝连接：{exc}"
        except paramiko.SSHException as exc:
            client.close()
            return 255, "", f"SSH 通道：{type(exc).__name__}: {exc}"
        except OSError as exc:  # 含连接超时
            client.close()
            return 255, "", f"SSH 通道：连接 {s.ssh_host}:{s.ssh_port} 失败：{exc}"
        try:  # 已连上：此后的超时或会话中断都是「命令已发出、结果没读回」，远端可能已执行（退出码 124，同 timeout(1) 的约定），与连接失败（255）分开报
            _, stdout, stderr = client.exec_command(self.remote_command(t.command), timeout=s.ssh_timeout_s)
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            code = stdout.channel.recv_exit_status()
            return code, out.rstrip("\n"), err.rstrip("\n")
        except TimeoutError as exc:
            return UNCERTAIN_EXIT, "", (f"SSH 通道：命令已发出，{s.ssh_timeout_s} 秒内没有读完输出（读超时）；远端是否执行完不确定，须人工核对：{exc}")
        except (paramiko.SSHException, OSError) as exc:
            return UNCERTAIN_EXIT, "", f"SSH 通道：命令发出后会话中断（{type(exc).__name__}: {exc}）；远端是否执行完不确定，须人工核对"
        finally:
            client.close()


def build_channel(settings: Settings, approval_lookup: Callable[[str], str | None]) -> ExecChannel:
    if settings.exec_channel == "ssh":
        return SshChannel(approval_lookup, settings)
    return SimChannel(approval_lookup, settings)
