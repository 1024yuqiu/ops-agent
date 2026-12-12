"""巡检 / 告警去重 / Webhook 入口自检：全部在临时目录里跑，不碰仓库 var/，可重复执行。

    uv run python scripts/patrol_selfcheck.py

检查项：
1. 全绿基线：巡检无告警；巡检前后节点状态文件逐字节相同（巡检只读）。
2. 主链路：注入 S01 → 巡检 → hq-app-01 的 disk_high 等规则各一条告警，落库可查（节点、规则、级别、首次/最近时间、证据、审计）；
   再巡检一遍 → 去重（计数 +1，事故条数与审计开单数不变，最近时间刷新）；其余 3 台不出告警。
3. 不误合并：同规则不同节点、同节点不同规则各自成条；多场景（S01+S09+S11）下事故数 = 不同（节点, 规则）数。
4. 时间窗：窗内（含边界）合并；超窗另开新事故、旧事故退出去重但保持未闭环；级别只升不降。
5. 并发：多线程同时报同一告警只有一条、计数准确；多进程同时跑巡检，计数 +N、条数不变。
6. 复位 → 巡检全绿、无新告警；生命周期：新建 → 已确认 → 已关闭；已关闭再触发是新事故；非法流转报错。
7. Webhook：真 HTTP POST 正常/缺字段/级别非法/非 JSON/类型不对/未知节点/令牌；同节点同规则去重；演示台 /api/incidents 能看到。
8. 命令行：单次、--json、--loop --max-runs、未初始化目录的退出码、incident_cli。

全部通过退出码 0，任一失败退出码 1。
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.patrol import Patrol  # noqa: E402
from opsagent.config import load_settings  # noqa: E402
from opsagent.console.app import DemoData, build_server  # noqa: E402
from opsagent.nodes.injector import EXPECTED, Injector  # noqa: E402
from opsagent.store.incidents import AlertInput, IncidentError, IncidentStore, list_incidents  # noqa: E402

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def make_settings(tmp: Path, window: int = 1800, **kw):
    return replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db", alert_dedup_window_s=window, **kw)


def rows(db: Path, sql: str, *args) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def state_bytes(inj: Injector) -> dict[str, bytes]:
    return {n: inj.store.path(n).read_bytes() for n in inj.store.node_ids}


def incidents_of(db: Path, node: str | None = None) -> list[sqlite3.Row]:
    if node:
        return rows(db, "SELECT * FROM incidents WHERE node_id = ? ORDER BY incident_id", node)
    return rows(db, "SELECT * FROM incidents ORDER BY incident_id")


def audit_count(db: Path, event: str) -> int:
    return rows(db, "SELECT COUNT(*) c FROM audit_log WHERE event_type = ?", event)[0]["c"]


def post(url: str, body: bytes | str | None, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def get(url: str) -> tuple[int, dict]:
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read())


JSON = {"Content-Type": "application/json"}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="opsagent-patrolcheck-") as t:
        tmp = Path(t)
        settings = make_settings(tmp)
        db = settings.db_path
        inj = Injector.from_settings(settings)
        inj.reset()
        clk = Clock(datetime.now(timezone.utc))
        inc_store = IncidentStore.from_settings(settings, clk)
        patrol = Patrol(inj.store, inc_store, clk)

        # ---- 1. 全绿基线 ----
        before = state_bytes(inj)
        run = patrol.run_once()
        check("全绿基线：4 台 healthy、无告警", run.all_green and not run.created and not run.merged and len(run.nodes) == 4,
              ",".join(f"{n.node_id}:{n.status}" for n in run.nodes))
        check("全绿基线：事故库没有事故", len(list_incidents(db)) == 0 or not db.exists())

        # ---- 2. 主链路 S01 ----
        inj.inject("S01")
        before = state_bytes(inj)
        t0 = clk.t
        run1 = patrol.run_once()
        check("巡检只读：巡检前后 4 台节点状态文件逐字节相同", state_bytes(inj) == before)
        app = next(n for n in run1.nodes if n.node_id == "hq-app-01")
        rules = {a.rule for a in app.alerts}
        want = set(EXPECTED["S01"].rules)
        check("S01：hq-app-01 点亮规则各出一条告警（含 disk_high）", rules == want and "disk_high" in rules, str(sorted(rules)))
        check("S01：其余 3 台健康且无告警", all(n.status == "healthy" and not n.alerts for n in run1.nodes if n.node_id != "hq-app-01"))
        check("S01：首次巡检全部新建（不合并）", all(a.result.created and a.result.alert_count == 1 for a in app.alerts))
        recs = incidents_of(db, "hq-app-01")
        check("S01：落库条数 = 规则数，节点/来源正确", len(recs) == len(want) and all(r["source"] == "patrol" and r["status"] == "open" for r in recs))
        disk = next(r for r in recs if r["dedup_key"] == "hq-app-01:disk_high")
        ev = json.loads(disk["evidence_json"])
        check("disk_high 告警：级别 critical（库内 critical）、规则名、首次=最近=本次时间",
              disk["severity"] == "critical" and ev["rule"] == "disk_high" and ev["level"] == "critical"
              and ev["first_seen"] == ev["last_seen"] == disk["detected_at"], f"{disk['severity']} {ev['first_seen']}")
        check("disk_high 告警：证据摘要含命中的指标值", ev["items"] and "使用率" in ev["items"][0]["summary"] and "%" in ev["items"][0]["summary"],
              ev["items"][0]["summary"] if ev["items"] else "")
        check("审计：每条新告警有 alert_received + incident_opened", audit_count(db, "alert_received") == len(want) and audit_count(db, "incident_opened") == len(want))
        shown = {i["incident_id"]: i for i in list_incidents(db)}
        check("事故页数据：级别/生命周期/计数/规则可读",
              shown[disk["incident_id"]]["lifecycle"] == "new" and shown[disk["incident_id"]]["alert_count"] == 1
              and shown[disk["incident_id"]]["rule"] == "disk_high" and shown[disk["incident_id"]]["level"] == "critical")

        clk.advance(60)
        run2 = patrol.run_once()
        recs2 = incidents_of(db, "hq-app-01")
        check("再巡检一遍：事故条数不翻倍", len(recs2) == len(recs) and len(incidents_of(db)) == len(want), f"{len(recs2)} 条")
        check("再巡检一遍：每条计数 +1（=2），均为合并", all(r["alert_count"] == 2 for r in recs2) and not run2.created and len(run2.merged) == len(want))
        disk2 = next(r for r in recs2 if r["dedup_key"] == "hq-app-01:disk_high")
        ev2 = json.loads(disk2["evidence_json"])
        check("再巡检一遍：最近发现时间刷新、首次发现不变、事故号不变",
              ev2["last_seen"] > ev2["first_seen"] and ev2["first_seen"] == ev["first_seen"] and disk2["incident_id"] == disk["incident_id"]
              and disk2["detected_at"] == disk["detected_at"])
        check("审计：去重记 alert_deduped，开单数不变", audit_count(db, "alert_deduped") == len(want) and audit_count(db, "incident_opened") == len(want))

        # ---- 3. 不误合并 ----
        a = AlertInput("hq-db-01", "disk_high", "critical", "x", seen_at=clk.t)
        r_a = inc_store.raise_alert(a)
        check("同规则（disk_high）不同节点不合并", r_a.created and r_a.incident_id != disk["incident_id"])
        r_b = inc_store.raise_alert(AlertInput("hq-app-01", "cpu_pct_high", "warning", "y", seen_at=clk.t))
        check("同节点不同规则不合并", r_b.created)
        r_c = inc_store.raise_alert(AlertInput("hq-app-01", "disk_high", "critical", "z", source="alert", seen_at=clk.t))
        check("同节点同规则（Webhook 来源）并入巡检事故", not r_c.created and r_c.incident_id == disk["incident_id"] and r_c.alert_count == 3)

        # 用全新库做「多场景」断言，避免上面手工告警干扰
        t2 = tmp / "multi"
        s2 = make_settings(t2)
        inj2 = Injector.from_settings(s2)
        inj2.reset()
        for sid in ("S01", "S09", "S11"):
            inj2.inject(sid)
        p2 = Patrol(inj2.store, IncidentStore.from_settings(s2, clk), clk)
        r1 = p2.run_once()
        r2 = p2.run_once()
        pairs = {(n.node_id, a.rule) for n in r1.nodes for a in n.alerts}
        keys = [r["dedup_key"] for r in incidents_of(s2.db_path)]
        check("多场景：事故数 = 不同（节点, 规则）数，去重键无重复", len(keys) == len(set(keys)) == len(pairs) and len(pairs) >= 4, f"{len(keys)} 条 / {len(pairs)} 对")
        check("多场景：再巡检一遍条数不变、全部计数 2", len(incidents_of(s2.db_path)) == len(keys) and all(r["alert_count"] == 2 for r in incidents_of(s2.db_path))
              and len(r2.merged) == len(pairs))
        inj.reset()

        # ---- 4. 时间窗 / 级别 ----
        t4 = tmp / "window"
        s4 = make_settings(t4, window=600)
        w_clk = Clock(datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc))
        w = IncidentStore.from_settings(s4, w_clk)
        k = lambda lvl="warning": AlertInput("ci-01", "disk_high", lvl, "w", seen_at=w_clk.t)  # noqa: E731
        first = w.raise_alert(k())
        w_clk.advance(600)
        edge = w.raise_alert(k())
        check("时间窗：间隔恰好等于窗口（600 秒）仍合并", not edge.created and edge.alert_count == 2 and edge.incident_id == first.incident_id)
        w_clk.advance(600)
        slide = w.raise_alert(k())
        check("时间窗：窗口按「最近发现」滑动，持续触发一直合并", not slide.created and slide.alert_count == 3)
        up = w.raise_alert(k("critical"))
        down = w.raise_alert(k("warning"))
        sev = rows(s4.db_path, "SELECT severity FROM incidents")[0]["severity"]
        check("级别只升不降（warning → critical 后再来 warning 仍 critical）", sev == "critical" and up.level == "critical" and down.level == "critical")
        w_clk.advance(601)
        late = w.raise_alert(k())
        old = rows(s4.db_path, "SELECT * FROM incidents WHERE incident_id = ?", first.incident_id)[0]
        check("时间窗：超窗（601 秒）另开新事故", late.created and late.incident_id != first.incident_id and late.retired == first.incident_id, late.incident_id)
        check("时间窗：旧事故保持未闭环、退出去重（键带 #retired），新事故用原键",
              old["status"] == "open" and "#retired:" in old["dedup_key"] and
              rows(s4.db_path, "SELECT dedup_key FROM incidents WHERE incident_id = ?", late.incident_id)[0]["dedup_key"] == "ci-01:disk_high")
        late2 = w.raise_alert(k())
        check("时间窗：新事故继续合并", not late2.created and late2.alert_count == 2 and late2.incident_id == late.incident_id)

        # ---- 5. 并发 ----
        t5 = tmp / "conc"
        s5 = make_settings(t5)
        c_store = IncidentStore.from_settings(s5, clk)
        c_store.raise_alert(AlertInput("hq-db-01", "warmup", "warning", "init"))  # 先建库，避免并发建表
        results: list = []
        errs: list = []
        barrier = threading.Barrier(8)

        def worker() -> None:
            try:
                barrier.wait()
                results.append(IncidentStore.from_settings(s5, clk).raise_alert(AlertInput("hq-db-01", "conn_high", "warning", "c", seen_at=clk.t)))
            except Exception as exc:  # noqa: BLE001
                errs.append(exc)

        ths = [threading.Thread(target=worker) for _ in range(8)]
        [x.start() for x in ths]
        [x.join() for x in ths]
        conc = rows(s5.db_path, "SELECT * FROM incidents WHERE dedup_key = 'hq-db-01:conn_high'")
        check("并发：8 线程同时报同一告警 → 1 条事故、计数 8、无报错",
              not errs and len(conc) == 1 and conc[0]["alert_count"] == 8 and sum(r.created for r in results) == 1, f"{errs[:1]}")

        t6 = tmp / "procs"
        s6 = make_settings(t6)
        inj6 = Injector.from_settings(s6)
        inj6.reset()
        inj6.inject("S01")
        base = subprocess.run([sys.executable, "-m", "opsagent.agent.patrol", "--data-dir", str(t6), "--json"], capture_output=True, text=True,
                              encoding="utf-8", cwd=ROOT)
        n0 = len(incidents_of(s6.db_path))
        procs = [subprocess.Popen([sys.executable, "-m", "opsagent.agent.patrol", "--data-dir", str(t6), "--json"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8", cwd=ROOT) for _ in range(4)]
        outs = [p.communicate() for p in procs]
        recs6 = incidents_of(s6.db_path)
        check("并发：4 个巡检进程同时跑 → 事故条数不变、每条计数 +4、全部退出码 0",
              base.returncode == 0 and all(p.returncode == 0 for p in procs) and len(recs6) == n0 > 0 and all(r["alert_count"] == 5 for r in recs6),
              f"{len(recs6)} 条，计数 {sorted({r['alert_count'] for r in recs6})} {outs[0][1][-200:]}")

        # ---- 6. 复位 / 生命周期 ----
        before_n = len(incidents_of(s6.db_path))
        counts_before = {r["incident_id"]: r["alert_count"] for r in recs6}
        inj6.reset()
        run_g = Patrol.from_settings(s6).run_once()
        after = incidents_of(s6.db_path)
        check("复位后巡检：全绿、无新告警、既有事故计数不动", run_g.all_green and not run_g.created and not run_g.merged and len(after) == before_n
              and {r["incident_id"]: r["alert_count"] for r in after} == counts_before)
        st6 = IncidentStore.from_settings(s6)
        iid = recs6[0]["incident_id"]
        check("生命周期：新建（open）", all(i["lifecycle"] == "new" for i in list_incidents(s6.db_path)))
        st = st6.acknowledge(iid)
        check("生命周期：确认 → 已确认（diagnosing）", st == "diagnosing" and next(i for i in list_incidents(s6.db_path) if i["incident_id"] == iid)["lifecycle_cn"] == "已确认")
        check("生命周期：重复确认幂等", st6.acknowledge(iid) == "diagnosing")
        try:
            st6.close(iid, "  ")
            check("生命周期：关闭不写理由被拒", False)
        except IncidentError:
            check("生命周期：关闭不写理由被拒", True)
        st = st6.close(iid, "自检：人工关闭")
        row = rows(s6.db_path, "SELECT * FROM incidents WHERE incident_id = ?", iid)[0]
        check("生命周期：关闭 → 已关闭（dismissed，写 closed_at）", st == "dismissed" and row["closed_at"] and
              next(i for i in list_incidents(s6.db_path) if i["incident_id"] == iid)["lifecycle_cn"] == "已关闭")
        for what, fn in (("再关闭", lambda: st6.close(iid, "x")), ("关闭后确认", lambda: st6.acknowledge(iid)), ("未知事故号", lambda: st6.acknowledge("INC-20000101-9999"))):
            try:
                fn()
                check(f"生命周期：{what}被拒", False)
            except IncidentError:
                check(f"生命周期：{what}被拒", True)
        inj6.inject("S01")
        Patrol.from_settings(s6).run_once()
        reopened = [r for r in incidents_of(s6.db_path) if r["dedup_key"] == row["dedup_key"]]
        check("已关闭的事故不参与合并：再触发开新事故", len(reopened) == 2 and sorted(r["status"] for r in reopened) == ["dismissed", "open"]
              and next(r for r in reopened if r["status"] == "open")["alert_count"] == 1)
        check("审计：确认/关闭有记录", audit_count(s6.db_path, "incident_closed") == 1 and audit_count(s6.db_path, "note") >= 1)

        # ---- 7. Webhook（真 HTTP） ----
        t7 = tmp / "web"
        s7 = make_settings(t7)
        Injector.from_settings(s7).reset()
        srv = build_server(replace(s7, web_port=0))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        hook = base_url + "/api/webhook/alert"
        good = {"node": "hq-app-01", "title": "Disk usage high", "rule": "disk_high", "level": "critical", "description": "/data 使用率 96%",
                "evidence": ["df -h: /data 96%"]}
        code, body = post(hook, json.dumps(good), JSON)
        check("Webhook 正常：201 + 事故号 + 新建", code == 201 and body.get("incident_id", "").startswith("INC-") and body["created"] and body["alert_count"] == 1, str(body))
        row7 = rows(s7.db_path, "SELECT * FROM incidents WHERE incident_id = ?", body["incident_id"])[0]
        ev7 = json.loads(row7["evidence_json"])
        check("Webhook 正常：落库（来源 alert、级别、证据、去重键）", row7["source"] == "alert" and row7["severity"] == "critical" and row7["dedup_key"] == "hq-app-01:disk_high"
              and [i["summary"] for i in ev7["items"]] == ["/data 使用率 96%", "df -h: /data 96%"])
        code, body2 = post(hook, json.dumps({**good, "level": "WARNING"}), JSON)
        check("Webhook 重复：200 + 同一事故号 + 计数 2 + deduped", code == 200 and body2["incident_id"] == body["incident_id"] and body2["alert_count"] == 2 and body2["deduped"], str(body2))
        code, body3 = post(hook, json.dumps({"node": "hq-app-01", "title": " DISK_high ", "level": "warning", "description": "再来一次"}), JSON)
        check("Webhook 规则名归一（无 rule 取 title，去空白转小写）后并入", code == 200 and body3["incident_id"] == body["incident_id"] and body3["alert_count"] == 3, str(body3))
        code, bad1 = post(hook, json.dumps({"node": "hq-app-01", "level": "critical", "description": "缺规则/标题"}), JSON)
        check("Webhook 缺字段：422 + 明确错误", code == 422 and "rule 与 title" in bad1["error"], str(bad1))
        code, bad2 = post(hook, json.dumps({**good, "level": "fatal"}), JSON)
        check("Webhook 级别非法：422 + 明确错误", code == 422 and "level 非法" in bad2["error"] and "critical" in bad2["error"], str(bad2))
        code, bad3 = post(hook, json.dumps({"title": "t"}), JSON)
        check("Webhook 多处缺失：一次报全（node/level/description）", code == 422 and len(bad3["errors"]) >= 3, str(bad3["errors"]))
        code, bad4 = post(hook, json.dumps({**good, "node": "nope-01"}), JSON)
        check("Webhook 未知节点：422", code == 422 and "未知节点" in bad4["error"], str(bad4))
        code, bad5 = post(hook, "{not json", JSON)
        check("Webhook 非 JSON：400", code == 400, str(bad5))
        code, bad6 = post(hook, json.dumps([1, 2]), JSON)
        check("Webhook 载荷不是对象：422", code == 422, str(bad6))
        code, bad7 = post(hook, json.dumps(good), {"Content-Type": "text/plain"})
        check("Webhook Content-Type 不对：415", code == 415, str(bad7))
        code, bad8 = post(hook, b"", JSON)
        check("Webhook 空请求体：400", code == 400, str(bad8))
        code, bad9 = post(hook, json.dumps({**good, "description": "x" * 5000}), JSON)
        check("Webhook 字段过长：422", code == 422 and "过长" in bad9["error"], str(bad9))
        check("非法请求不落库：库内仍只有 1 条事故", len(incidents_of(s7.db_path)) == 1)
        code, lst = get(base_url + "/api/incidents")
        shown7 = lst["incidents"][0]
        check("演示台 /api/incidents 能看到 Webhook 事故与告警计数", code == 200 and len(lst["incidents"]) == 1 and shown7["alert_count"] == 3 and shown7["source"] == "alert"
              and shown7["lifecycle_cn"] == "新建" and shown7["level"] == "critical" and shown7["evidence_summary"], str(shown7)[:200])
        code, _ = post(base_url + "/api/incidents", "{}", JSON)
        check("事故页接口只读：POST /api/incidents → 404", code == 404)
        srv.shutdown()
        srv.server_close()

        # 令牌
        s8 = make_settings(tmp / "tok", webhook_token="tok-example")
        Injector.from_settings(s8).reset()
        srv = build_server(replace(s8, web_port=0))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        hook8 = f"http://127.0.0.1:{srv.server_address[1]}/api/webhook/alert"
        c1, _ = post(hook8, json.dumps(good), JSON)
        c2, _ = post(hook8, json.dumps(good), {**JSON, "Authorization": "Bearer wrong"})
        c3, _ = post(hook8, json.dumps(good), {**JSON, "Authorization": "Bearer tok-example"})
        check("Webhook 令牌：不带 401、错的 401、对的 201", (c1, c2, c3) == (401, 401, 201), str((c1, c2, c3)))
        srv.shutdown()
        srv.server_close()
        s9 = make_settings(tmp / "open")  # 非回环绑定不在自检里真开端口，直接验开关逻辑
        check("非回环绑定且无令牌：入口关闭（writable=False）", not DemoData(replace(s9, web_host="10.0.0.5")).writable)

        # ---- 8. 命令行 ----
        t8 = tmp / "cli"
        s10 = make_settings(t8)

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=ROOT)

        r = run("-m", "opsagent.agent.patrol", "--data-dir", str(t8))
        check("CLI 未初始化目录：退出码 2", r.returncode == 2 and "尚未初始化" in r.stderr, r.stderr[-120:])
        check("CLI 未初始化时没有建库（巡检不替节点建状态）", not (t8 / "nodes").exists())
        Injector.from_settings(s10).reset()
        Injector.from_settings(s10).inject("S01")
        r = run("-m", "opsagent.agent.patrol", "--data-dir", str(t8))
        check("CLI 单次：退出码 0、打印告警与事故号", r.returncode == 0 and "disk_high" in r.stdout and "INC-" in r.stdout, r.stdout[-200:])
        r = run("-m", "opsagent.agent.patrol", "--data-dir", str(t8), "--json")
        j = json.loads(r.stdout)
        check("CLI --json：可解析，第二遍全部为合并", r.returncode == 0 and j["new_incidents"] == 0 and j["merged_alerts"] >= 2 and not j["all_green"])
        r = run("-m", "opsagent.agent.patrol", "--data-dir", str(t8), "--loop", "--interval", "0.2", "--max-runs", "3", "--json")
        lines = [json.loads(x) for x in r.stdout.splitlines() if x.strip()]
        check("CLI --loop --max-runs 3：跑 3 轮后退出", r.returncode == 0 and len(lines) == 3, f"{len(lines)} 行 {r.stderr[-120:]}")
        cnt = [i["alert_count"] for i in list_incidents(s10.db_path)]
        check("CLI 循环后计数累加（1 + 1 + 3 = 5），条数不变", cnt and set(cnt) == {5}, str(cnt))
        r = run("-m", "opsagent.agent.patrol", "--data-dir", str(t8), "--window", "0")
        check("CLI 非法参数 --window 0：退出码 2", r.returncode == 2)
        iid8 = list_incidents(s10.db_path)[0]["incident_id"]
        r = run("-m", "opsagent.agent.incident_cli", "--data-dir", str(t8), "ack", iid8)
        r2 = run("-m", "opsagent.agent.incident_cli", "--data-dir", str(t8), "close", iid8, "--reason", "自检")
        r3 = run("-m", "opsagent.agent.incident_cli", "--data-dir", str(t8), "close", iid8, "--reason", "再来")
        r4 = run("-m", "opsagent.agent.incident_cli", "--data-dir", str(t8), "list")
        check("CLI incident_cli：ack 0、close 0、重复 close 2、list 0", (r.returncode, r2.returncode, r3.returncode, r4.returncode) == (0, 0, 2, 0) and "已关闭" in r4.stdout,
              str((r.returncode, r2.returncode, r3.returncode, r4.returncode)))

        # 既有 DDL 约束仍在：审计只追加
        conn = sqlite3.connect(s10.db_path)
        try:
            conn.execute("DELETE FROM audit_log")
            check("审计表仍只许追加（DELETE 被触发器拒绝）", False)
        except sqlite3.DatabaseError:
            check("审计表仍只许追加（DELETE 被触发器拒绝）", True)
        finally:
            conn.close()

    print("\n全部通过" if not _failures else f"\n失败 {len(_failures)} 项：{_failures}")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
