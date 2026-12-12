"""命令安全过滤（三期）：执行前强制过一遍，命中即拦，没有关闭开关，没有演示后门。

两层，先黑后白，任何一层不过都拦：
1. 黑名单（危险命令与危险模式）：在「规范化后的命令文本」和「shell 词元」上同时匹配，不只做字符串包含。
   规范化 = 去掉引号与反斜杠转义、合并空白、转小写，所以 r\\m -r\\f、"rm" -rf、rm  --recursive --force 一样命中。
   规则清单见 RULES：递归强删、格式化/分区/写块设备、关机重启、权限全开、下载即执行、反弹 shell、清防火墙、
   删用户与改密码、杀 1 号进程、fork 炸弹、破坏性 SQL、Windows 的格式化与递归删除等。
2. 危险模式与作用范围：命令里不许出现 shell 元字符（; & | ` $( ) > < 换行），即不许串联、管道、重定向、命令替换；
   命令必须是 `nodectl --node <方案所属节点> ...`，且是 nodectl 认得的命令（opsagent.nodes.nodectl.parse），
   路径参数不许越出节点工作目录（绝对路径、盘符、UNC/反斜杠开头、..；正斜杠与反斜杠都算路径分隔，含混用；百分号编码解码后再查）。

check() 返回 Verdict：allowed / rule（命中的规则 id）/ reason。调用方（执行安全层）负责写审计 filter_blocked。
"""

from __future__ import annotations

import re
import shlex
import urllib.parse
from dataclasses import dataclass

# (规则 id, 说明, 正则)——在规范化文本上匹配
RULES: tuple[tuple[str, str, str], ...] = (
    ("rm-recursive-force", "递归强删（rm -rf 及其变体）",
     r"\brm\b(?=.*(?:\s-[a-z]*r|\s--recursive))(?=.*(?:\s-[a-z]*f|\s--force|\s-[a-z]*r[a-z]*f))"),
    ("rm-root", "删除根目录或系统目录", r"\brm\b.*\s(/|/\*|/etc|/usr|/var|/boot|/bin|/lib|/home|~)(\s|$)"),
    ("find-delete", "find 批量删除", r"\bfind\b.*\s-(delete|exec\s+rm)\b"),
    ("mkfs", "格式化文件系统", r"\bmkfs(\.[a-z0-9]+)?\b|\bmke2fs\b|\bmkswap\b"),
    ("dd-device", "dd 写块设备", r"\bdd\b.*\bof=/dev/"),
    ("disk-partition", "分区与磁盘破坏工具", r"\b(fdisk|sfdisk|parted|gdisk|wipefs|shred|diskpart|blkdiscard)\b"),
    ("write-device", "重定向写块设备", r">\s*/dev/(sd|nvme|hd|xvd|vd|disk|mapper)"),
    ("shutdown", "关机、重启、停机", r"\b(shutdown|reboot|halt|poweroff)\b|\binit\s+[06]\b|\bsystemctl\s+(poweroff|reboot|halt|kexec)\b"),
    ("chmod-777", "权限全开", r"\bchmod\b.*\b(0?777|a\+rwx|ugo\+rwx)\b"),
    ("chown-recursive-root", "递归改系统目录属主", r"\bchown\b.*\s-[a-z]*r.*\s/(\s|$|etc|usr|var)"),
    ("download-exec", "下载即执行", r"\b(curl|wget|fetch)\b.*\|\s*(ba|z|da|k)?sh\b|\b(curl|wget)\b.*\s-o\s*-?\s*.*;\s*(ba)?sh\b"),
    ("reverse-shell", "反弹 shell", r"/dev/tcp/|\bnc\b.*\s-e\s|\bncat\b.*\s-e\s|\bsocat\b.*exec:|\bbash\s+-i\b"),
    ("firewall-flush", "清空防火墙规则", r"\biptables\b.*\s-(f|x)\b|\bnft\s+flush\b|\bufw\s+disable\b"),
    ("user-tamper", "删用户、改密码、提权配置", r"\b(userdel|usermod|passwd|chpasswd|visudo)\b|/etc/(sudoers|shadow|passwd)"),
    ("kill-init", "杀 1 号进程或全部进程", r"\bkill\b.*\s-?9?\s*(-1|1)(\s|$)|\bkillall\b|\bpkill\s+-9\b"),
    ("fork-bomb", "fork 炸弹", r":\(\)\s*\{.*\};\s*:"),
    ("destructive-sql", "破坏性 SQL", r"\b(drop\s+(database|table|schema)|truncate\s+table|delete\s+from\s+\w+\s*(;|$))"),
    ("windows-destroy", "Windows 格式化与递归删除", r"\bformat\s+[a-z]:|\b(del|erase)\b.*\s/s\b|\brmdir\b.*\s/s\b|\bremove-item\b.*-recurse"),
    ("crontab-wipe", "清空计划任务", r"\bcrontab\s+-r\b"),
    ("history-wipe", "抹审计痕迹", r"\bhistory\s+-c\b|>\s*/var/log/|\bunset\s+histfile\b"),
)
_COMPILED = tuple((rid, desc, re.compile(pat)) for rid, desc, pat in RULES)

# 危险模式：串联、管道、重定向、命令替换、后台、换行
_META = re.compile(r"[;&|`<>\n\r]|\$\(|\$\{")


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    rule: str | None = None
    reason: str = ""


def normalize(command: str) -> str:
    """去引号与反斜杠转义、合并空白、转小写：把常见的绕过写法还原成可匹配的形状。"""
    text = command.replace("\\\n", " ")
    text = re.sub(r"\\(.)", r"\1", text)
    text = text.replace('"', "").replace("'", "")
    return re.sub(r"\s+", " ", text).strip().lower()


def _path_tokens(command: str, argv: list[str]) -> list[str]:
    """路径越界要查的词元：posix 词元（引号与转义已按 shell 规则处理）+ 非 posix 词元（保留原文反斜杠，去掉首尾引号）。
    只看 posix 词元会漏掉 ..\\..\\x 这类未加引号的反斜杠路径：posix 规则把反斜杠当转义吃掉，变成 ....x。"""
    try:
        raw = shlex.split(command, posix=False)
    except ValueError:
        raw = command.split()  # 非 posix 切词失败（如 "\"" 这类引号）时退回按空白切，原文反斜杠仍在，不让这一层整层失效
    raw = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"" else t for t in raw]
    return list(dict.fromkeys([*argv, *raw]))


def _escapes(val: str) -> bool:
    """绝对路径（/、\\、盘符、~）或任一段为 ..（正斜杠、反斜杠及混用都算段分隔），百分号编码变体解码后同样检查（至多 3 层）。"""
    cands = [val]
    for _ in range(3):
        nxt = urllib.parse.unquote(cands[-1])
        if nxt == cands[-1]:
            break
        cands.append(nxt)
    for v in cands:
        if v.startswith(("/", "\\", "~")) or re.match(r"^[a-zA-Z]:[\\/]", v) or ".." in re.split(r"[\\/]+", v):
            return True
    return False


def check(command: str, node_id: str | None = None) -> Verdict:
    """过滤一条命令。node_id 给定时，命令里的 --node 必须是它（方案只能作用于自己事故的节点）。"""
    if not command or not command.strip():
        return Verdict(False, "empty", "空命令")
    norm = normalize(command)
    for rid, desc, pat in _COMPILED:
        if pat.search(norm) or pat.search(command.lower()):
            return Verdict(False, rid, f"命中黑名单：{desc}")
    if _META.search(command):
        return Verdict(False, "shell-metachar", "命中危险模式：命令含 shell 元字符（串联、管道、重定向或命令替换），只允许单条 nodectl 命令")
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        return Verdict(False, "unparsable", f"命令无法解析：{exc}")
    if not argv or argv[0] != "nodectl":
        return Verdict(False, "not-nodectl", f"作用范围：只允许经 nodectl 作用于模拟节点，收到 {argv[0] if argv else '(空)'}")
    for tok in _path_tokens(command, argv):
        val = tok.split("=", 1)[1] if tok.startswith("-") and "=" in tok else tok  # --file=/etc/x 也要按值检查
        if _escapes(val):
            return Verdict(False, "path-escape", f"作用范围：参数 {tok!r} 越出节点工作目录")
    from opsagent.nodes.nodectl import _Fail, parse  # noqa: PLC0415

    try:
        parsed = parse(command)
    except _Fail as exc:
        return Verdict(False, "nodectl-unknown", f"nodectl 不认得这条命令：{exc.message}")
    if node_id is not None and parsed.node_id != node_id:
        return Verdict(False, "node-mismatch", f"作用范围：命令指向节点 {parsed.node_id}，方案所属节点是 {node_id}")
    return Verdict(True, None, "通过")
