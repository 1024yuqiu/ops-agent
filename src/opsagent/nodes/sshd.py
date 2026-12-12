"""模拟节点的 SSH 端点（三期，企业接口 #7 的本地真实目标）：一个只认 nodectl 的最小 SSH 服务端（paramiko）。

    uv run ops-agent-sshd --port 2222 --host-key var/ssh/host_rsa --authorized-keys var/ssh/authorized_keys

- 只绑回环地址（默认 127.0.0.1），只接受公钥登录（authorized_keys 里的公钥），不开 shell、不开端口转发、不开 SFTP；
- 只接受 exec 请求，命令必须以 nodectl 开头，按 posix 规则切词后交给 NodeCtl 在本机模拟节点上执行，别的命令退出码 127；
- 主机密钥文件不存在时生成一把 RSA 3072 并写入（文件只在本机，不进仓库）。
执行通道（opsagent.safety.channel.SshChannel）对它的连通验证，就是对「真机 SSH + nodectl」的同一条代码路径的验证。
边界：切到真机时，方案命令（执行与回滚）改配置即可经 SSH 下发；但执行前快照、验收探针与回滚后的快照比对仍读本机模拟节点状态
（opsagent.safety.executor 里的 NodeStore），接真机前还须把这三项改成经通道调用的只读 nodectl 命令（见 README「已知限制」）。
数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import argparse
import shlex
import socket
import sys
import threading
from pathlib import Path

import paramiko

from opsagent.nodes.nodectl import NodeCtl
from opsagent.nodes.store import NodeStore

_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def load_or_create_host_key(path: Path) -> paramiko.PKey:
    if path.exists():
        return paramiko.RSAKey.from_private_key_file(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    key = paramiko.RSAKey.generate(3072)
    key.write_private_key_file(str(path))
    return key


def read_authorized(path: Path) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and not line.startswith("#"):
            out.add((parts[0], parts[1]))
    return out


class _Server(paramiko.ServerInterface):
    def __init__(self, authorized: set[tuple[str, str]], user: str) -> None:
        self.authorized = authorized
        self.user = user
        self.command: bytes | None = None
        self.ready = threading.Event()

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        if username == self.user and (key.get_name(), key.get_base64()) in self.authorized:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_password(self, username: str, password: str) -> int:
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel: paramiko.Channel, command: bytes) -> bool:
        self.command = command
        self.ready.set()
        return True

    def check_channel_shell_request(self, channel: paramiko.Channel) -> bool:
        return False

    def check_channel_pty_request(self, *args) -> bool:  # noqa: ANN002
        return False


class NodeSshd:
    def __init__(self, store: NodeStore, host_key: paramiko.PKey, authorized: set[tuple[str, str]], user: str = "opsagent",
                 host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in _LOOPBACK:
            raise ValueError("模拟节点 SSH 端点只许绑回环地址")
        self.ctl = NodeCtl(store)
        self.host_key = host_key
        self.authorized = authorized
        self.user = user
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(16)
        self.address = self.sock.getsockname()
        self._stop = threading.Event()
        self.commands: list[str] = []  # 收到的命令（自检核对用）

    def serve_forever(self) -> None:
        self.sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                client, _ = self.sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _handle(self, client: socket.socket) -> None:
        transport = paramiko.Transport(client)
        try:
            transport.add_server_key(self.host_key)
            server = _Server(self.authorized, self.user)
            try:
                transport.start_server(server=server)
            except paramiko.SSHException:
                return
            chan = transport.accept(20)
            if chan is None:
                return
            if not server.ready.wait(10) or server.command is None:
                chan.close()
                return
            text = server.command.decode("utf-8", errors="replace")
            self.commands.append(text)
            try:
                argv = shlex.split(text, posix=True)
            except ValueError:
                argv = []
            if not argv or argv[0] != "nodectl":
                chan.sendall_stderr(f"not allowed: only nodectl commands are accepted\n".encode())
                chan.send_exit_status(127)
            else:
                res = self.ctl.run(shlex.join(argv))
                if res.stdout:
                    chan.sendall((res.stdout + "\n").encode("utf-8"))
                if res.stderr:
                    chan.sendall_stderr((res.stderr + "\n").encode("utf-8"))
                chan.send_exit_status(res.exit_code)
            chan.shutdown_write()
            chan.close()
        finally:
            transport.close()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    from opsagent.config import load_settings  # noqa: PLC0415

    ap = argparse.ArgumentParser(description="模拟节点 SSH 端点（只认 nodectl，只绑回环地址）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--user", default="opsagent")
    ap.add_argument("--host-key", required=True)
    ap.add_argument("--authorized-keys", required=True)
    args = ap.parse_args(argv)
    settings = load_settings()
    srv = NodeSshd(NodeStore.from_settings(settings), load_or_create_host_key(Path(args.host_key)),
                   read_authorized(Path(args.authorized_keys)), args.user, args.host, args.port)
    print(f"模拟节点 SSH 端点 {srv.address[0]}:{srv.address[1]}（用户 {args.user}，只认 nodectl；数据均为虚构，仅做演示用途）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
