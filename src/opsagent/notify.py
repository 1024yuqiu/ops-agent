"""通知出口（二期第 4 单，企业接口 #5）：企业微信 / 钉钉 / 飞书机器人 Webhook 与 SMTP 邮件，四种通道一个统一发送接口。

用法：Notifier.from_settings(settings) 按 OPSAGENT_NOTIFY_CHANNEL 选通道（none = 不通知，返回 None）；
notifier.notify(NotifyMessage(...), actor=...) 发一条，返回是否成功。

触发点（接线在 store 层，不改告警/诊断的既有口径）：
- 新事故生成：IncidentStore.raise_alert 新建事故（RaiseResult.created）后发 incident_opened，不含根因；并入已有事故不发。
- 诊断出转人工结论：DiagnosisStore.conclude 把事故推进到 handoff 后发 handoff，含根因摘要。
只发摘要（事故号、节点、规则、级别、摘要/根因，各段截断），不发证据全文。

失败口径：任何发送异常（超时、连接失败、HTTP 非 2xx、机器人返回错误码、SMTP 错误）都被吞在 notify() 里，
只写日志（logger opsagent.notify）与审计（audit_log note，payload.event = notify_sent / notify_failed），
不向调用方抛异常；错误文本里的 Webhook 地址、密钥、SMTP 密码会被抹掉。发送带超时（OPSAGENT_NOTIFY_TIMEOUT_S，默认 5 秒）。

各通道格式：
- wecom：POST {"msgtype":"text","text":{"content":...}}；无加签、无关键词；返回 {"errcode":0} 为成功。
- dingtalk：POST {"msgtype":"text","text":{"content":...}}；配了密钥就按「加签」口径：timestamp = 毫秒时间戳，
  sign = urlencode(base64(HMAC-SHA256(key=密钥, msg="<timestamp>\\n<密钥>")))，二者作为 URL 查询参数追加；
  配了关键词则正文开头带 [关键词]（自定义关键词安全设置）；返回 {"errcode":0} 为成功。
- feishu：POST {"timestamp","sign","msg_type":"text","content":{"text":...}}；配了密钥就签名：timestamp = 秒级时间戳字符串，
  sign = base64(HMAC-SHA256(key="<timestamp>\\n<密钥>", msg=空))；关键词同上；返回 {"code":0} 为成功。
- smtp：UTF-8 纯文本邮件，主题带级别与事故号；可选 STARTTLS / SSL 与登录。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Protocol

from opsagent.config import Settings

log = logging.getLogger("opsagent.notify")

KINDS = ("incident_opened", "handoff", "rolled_back")
_KIND_CN = {"incident_opened": "新事故", "handoff": "转人工", "rolled_back": "已回滚"}
_LEVEL_CN = {"critical": "严重", "warning": "告警"}
_LIMITS = {"summary": 200, "root_cause": 300, "rule": 100}
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class NotifyError(RuntimeError):
    """单次发送失败（由 notify() 吞掉并记录）。"""


def _cut(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class NotifyMessage:
    kind: str  # incident_opened / handoff
    incident_id: str
    node_id: str
    rule: str
    level: str  # critical / warning
    summary: str = ""
    root_cause: str | None = None  # 只有 handoff 带

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"kind 只能是 {'/'.join(KINDS)}，收到 {self.kind!r}")

    @property
    def title(self) -> str:
        return f"[ops-agent {_KIND_CN[self.kind]}] {_LEVEL_CN.get(self.level, self.level)} {self.incident_id} {self.node_id}"

    def body(self) -> str:
        lines = [f"事故号：{self.incident_id}", f"节点：{self.node_id}", f"规则：{_cut(self.rule, _LIMITS['rule'])}",
                 f"级别：{_LEVEL_CN.get(self.level, self.level)}（{self.level}）"]
        if self.kind == "handoff":
            lines.append(f"根因摘要：{_cut(self.root_cause, _LIMITS['root_cause']) or '（诊断未给出）'}")
            lines.append("结论：诊断转人工，请值班人处理（证据包见演示台事故页）")
        elif self.kind == "rolled_back":
            lines.append(f"摘要：{_cut(self.summary, _LIMITS['summary']) or '（无）'}")
            lines.append("结论：自动修复验收未通过或执行异常，已按回滚命令退回执行前快照，转人工复核（证据包见演示台事故页）")
        else:
            lines.append(f"摘要：{_cut(self.summary, _LIMITS['summary']) or '（无）'}")
        return "\n".join(lines)

    def text(self) -> str:
        return f"{self.title}\n{self.body()}"


class Channel(Protocol):
    name: str

    def send(self, msg: NotifyMessage) -> None: ...  # 失败抛 NotifyError


# ---------- 机器人 Webhook ----------


def _hmac_b64(key: bytes, msg: bytes) -> str:
    return base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode("ascii")


@dataclass(frozen=True)
class Request:
    url: str
    body: bytes
    headers: dict[str, str]


class WebhookChannel:
    name = "webhook"

    def __init__(self, url: str, secret: str = "", keyword: str = "", timeout_s: float = 5.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.url, self.secret, self.keyword, self.timeout_s, self.clock = url, secret, keyword, timeout_s, clock

    def content(self, msg: NotifyMessage) -> str:
        text = msg.text()
        return f"[{self.keyword}] {text}" if self.keyword and self.keyword not in text else text

    def build(self, msg: NotifyMessage) -> Request:
        raise NotImplementedError

    def ok(self, reply: Any) -> str | None:
        """机器人返回体判定：成功返回 None，失败返回原因。"""
        raise NotImplementedError

    def send(self, msg: NotifyMessage) -> None:
        req = self.build(msg)
        host = urllib.parse.urlsplit(req.url).hostname or ""
        handlers = [urllib.request.ProxyHandler({})] if host in _LOOPBACK else []  # 回环目标不走环境代理
        opener = urllib.request.build_opener(*handlers)
        request = urllib.request.Request(req.url, data=req.body, headers=req.headers, method="POST")
        try:
            with opener.open(request, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise NotifyError(f"{self.name} 机器人返回 HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            raise NotifyError(f"{self.name} 机器人不可达：{type(reason).__name__}: {reason}") from exc
        try:
            reply = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise NotifyError(f"{self.name} 机器人返回的不是 JSON") from exc
        reason = self.ok(reply)
        if reason:
            raise NotifyError(f"{self.name} 机器人拒收：{reason}")


def _json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


_JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}


class WeComChannel(WebhookChannel):
    name = "wecom"

    def content(self, msg: NotifyMessage) -> str:  # 企业微信群机器人没有关键词/加签机制
        return msg.text()

    def build(self, msg: NotifyMessage) -> Request:
        return Request(self.url, _json({"msgtype": "text", "text": {"content": self.content(msg)}}), dict(_JSON_HEADERS))

    def ok(self, reply: Any) -> str | None:
        code = reply.get("errcode") if isinstance(reply, dict) else None
        return None if code == 0 else f"errcode={code} {reply.get('errmsg', '') if isinstance(reply, dict) else ''}".strip()


class DingTalkChannel(WebhookChannel):
    name = "dingtalk"

    def build(self, msg: NotifyMessage) -> Request:
        url = self.url
        if self.secret:  # 加签：timestamp（毫秒）+ sign 作为查询参数
            ts = str(round(self.clock() * 1000))
            sign = urllib.parse.quote_plus(_hmac_b64(self.secret.encode("utf-8"), f"{ts}\n{self.secret}".encode("utf-8")))
            url += ("&" if "?" in url else "?") + f"timestamp={ts}&sign={sign}"
        return Request(url, _json({"msgtype": "text", "text": {"content": self.content(msg)}}), dict(_JSON_HEADERS))

    def ok(self, reply: Any) -> str | None:
        code = reply.get("errcode") if isinstance(reply, dict) else None
        return None if code == 0 else f"errcode={code} {reply.get('errmsg', '') if isinstance(reply, dict) else ''}".strip()


class FeishuChannel(WebhookChannel):
    name = "feishu"

    def build(self, msg: NotifyMessage) -> Request:
        payload: dict[str, Any] = {}
        if self.secret:  # 签名：key = "<秒级时间戳>\n<密钥>"，消息体为空
            ts = str(int(self.clock()))
            payload.update(timestamp=ts, sign=_hmac_b64(f"{ts}\n{self.secret}".encode("utf-8"), b""))
        payload.update(msg_type="text", content={"text": self.content(msg)})
        return Request(self.url, _json(payload), dict(_JSON_HEADERS))

    def ok(self, reply: Any) -> str | None:
        if not isinstance(reply, dict):
            return "返回体不是对象"
        code = reply.get("code", reply.get("StatusCode"))
        return None if code == 0 else f"code={code} {reply.get('msg', reply.get('StatusMessage', ''))}".strip()


# ---------- SMTP ----------


class SmtpChannel:
    name = "smtp"

    def __init__(self, host: str, port: int, sender: str, to: tuple[str, ...], security: str = "none",
                 user: str = "", password: str = "", timeout_s: float = 5.0) -> None:
        self.host, self.port, self.sender, self.to = host, port, sender, to
        self.security, self.user, self.password, self.timeout_s = security, user, password, timeout_s

    def build(self, msg: NotifyMessage) -> EmailMessage:
        mail = EmailMessage()
        mail["Subject"] = msg.title
        mail["From"] = self.sender
        mail["To"] = ", ".join(self.to)
        mail.set_content(msg.body() + "\n\n—— ops-agent（演示数据均为虚构）\n", charset="utf-8")
        return mail

    def send(self, msg: NotifyMessage) -> None:
        mail = self.build(msg)
        try:
            cls = smtplib.SMTP_SSL if self.security == "ssl" else smtplib.SMTP
            with cls(self.host, self.port, timeout=self.timeout_s) as smtp:
                if self.security == "starttls":
                    smtp.starttls()
                if self.user:
                    smtp.login(self.user, self.password)
                refused = smtp.send_message(mail, from_addr=self.sender, to_addrs=list(self.to))
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            raise NotifyError(f"smtp 发送失败：{type(exc).__name__}: {exc}") from exc
        if refused:
            raise NotifyError(f"smtp 收件人被拒：{', '.join(refused)}")


# ---------- 统一发送接口 ----------


def _db_target(s: Settings) -> Any:
    """审计写到哪：SQLite 时就是库文件路径（与二期一致）；MySQL / PostgreSQL 时是按配置建的 Database。"""
    if s.db_engine == "sqlite":
        return s.db_path
    from opsagent.store.sql import Database  # noqa: PLC0415

    return Database(s)


class Notifier:
    def __init__(self, channel: Channel, db_path: Any = None, secrets: tuple[str, ...] = ()) -> None:
        self.channel = channel
        self.db_path = db_path
        self._secrets = tuple(s for s in secrets if s)

    @classmethod
    def from_settings(cls, s: Settings) -> Notifier | None:
        if s.notify_channel == "none":
            return None
        t = float(s.notify_timeout_s)
        channels = {"wecom": WeComChannel, "dingtalk": DingTalkChannel, "feishu": FeishuChannel}
        if s.notify_channel in channels:
            channel: Channel = channels[s.notify_channel](s.notify_webhook_url, s.notify_secret, s.notify_keyword, t)
        else:
            channel = SmtpChannel(s.smtp_host, s.smtp_port, s.smtp_from, s.smtp_to, s.smtp_security, s.smtp_user,
                                  s.smtp_password, t)
        return cls(channel, _db_target(s), (s.notify_webhook_url, s.notify_secret, s.smtp_password))

    def notify(self, msg: NotifyMessage, actor: str = "system", trace_id: str | None = None) -> bool:
        """发送一条；永不抛异常。成功/失败都写日志与审计。"""
        try:
            self.channel.send(msg)
        except Exception as exc:  # noqa: BLE001  通知失败不许影响巡检与诊断
            err = self._scrub(str(exc) if isinstance(exc, NotifyError) else f"{type(exc).__name__}: {exc}")
            log.warning("通知发送失败 channel=%s incident=%s kind=%s：%s", self.channel.name, msg.incident_id, msg.kind, err)
            self._audit(msg, actor, trace_id, "notify_failed", err)
            return False
        log.info("通知已发送 channel=%s incident=%s kind=%s", self.channel.name, msg.incident_id, msg.kind)
        self._audit(msg, actor, trace_id, "notify_sent", None)
        return True

    def _scrub(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return text

    def _audit(self, msg: NotifyMessage, actor: str, trace_id: str | None, event: str, error: str | None) -> None:
        if self.db_path is None:
            return
        ts = datetime.now(timezone.utc)
        stamp = ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"
        payload = {"event": event, "channel": self.channel.name, "kind": msg.kind, "incident_id": msg.incident_id}
        if error:
            payload["error"] = error
        try:
            from opsagent.store.sql import Database  # noqa: PLC0415  延迟导入，避免与 store 层循环引用

            conn = Database.resolve(self.db_path).connect()
            try:
                conn.execute(
                    "INSERT INTO audit_log (ts, incident_id, trace_id, actor, event_type, reason, payload_json) "
                    "VALUES (?, ?, ?, ?, 'note', ?, ?)",
                    (stamp, msg.incident_id, trace_id, actor,
                     f"通知{'已发送' if event == 'notify_sent' else '发送失败'}（{self.channel.name}，{_KIND_CN[msg.kind]}）",
                     json.dumps(payload, ensure_ascii=False)))
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001  审计写不进去也只记日志
            log.warning("通知审计写入失败：%s: %s", type(exc).__name__, exc)
