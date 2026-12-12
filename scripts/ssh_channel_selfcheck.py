"""SSH 执行通道自检（三期，企业接口 #7 真实现）：经真实 SSH 协议对本地模拟节点连通验证。临时目录里跑。

    uv run python scripts/ssh_channel_selfcheck.py

1. 本机起模拟节点 SSH 端点（opsagent.nodes.sshd，paramiko 服务端，只绑 127.0.0.1、只认公钥、只认 nodectl），
   临时生成主机密钥、客户端密钥、authorized_keys、known_hosts（只在临时目录，不进仓库）。
2. 配置开关：OPSAGENT_EXEC_CHANNEL=ssh 时主机、账号、私钥路径、主机指纹文件缺一项即启动报错。
3. 端到端：执行通道切到 ssh，跑一遍 S02 处置闭环（诊断 → 方案 → 审批 → MCP exec_step_run 经 SSH 执行 → 验收关闭）；
   SSH 端点收到的命令与审计 exec_step 一致，审计记录的通道是 ssh。
4. 通道层不许绕过：未批方案的 exec_step_run 在服务端被拒、SSH 端点一条命令都没收到；黑名单命令在发出前被拦。
5. 安全默认：主机指纹不符拒绝连接；未授权的私钥登录失败；经 SSH 发非 nodectl 命令，端点返回 127。
6. 四期：命令发出后读超时返回 124（与连接失败的 255 分开），连接失败仍为 255。
全部通过退出码 0。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import paramiko

from opsagent.agent.diagnosis import DiagnosisService
from opsagent.agent.mcp_client import McpToolClient
from opsagent.agent.patrol import Patrol
from opsagent.agent.remediation import RemediationService
from opsagent.config import ConfigError, load_settings
from opsagent.nodes.injector import Injector
from opsagent.nodes.sshd import NodeSshd
from opsagent.nodes.store import NodeStore
from opsagent.safety.channel import SshChannel, issue
from opsagent.safety.executor import ExecutionGate
from opsagent.store.incidents import list_incidents
from opsagent.store.sql import Database

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    if not ok:
        _failures.append(name)
    return ok


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="opsagent-ssh-") as tmp:
        base = Path(tmp)
        keys = base / "keys"
        keys.mkdir()
        host_key = paramiko.RSAKey.generate(3072)
        client_key = paramiko.RSAKey.generate(3072)
        stranger = paramiko.RSAKey.generate(3072)
        client_key.write_private_key_file(str(keys / "id_rsa"))
        stranger.write_private_key_file(str(keys / "stranger_rsa"))
        s = replace(load_settings(), data_dir=base / "data", db_path=base / "data" / "ops-agent.db")
        (base / "data").mkdir()
        store = NodeStore.from_settings(s)
        store.ensure_initialized()
        srv = NodeSshd(store, host_key, {(client_key.get_name(), client_key.get_base64())}, user="opsagent")
        srv.start()
        host, port = srv.address[0], srv.address[1]
        (keys / "known_hosts").write_text(f"[{host}]:{port} {host_key.get_name()} {host_key.get_base64()}\n", encoding="utf-8")
        (keys / "wrong_known_hosts").write_text(f"[{host}]:{port} {stranger.get_name()} {stranger.get_base64()}\n", encoding="utf-8")
        print(f"模拟节点 SSH 端点 {host}:{port}（paramiko {paramiko.__version__}）")
        try:
            env = {"OPSAGENT_EXEC_CHANNEL": "ssh", "OPSAGENT_SSH_HOST": host, "OPSAGENT_SSH_PORT": str(port), "OPSAGENT_SSH_USER": "opsagent"}
            try:
                load_settings(env)
                missing_err = False
            except ConfigError:
                missing_err = True
            check("配置开关：切 ssh 但缺私钥路径与主机指纹文件，启动即报错", missing_err)
            ok_env = {**env, "OPSAGENT_SSH_KEY_PATH": str(keys / "id_rsa"), "OPSAGENT_SSH_KNOWN_HOSTS": str(keys / "known_hosts")}
            loaded = load_settings(ok_env)
            check("配置开关：主机、端口、账号、私钥路径、主机指纹文件齐全可加载，私钥路径不进 repr",
                  loaded.exec_channel == "ssh" and str(keys / "id_rsa") not in repr(loaded))
            ss = replace(s, exec_channel="ssh", ssh_host=host, ssh_port=port, ssh_user="opsagent",
                         ssh_key_path=str(keys / "id_rsa"), ssh_known_hosts=str(keys / "known_hosts"))

            # ---- 端到端闭环（MCP 子进程里的执行通道同样是 ssh） ----
            inj = Injector.from_settings(ss)
            inj.reset()
            inj.inject("S02")
            Patrol.from_settings(ss).run_once()
            iid = next(i for i in list_incidents(Database(ss)) if i["node_id"] == "prod-app-01")["incident_id"]
            asyncio.run(DiagnosisService(ss).diagnose_incident(iid))
            svc = RemediationService(ss)
            pid = asyncio.run(svc.propose(iid))["result"]["data"]["plan_id"]

            async def call(tool: str, args: dict) -> dict:
                async with McpToolClient(ss, timeout_s=60) as c:
                    return await c.call(tool, args)

            n0 = len(srv.commands)
            early = asyncio.run(call("exec_step_run", {"plan_id": pid, "step_no": 1}))
            check("未批方案经 ssh 通道：服务端拒绝，SSH 端点一条命令都没收到", early.get("status") == "rejected" and len(srv.commands) == n0,
                  early.get("message", ""))
            svc.store.decide(pid, "approved", "陈默", None)
            rep = asyncio.run(svc.execute(pid))
            ev = [e for e in svc.store.events(pid) if e["event_type"] == "exec_step"]
            check("端到端：S02 方案经 SSH 通道执行 → 验收通过 → 事故 resolved", rep.outcome == "resolved", f"outcome={rep.outcome}")
            check("SSH 端点收到的命令就是审计里执行的命令，审计记录通道 ssh",
                  bool(ev) and all(e["command"] in srv.commands for e in ev) and all((e["payload"] or {}).get("channel") == "ssh" for e in ev),
                  f"端点收到 {srv.commands[n0:]}；退出码 {[e['exit_code'] for e in ev]}；stdout {ev[0]['stdout'] if ev else ''}")

            gate = ExecutionGate(ss)
            ro = "nodectl --node prod-app-01 service status --name saas-api"
            r = gate.channel.run(issue(pid, 1, "prod-app-01", ro, "step"))
            check("经 SSH 读回服务状态（真实 SSH 往返）", r.exit_code == 0 and '"state": "running"' in r.stdout and r.channel == "ssh", r.stdout[:80])
            n1 = len(srv.commands)
            rb = gate.channel.run(issue(pid, 1, "prod-app-01", "reboot", "step"))
            check("黑名单命令在通道层发出前就被拦，SSH 端点没收到", rb.refused and len(srv.commands) == n1, rb.stderr[:60])

            wrong = SshChannel(gate._approval_state, replace(ss, ssh_known_hosts=str(keys / "wrong_known_hosts")))
            r = wrong.run(issue(pid, 1, "prod-app-01", ro, "step"))
            check("主机指纹不符：拒绝连接（不自动信任）", r.exit_code == 255 and "指纹" in r.stderr, r.stderr[:80])
            n2 = len(srv.commands)
            bad = SshChannel(gate._approval_state, replace(ss, ssh_key_path=str(keys / "stranger_rsa")))
            r = bad.run(issue(pid, 1, "prod-app-01", ro, "step"))
            check("未授权私钥：登录失败，端点没执行任何命令", r.exit_code == 255 and len(srv.commands) == n2, r.stderr[:80])
            probe_cli = paramiko.SSHClient()
            probe_cli.load_host_keys(str(keys / "known_hosts"))
            probe_cli.set_missing_host_key_policy(paramiko.RejectPolicy())
            try:
                probe_cli.connect(host, port=port, username="opsagent", pkey=stranger, look_for_keys=False, allow_agent=False)
                auth_refused = False
            except paramiko.AuthenticationException:
                auth_refused = True
            finally:
                probe_cli.close()
            check("未授权私钥直连：服务端拒绝公钥认证（AuthenticationException）", auth_refused)
            cli = paramiko.SSHClient()
            cli.load_host_keys(str(keys / "known_hosts"))
            cli.set_missing_host_key_policy(paramiko.RejectPolicy())
            cli.connect(host, port=port, username="opsagent", key_filename=str(keys / "id_rsa"), look_for_keys=False, allow_agent=False)
            _, out, err = cli.exec_command("cmd.exe /c whoami")
            code = out.channel.recv_exit_status()
            msg = err.read().decode()
            cli.close()
            check("经 SSH 发非 nodectl 命令：端点拒绝执行（退出码 127）", code == 127, msg.strip())

            # ---- 四期：读超时与连接失败分开报（三期记账第 7 项之 4） ----
            real_run = srv.ctl.run

            def slow_run(cmd: str):  # 端点收到命令后迟迟不回：模拟远端命令卡住
                import time  # noqa: PLC0415

                time.sleep(3)
                return real_run(cmd)

            srv.ctl.run = slow_run
            try:
                slow = SshChannel(gate._approval_state, replace(ss, ssh_timeout_s=1))
                r_slow = slow.run(issue(pid, 1, "prod-app-01", ro, "step"))
            finally:
                srv.ctl.run = real_run
            check("读超时：命令已发出但输出没读完，返回 124 并提示须人工核对（不再与连接失败共用 255）",
                  r_slow.exit_code == 124 and "读超时" in r_slow.stderr, r_slow.stderr[:90])
            probe_sock = __import__("socket").socket()
            probe_sock.bind(("127.0.0.1", 0))
            dead_port = probe_sock.getsockname()[1]
            probe_sock.close()
            dead = SshChannel(gate._approval_state, replace(ss, ssh_port=dead_port, ssh_timeout_s=2))
            r_dead = dead.run(issue(pid, 1, "prod-app-01", ro, "step"))
            check("连接失败（端口无人监听）：仍返回 255「连接失败」", r_dead.exit_code == 255 and "连接" in r_dead.stderr, r_dead.stderr[:80])
        finally:
            srv.stop()
    print()
    if _failures:
        print(f"SSH 通道自检失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("SSH 通道自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
