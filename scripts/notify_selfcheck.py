"""通知出口自检（二期第 4 单）：全部在临时目录里跑，不碰仓库 var/，可重复执行；只连本机 mock，不碰任何真实机器人或邮箱。

    uv run python scripts/notify_selfcheck.py

本脚本自带本地 mock 接收端：
- MockReceiver：HTTP 服务，路径 /wecom /dingtalk /feishu 按各家机器人规则独立校验（钉钉加签与关键词、飞书签名与关键词，
  签名在 mock 里用独立代码重算），收到的每个 POST 落盘为 JSON（含路径、查询参数、请求头、原始体）。
- MockSmtp：极简 SMTP 接收端（socket 实现，Python 3.12 起标准库已无 smtpd），收到的每封信落盘为 .eml。

检查项：
1. 配置：通道开关与必填校验；默认 none 不通知；Webhook 地址/密钥/SMTP 密码不进 repr。
2. 四通道 payload 构造与 mock 接收：企业微信、钉钉（含加签与关键词）、飞书（含签名与关键词）、SMTP 邮件，
   逐个真发并核对 mock 收到的结构、签名与内容字段（事故号、节点、规则、级别；转人工才有根因）；只含摘要不含证据全文。
3. 签名口径负例：错密钥/缺关键词会被 mock 拒收，notify() 返回 False 而不抛异常。
4. 触发点：巡检新建事故发一条（再巡检合并不再发）；诊断转人工发一条且含根因；通知审计落 audit_log。
5. 失败不影响主流程：目标端口无人监听、HTTP 500、机器人拒收、超时，巡检照常完成并开事故，诊断照常出结论并转人工，
   失败只记审计（notify_failed）；审计与日志里没有 Webhook 地址和密钥。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import hashlib
import hmac
import json
import logging
import socket
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.diagnosis import DiagnosisService  # noqa: E402
from opsagent.agent.patrol import Patrol  # noqa: E402
from opsagent.config import ConfigError, load_settings  # noqa: E402
from opsagent.nodes.injector import Injector  # noqa: E402
from opsagent.notify import (DingTalkChannel, FeishuChannel, Notifier, NotifyMessage, SmtpChannel,  # noqa: E402
                             WeComChannel)
from opsagent.store.incidents import IncidentStore  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------- mock：机器人 Webhook ----------------


def _b64(key: bytes, msg: bytes) -> str:
    return base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()


class MockReceiver:
    def __init__(self, out_dir: Path, ding_secret: str = "", ding_keyword: str = "", feishu_secret: str = "",
                 feishu_keyword: str = "", force: tuple[int, bytes] | None = None) -> None:
        self.out_dir, self.ding_secret, self.ding_keyword = out_dir, ding_secret, ding_keyword
        self.feishu_secret, self.feishu_keyword, self.force = feishu_secret, feishu_keyword, force
        self.received: list[dict] = []
        out_dir.mkdir(parents=True, exist_ok=True)
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                u = urllib.parse.urlsplit(self.path)
                rec = {"path": u.path, "query": {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()},
                       "content_type": self.headers.get("Content-Type"), "raw": raw.decode("utf-8")}
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                rec["body"] = body
                rec["verdict"] = outer.judge(u.path, rec["query"], body)
                outer.received.append(rec)
                (outer.out_dir / f"{len(outer.received):03d}-{u.path.strip('/')}.json").write_text(
                    json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                code, payload = outer.force or (200, json.dumps(rec["verdict"]).encode())
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, path: str, query: str = "") -> str:
        return f"http://127.0.0.1:{self.port}{path}" + (f"?{query}" if query else "")

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def judge(self, path: str, query: dict, body) -> dict:
        """按各家规则独立校验，返回机器人应答体。"""
        if not isinstance(body, dict):
            return {"errcode": 400, "errmsg": "bad json", "code": 400}
        if path == "/wecom":
            ok = body.get("msgtype") == "text" and bool(body.get("text", {}).get("content"))
            return {"errcode": 0, "errmsg": "ok"} if ok else {"errcode": 40008, "errmsg": "invalid message type"}
        if path == "/dingtalk":
            content = body.get("text", {}).get("content", "")
            if body.get("msgtype") != "text":
                return {"errcode": 40035, "errmsg": "msgtype"}
            if self.ding_secret:
                ts, sign = query.get("timestamp", ""), query.get("sign", "")
                good = _b64(self.ding_secret.encode(), f"{ts}\n{self.ding_secret}".encode())
                if not ts.isdigit() or abs(time.time() * 1000 - int(ts)) > 3600 * 1000 or sign != good:
                    return {"errcode": 310000, "errmsg": "sign not match"}
            if self.ding_keyword and self.ding_keyword not in content:
                return {"errcode": 310000, "errmsg": "keywords not in content"}
            return {"errcode": 0, "errmsg": "ok"}
        if path == "/feishu":
            content = body.get("content", {}).get("text", "")
            if body.get("msg_type") != "text":
                return {"code": 9499, "msg": "msg_type"}
            if self.feishu_secret:
                ts, sign = str(body.get("timestamp", "")), body.get("sign", "")
                good = _b64(f"{ts}\n{self.feishu_secret}".encode(), b"")
                if not ts.isdigit() or abs(time.time() - int(ts)) > 3600 or sign != good:
                    return {"code": 19021, "msg": "sign match fail or timestamp is not within one hour from current time"}
            if self.feishu_keyword and self.feishu_keyword not in content:
                return {"code": 19024, "msg": "Key Words Not Found"}
            return {"code": 0, "msg": "success"}
        return {"errcode": 404, "code": 404}


# ---------------- mock：SMTP ----------------


class MockSmtp:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.mails: list[dict] = []
        out_dir.mkdir(parents=True, exist_ok=True)
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                def say(line: str) -> None:
                    self.wfile.write((line + "\r\n").encode())

                say("220 mock-smtp ready")
                sender, rcpts = "", []
                while True:
                    line = self.rfile.readline().decode("utf-8", "replace").strip()
                    if not line:
                        return
                    cmd = line.upper()
                    if cmd.startswith(("EHLO", "HELO")):
                        say("250-mock-smtp")
                        say("250 8BITMIME")
                    elif cmd.startswith("MAIL FROM"):
                        sender = line.split(":", 1)[1].strip().strip("<>").split(">")[0]
                        say("250 ok")
                    elif cmd.startswith("RCPT TO"):
                        rcpts.append(line.split(":", 1)[1].strip().strip("<>").split(">")[0])
                        say("250 ok")
                    elif cmd == "DATA":
                        say("354 end with <CRLF>.<CRLF>")
                        chunks = []
                        while True:
                            ln = self.rfile.readline()
                            if ln in (b".\r\n", b""):
                                break
                            chunks.append(ln[1:] if ln.startswith(b"..") else ln)
                        raw = b"".join(chunks)
                        n = len(outer.mails) + 1
                        (outer.out_dir / f"{n:03d}.eml").write_bytes(raw)
                        outer.mails.append({"from": sender, "to": rcpts, "raw": raw})
                        say("250 queued")
                    elif cmd == "QUIT":
                        say("221 bye")
                        return
                    else:
                        say("250 ok")

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------- 检查 ----------------


def audit_events(db: Path, event: str) -> list[dict]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT payload_json, actor, incident_id FROM audit_log WHERE event_type = 'note' "
                            "AND json_extract(payload_json, '$.event') = ? ORDER BY audit_id", (event,)).fetchall()
    finally:
        conn.close()
    return [{**json.loads(p), "actor": a, "incident_id": i} for p, a, i in rows]


def scalar(db: Path, sql: str, *args):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def dump_audit(db: Path) -> str:
    conn = sqlite3.connect(db)
    try:
        return "\n".join(f"{r[0]}|{r[1]}|{r[2]}" for r in conn.execute("SELECT payload_json, reason, tool_result_json FROM audit_log"))
    finally:
        conn.close()


def make_settings(tmp: Path, **kw):
    return replace(load_settings({}), data_dir=tmp, db_path=tmp / "ops-agent.db", **kw)


OPENED = NotifyMessage("incident_opened", "INC-20261201-0001", "hq-app-01", "disk_high", "critical",
                       "卷 data 使用率 98.4%（阈值 90%）")
HANDOFF = NotifyMessage("handoff", "INC-20261201-0002", "hq-db-01", "disk_smart_failing", "critical",
                        "SMART 告警", "磁盘 SMART 重分配扇区持续增长，判定为硬件故障")


def main() -> int:
    logging.getLogger("opsagent.notify").setLevel(logging.CRITICAL)  # 失败用例会打 warning，自检里不刷屏
    with tempfile.TemporaryDirectory(prefix="opsagent-notifycheck-") as t:
        tmp = Path(t)

        # ---- 1. 配置 ----
        print("\n== 1. 配置开关 ==")
        d = load_settings({})
        check("默认不通知", d.notify_channel == "none" and Notifier.from_settings(d) is None)

        def bad(env: dict[str, str]) -> bool:
            try:
                load_settings(env)
            except ConfigError:
                return True
            return False

        check("非法通道启动即报错", bad({"OPSAGENT_NOTIFY_CHANNEL": "sms"}))
        check("机器人通道缺地址报错", all(bad({"OPSAGENT_NOTIFY_CHANNEL": c}) for c in ("wecom", "dingtalk", "feishu")))
        check("smtp 通道缺主机/发件人/收件人报错", bad({"OPSAGENT_NOTIFY_CHANNEL": "smtp"})
              and bad({"OPSAGENT_NOTIFY_CHANNEL": "smtp", "OPSAGENT_SMTP_HOST": "h", "OPSAGENT_SMTP_FROM": "a@b.c"}))
        full = load_settings({"OPSAGENT_NOTIFY_CHANNEL": "smtp", "OPSAGENT_SMTP_HOST": "h", "OPSAGENT_SMTP_FROM": "a@b.c",
                              "OPSAGENT_SMTP_TO": "x@y.z, u@v.w", "OPSAGENT_SMTP_PASSWORD": "pw-secret-1"})
        check("收件人逗号分隔解析", full.smtp_to == ("x@y.z", "u@v.w"))
        w = load_settings({"OPSAGENT_NOTIFY_CHANNEL": "dingtalk", "OPSAGENT_NOTIFY_WEBHOOK_URL": "https://h.example.invalid/x?access_token=tok-secret-2",
                           "OPSAGENT_NOTIFY_SECRET": "SEC-secret-3"})
        check("Webhook 地址/密钥/SMTP 密码不进 repr",
              not any(s in repr(w) + repr(full) for s in ("tok-secret-2", "SEC-secret-3", "pw-secret-1")))

        # ---- 2. 四通道 mock 接收 ----
        print("\n== 2. 四通道 payload 与 mock 接收 ==")
        recv = MockReceiver(tmp / "mock", ding_secret="SECdingexample", ding_keyword="运维告警",
                            feishu_secret="feishuexample", feishu_keyword="运维告警")
        wecom = WeComChannel(recv.url("/wecom", "key=example"), timeout_s=3)
        ding = DingTalkChannel(recv.url("/dingtalk", "access_token=example"), "SECdingexample", "运维告警", 3)
        feishu = FeishuChannel(recv.url("/feishu"), "feishuexample", "运维告警", 3)
        nb = Notifier(wecom), Notifier(ding), Notifier(feishu)
        check("三种机器人各发新事故一条，全部被 mock 接受", all(n.notify(OPENED) for n in nb))
        wr, dr, fr = recv.received[-3:]
        check("企业微信：msgtype=text，正文含事故号/节点/规则/级别，不含根因行",
              wr["body"]["msgtype"] == "text" and all(s in wr["body"]["text"]["content"] for s in
                                                       ("INC-20261201-0001", "hq-app-01", "disk_high", "critical", "摘要："))
              and "根因" not in wr["body"]["text"]["content"] and wr["verdict"]["errcode"] == 0)
        check("钉钉：加签参数 timestamp（毫秒）与 sign 由 mock 独立重算通过；关键词在正文",
              dr["verdict"]["errcode"] == 0 and dr["query"]["access_token"] == "example" and dr["query"]["timestamp"].isdigit()
              and len(dr["query"]["timestamp"]) == 13 and dr["query"]["sign"] and "运维告警" in dr["body"]["text"]["content"])
        check("飞书：msg_type=text、timestamp（秒）+ sign 由 mock 独立重算通过；关键词在正文",
              fr["verdict"]["code"] == 0 and fr["body"]["msg_type"] == "text" and len(fr["body"]["timestamp"]) == 10
              and fr["body"]["sign"] and "运维告警" in fr["body"]["content"]["text"])
        check("请求体 JSON 且 UTF-8（中文不转义乱码）", all(r["content_type"].startswith("application/json") and "事故号" in r["raw"] for r in (wr, dr, fr)))
        nb[0].notify(HANDOFF)
        nb[1].notify(HANDOFF)
        nb[2].notify(HANDOFF)
        hw, hd, hf = recv.received[-3:]
        texts = [hw["body"]["text"]["content"], hd["body"]["text"]["content"], hf["body"]["content"]["text"]]
        check("转人工条：含根因摘要与事故号、节点、规则、级别", all(
            s in tx for tx in texts for s in ("INC-20261201-0002", "hq-db-01", "disk_smart_failing", "critical", "根因摘要：磁盘 SMART")))
        long_msg = NotifyMessage("incident_opened", "INC-20261201-0003", "ci-01", "x", "warning", "证据" * 400)
        Notifier(wecom).notify(long_msg)
        check("摘要被截断（只发摘要不发证据全文）", len(recv.received[-1]["body"]["text"]["content"]) < 600)

        mails = MockSmtp(tmp / "mock-smtp")
        smtp = SmtpChannel("127.0.0.1", mails.port, "ops-agent@example.invalid", ("oncall@example.invalid", "lead@example.invalid"), timeout_s=3)
        ok1, ok2 = Notifier(smtp).notify(OPENED), Notifier(smtp).notify(HANDOFF)
        deadline = time.time() + 3
        while len(mails.mails) < 2 and time.time() < deadline:
            time.sleep(0.05)
        check("SMTP 两封都被本地 SMTP mock 收到", ok1 and ok2 and len(mails.mails) == 2)
        m = email.message_from_bytes(mails.mails[0]["raw"], policy=email.policy.default)
        body = m.get_body(("plain",)).get_content()
        check("邮件：发件人、两个收件人、主题带级别与事故号、正文含五要素",
              mails.mails[0]["from"] == "ops-agent@example.invalid" and mails.mails[0]["to"] == ["oncall@example.invalid", "lead@example.invalid"]
              and "INC-20261201-0001" in m["Subject"] and "严重" in m["Subject"]
              and all(s in body for s in ("INC-20261201-0001", "hq-app-01", "disk_high", "critical")), m["Subject"])
        m2 = email.message_from_bytes(mails.mails[1]["raw"], policy=email.policy.default)
        check("转人工邮件含根因", "磁盘 SMART" in m2.get_body(("plain",)).get_content())
        check("邮件 UTF-8 编码", "utf-8" in (m.get_content_charset() or "").lower())
        mails.close()

        # ---- 3. 负例 ----
        print("\n== 3. 签名与关键词负例 ==")
        n0 = len(recv.received)
        bad_sig = Notifier(DingTalkChannel(recv.url("/dingtalk"), "WRONGSECRET", "运维告警", 3))
        check("钉钉密钥不对 → 被拒，notify 返回 False 不抛", bad_sig.notify(OPENED) is False and recv.received[-1]["verdict"]["errcode"] == 310000)
        no_kw = Notifier(DingTalkChannel(recv.url("/dingtalk"), "SECdingexample", "", 3))
        check("钉钉没带关键词 → 被拒", no_kw.notify(OPENED) is False and "keywords" in recv.received[-1]["verdict"]["errmsg"])
        bad_f = Notifier(FeishuChannel(recv.url("/feishu"), "", "运维告警", 3))
        check("飞书缺签名 → 被拒", bad_f.notify(OPENED) is False and recv.received[-1]["verdict"]["code"] == 19021)
        check("固定时钟下签名可复算（钉钉 timestamp 毫秒 / 飞书 秒）",
              DingTalkChannel("http://x/s?access_token=a", "S", "", clock=lambda: 1700000000.123).build(OPENED).url
              == "http://x/s?access_token=a&timestamp=1700000000123&sign=" + urllib.parse.quote_plus(_b64(b"S", b"1700000000123\nS"))
              and json.loads(FeishuChannel("http://x", "S", "", clock=lambda: 1700000000.9).build(OPENED).body)["sign"]
              == _b64(b"1700000000\nS", b""))
        check("钉钉关键词正文开头带 [运维告警]，且只在缺关键词时才补",
              recv.received[0]["body"]["text"]["content"].startswith("运维告警") is False
              and dr["body"]["text"]["content"].startswith("[运维告警] ")
              and DingTalkChannel("http://x", "", "ops-agent").content(OPENED) == OPENED.text())
        check("本段只多了 3 条被拒请求", len(recv.received) == n0 + 3)
        recv.close()

        # ---- 4. 触发点 ----
        print("\n== 4. 触发点 ==")
        rec2 = MockReceiver(tmp / "mock2", ding_secret="SECdingexample", ding_keyword="运维告警")
        s = make_settings(tmp / "trig", notify_channel="dingtalk", notify_webhook_url=rec2.url("/dingtalk", "access_token=example"),
                          notify_secret="SECdingexample", notify_keyword="运维告警", notify_timeout_s=3)
        inj = Injector.from_settings(s)
        inj.reset()
        inj.inject("S09")  # 磁盘硬件故障：诊断出转人工
        patrol = Patrol.from_settings(s)
        run = patrol.run_once()
        created = run.created
        check("巡检新建事故，每条新事故发一条通知", len(created) >= 1 and len(rec2.received) == len(created),
              f"事故 {len(created)} 条，收到 {len(rec2.received)} 条")
        rule_ids = {(n, a.result.incident_id) for n, a in created}
        check("通知内容含事故号与节点", all(any(i in r["body"]["text"]["content"] and n in r["body"]["text"]["content"] for n, i in rule_ids)
                                   for r in rec2.received))
        check("全部被机器人接受", all(r["verdict"]["errcode"] == 0 for r in rec2.received))
        before = len(rec2.received)
        run2 = patrol.run_once()
        check("再巡检并入已有事故，不再发通知", not run2.created and len(rec2.received) == before)
        sent = audit_events(s.db_path, "notify_sent")
        check("发送成功写审计 notify_sent（actor=patrol，带通道与事故号）", len(sent) == before and all(
            e["actor"] == "patrol" and e["channel"] == "dingtalk" and e["kind"] == "incident_opened" and e["incident_id"] for e in sent))

        inc_id = created[0][1].result.incident_id
        diag = asyncio.run(DiagnosisService(s).diagnose_incident(inc_id))
        print(f"      诊断 {inc_id}：{diag['verdict_cn']} / {diag['disposition']['direction_cn']}")
        if diag["disposition"]["direction"] != "handoff":  # 第一条事故不一定是转人工那条，逐条找
            for _, a in created:
                if a.result.incident_id == inc_id:
                    continue
                diag = asyncio.run(DiagnosisService(s).diagnose_incident(a.result.incident_id))
                inc_id = a.result.incident_id
                if diag["disposition"]["direction"] == "handoff":
                    break
        check("诊断出转人工结论", diag["disposition"]["direction"] == "handoff", diag["disposition"]["direction"])
        hand = [r for r in rec2.received[before:] if "根因摘要" in r["body"]["text"]["content"]]
        check("转人工发一条通知，含事故号、节点、规则、级别、根因摘要", len(hand) == 1 and all(
            s_ in hand[0]["body"]["text"]["content"] for s_ in (inc_id, diag["node_id"], diag["rule"], "根因摘要：")), str(len(hand)))
        text = hand[0]["body"]["text"]["content"] if hand else ""
        check("只发摘要：不含证据链全文与工具调用",
              all(e["excerpt"] not in text for e in diag["evidence"] if len(e["excerpt"]) > 60) and "tool_calls" not in hand[0]["raw"]
              and len(text) < 800)
        hs = [e for e in audit_events(s.db_path, "notify_sent") if e["kind"] == "handoff"]
        check("转人工通知审计 actor=diagnosis_agent", len(hs) == 1 and hs[0]["incident_id"] == inc_id and
              audit_events(s.db_path, "notify_sent")[-1]["actor"] == "diagnosis_agent")
        nodiag = asyncio.run(DiagnosisService(s).diagnose_node("hq-app-01", "disk_high"))
        check("不建事故的诊断（节点 + 规则）不发通知", len([r for r in rec2.received if "hq-app-01" in r["raw"] and "根因摘要" in r["raw"]]) == 0
              and nodiag["incident_id"] is None)
        rec2.close()

        # ---- 5. 失败不影响主流程 ----
        print("\n== 5. 通知失败不拖垮主流程 ==")

        class Hang(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                time.sleep(4)

            def log_message(self, *a: object) -> None:
                pass

        hang = ThreadingHTTPServer(("127.0.0.1", 0), Hang)
        hang.daemon_threads = True
        threading.Thread(target=hang.serve_forever, daemon=True).start()
        fail_recv = MockReceiver(tmp / "mock3", force=(500, b"{}"))
        reject_recv = MockReceiver(tmp / "mock4", ding_secret="otherSecret")
        cases = {
            "端口无人监听": f"http://127.0.0.1:{free_port()}/dingtalk?access_token=tok-LEAKME",
            "HTTP 500": fail_recv.url("/dingtalk", "access_token=tok-LEAKME"),
            "机器人拒收（签名不对）": reject_recv.url("/dingtalk", "access_token=tok-LEAKME"),
            "超时": f"http://127.0.0.1:{hang.server_address[1]}/dingtalk?access_token=tok-LEAKME",
        }
        for label, url in cases.items():
            d_ = tmp / f"fail-{abs(hash(label))}"
            fs = make_settings(d_, notify_channel="dingtalk", notify_webhook_url=url, notify_secret="SECLEAKME", notify_timeout_s=1)
            inj = Injector.from_settings(fs)
            inj.reset()
            inj.inject("S09")
            t0 = time.time()
            run = Patrol.from_settings(fs).run_once()
            took = time.time() - t0
            fails = audit_events(fs.db_path, "notify_failed")
            check(f"{label}：巡检照常完成并开事故（{took:.1f}s），失败写审计",
                  len(run.created) >= 1 and not run.errors and len(fails) == len(run.created) and took < 4 * len(run.created) + 3,
                  f"事故 {len(run.created)}，失败审计 {len(fails)}")
            check(f"{label}：事故库里事故与开单审计完整",
                  scalar(fs.db_path, "SELECT COUNT(*) FROM incidents") == len(run.created))
            dump = dump_audit(fs.db_path)
            check(f"{label}：审计里没有 Webhook 地址与密钥", "tok-LEAKME" not in dump and "SECLEAKME" not in dump)
            if label == "HTTP 500":
                inc = run.created[0][1].result.incident_id
                diag = asyncio.run(DiagnosisService(fs).diagnose_incident(inc))
                node_inc = [a.result.incident_id for _, a in run.created]
                got_handoff = diag["disposition"]["direction"] == "handoff"
                for other in node_inc:
                    if got_handoff or other == inc:
                        continue
                    diag = asyncio.run(DiagnosisService(fs).diagnose_incident(other))
                    inc, got_handoff = other, diag["disposition"]["direction"] == "handoff"
                st = scalar(fs.db_path, "SELECT status FROM incidents WHERE incident_id = ?", inc)
                hf = [e for e in audit_events(fs.db_path, "notify_failed") if e["kind"] == "handoff"]
                check("诊断转人工：通知失败，事故仍落 handoff，结论与证据包完整",
                      got_handoff and st == "handoff" and diag["handoff"]["root_cause"] and len(hf) == 1, f"{st} {len(hf)}")
        hang.shutdown()
        hang.server_close()
        fail_recv.close()
        reject_recv.close()

        class Boom:
            name = "boom"

            def send(self, msg) -> None:
                raise RuntimeError("意外异常 tok-LEAKME")

        check("通道抛任意异常，notify 也只返回 False", Notifier(Boom(), secrets=("tok-LEAKME",)).notify(OPENED) is False)
        ib = IncidentStore(tmp / "boom.db", 1800, settings=make_settings(tmp / "boom"), notifier=Notifier(Boom()))
        from opsagent.store.incidents import AlertInput
        r = ib.raise_alert(AlertInput("hq-app-01", "disk_high", "critical", "x", summary="s"))
        check("通道抛异常：raise_alert 照常返回新建事故", r.created and r.incident_id.startswith("INC-"))

    print()
    if _failures:
        print(f"失败 {len(_failures)} 项：" + "；".join(_failures))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
