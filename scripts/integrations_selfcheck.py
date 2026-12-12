"""Zabbix / 夜莺 / CMDB 备接适配器的契约测试（三期，企业接口 #3、#6）。全部对本地 mock 服务，临时目录里跑。

    uv run python scripts/integrations_selfcheck.py

- 契约文件 contracts/*.json 存在且字段齐；mock 服务按契约校验每个请求，不合契约记 violation（本脚本断言 violation 为空）；
- Zabbix：problem.get + trigger.get 映射成告警（级别映射、标签规则名、低级别不接入），host.get 映射成资产；
  令牌错误时对端返回 JSON-RPC error，适配器报 IntegrationError 且令牌不出现在错误文本里；
- 夜莺：alert-cur-events 与 targets 两个接口，同样的映射与鉴权失败用例；
- 告警入库：ingest() 走 IncidentStore.raise_alert，与 Webhook / 巡检同一条去重路径（同节点同规则合并），不在节点清单的主机跳过并列明；
- CMDB：按节点名查到资产（必需字段齐）、查无此主机返回 None、令牌错误报错；
  诊断服务开 CMDB 后，诊断结论带 context.cmdb（资产编号、负责人等），演示台事故接口能读到；CMDB 不可达不影响诊断结论。
全部通过退出码 0。数据均为虚构，仅做演示用途。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import urllib.request
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from opsagent.agent.diagnosis import DiagnosisService  # noqa: E402
from opsagent.agent.patrol import Patrol  # noqa: E402
from opsagent.config import load_settings  # noqa: E402
from opsagent.console.app import build_server  # noqa: E402
from opsagent.integrations.cmdb import CmdbAdapter, context_for  # noqa: E402
from opsagent.integrations.http import IntegrationError  # noqa: E402
from opsagent.integrations.mocks import MOCK_TOKEN, MockServer  # noqa: E402
from opsagent.integrations.monitor import NightingaleAdapter, ZabbixAdapter  # noqa: E402
from opsagent.nodes.injector import Injector  # noqa: E402
from opsagent.nodes.store import NodeStore  # noqa: E402
from opsagent.store.incidents import IncidentStore, list_incidents  # noqa: E402

_failures: list[str] = []
NODES = ("hq-app-01", "hq-db-01", "prod-app-01", "ci-01")


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    if not ok:
        _failures.append(name)
    return ok


def raises(fn) -> str | None:
    try:
        fn()
    except IntegrationError as exc:
        return str(exc)
    return None


def contracts() -> None:
    print("\n== 契约文件 ==")
    for name, keys in (("zabbix", ("transport", "methods", "mapping")), ("nightingale", ("headers", "endpoints", "mapping")),
                       ("cmdb", ("endpoint", "response_required", "asset_required"))):
        d = json.loads((ROOT / "contracts" / f"{name}-api.json").read_text(encoding="utf-8"))
        check(f"contracts/{name}-api.json 字段齐", all(k in d for k in keys), "、".join(keys))


def zabbix(base: Path) -> None:
    print("\n== Zabbix（JSON-RPC 2.0，Bearer 令牌） ==")
    extra = {"problems": [{"eventid": "880199", "objectid": "20999", "clock": "1765440300", "name": "测试：不在清单的主机", "severity": "5", "tags": []}],
             "triggers": {"20999": "not-in-inventory"}}
    with MockServer("zabbix", extra=extra) as m:
        z = ZabbixAdapter(m.url, MOCK_TOKEN)
        alerts = z.fetch_alerts()
        got = {(a.node_id, a.rule, a.level) for a in alerts}
        check("告警映射：severity 4 → critical、2 → warning、1 不接入；规则名取 opsagent_rule 标签",
              ("hq-app-01", "disk_high", "critical") in got and ("prod-app-01", "log_rotate_failed", "warning") in got
              and all(a.node_id != "ci-01" for a in alerts), str(sorted(got)))
        assets = z.fetch_assets()
        check("资产映射：host.get → 4 台节点主机名与 IP", sorted(a.node_id for a in assets) == sorted(NODES) and all(a.ip for a in assets))
        methods = [r["body"]["method"] for r in m.requests if isinstance(r.get("body"), dict)]
        check("请求合契约：POST /api_jsonrpc.php、Bearer 令牌、JSON-RPC 2.0、方法与必需参数", not m.violations
              and methods[:2] == ["problem.get", "trigger.get"] and all(r["headers"].get("Authorization") == f"Bearer {MOCK_TOKEN}" for r in m.requests),
              f"方法 {methods}；违约 {m.violations}")
        err = raises(lambda: ZabbixAdapter(m.url, "wrong-token-123").fetch_alerts())
        check("令牌错误：对端返回 JSON-RPC error，适配器报错且错误文本不含令牌", bool(err) and "wrong-token-123" not in err, err or "")
        s = replace(load_settings(), data_dir=base / "zbx", db_path=base / "zbx" / "ops-agent.db")
        (base / "zbx").mkdir()
        store = IncidentStore.from_settings(s)
        r1 = z.ingest(store, NODES)
        r2 = z.ingest(store, NODES)
        rows = list_incidents(s.db_path)
        check("告警入库：走 raise_alert 去重路径（第二次拉取合并而不新开），不在清单的主机跳过并列明",
              len(r1["created"]) == 2 and not r2["created"] and len(r2["merged"]) == 2 and len(rows) == 2
              and any("not-in-inventory" in x for x in r1["skipped"]) and all(r["source"] == "alert" for r in rows),
              f"首次新建 {r1['created']}，二次合并 {r2['merged']}，跳过 {r1['skipped']}")
        # 与巡检同键合并：S01 注入后巡检的 disk_high 并入 Zabbix 开的事故
        inj = Injector.from_settings(s)
        NodeStore.from_settings(s).ensure_initialized()
        inj.reset()
        inj.inject("S01")
        Patrol.from_settings(s).run_once()
        disk = [r for r in list_incidents(s.db_path) if r["node_id"] == "hq-app-01" and r["rule"] == "disk_high"]
        check("Zabbix 告警与巡检同节点同规则合并为一起事故", len(disk) == 1 and disk[0]["alert_count"] == 3, f"{disk[0]['incident_id']} alert_count={disk[0]['alert_count']}" if disk else "")
    check("Zabbix 对端不可达：报 IntegrationError，不吞错", bool(raises(lambda: ZabbixAdapter("http://127.0.0.1:9", MOCK_TOKEN, 2).fetch_alerts())))


def nightingale(base: Path) -> None:
    print("\n== 夜莺（X-User-Token） ==")
    with MockServer("nightingale") as m:
        n = NightingaleAdapter(m.url, MOCK_TOKEN)
        alerts = n.fetch_alerts()
        check("告警映射：severity 1 → critical，3（info）不接入；规则名取 opsagent_rule 标签",
              [(a.node_id, a.rule, a.level) for a in alerts] == [("prod-app-01", "service_not_running", "critical")], str(alerts))
        check("资产映射：targets → 4 台节点", sorted(a.node_id for a in n.fetch_assets()) == sorted(NODES))
        check("请求合契约：路径、查询参数 p/limit、X-User-Token", not m.violations and all(r["headers"].get("X-User-Token") == MOCK_TOKEN for r in m.requests),
              f"违约 {m.violations}")
        err = raises(lambda: NightingaleAdapter(m.url, "wrong-token-456").fetch_alerts())
        check("令牌错误：适配器报错且错误文本不含令牌", bool(err) and "wrong-token-456" not in err, err or "")
        s = replace(load_settings(), data_dir=base / "n9e", db_path=base / "n9e" / "ops-agent.db")
        (base / "n9e").mkdir()
        r = n.ingest(IncidentStore.from_settings(s), NODES)
        check("告警入库：夜莺告警开事故（source=alert）", len(r["created"]) == 1, str(r))


def cmdb(base: Path) -> None:
    print("\n== CMDB（按节点名查资产，喂诊断上下文） ==")
    with MockServer("cmdb") as m:
        c = CmdbAdapter(m.url, MOCK_TOKEN)
        a = c.lookup("hq-app-01")
        check("按节点名查到资产，必需字段齐（资产编号、环境、负责人、部门、承载业务、重要等级）",
              bool(a) and a["asset_id"] == "YS-SRV-0101" and a["owner"] == "周屿" and a["department"] == "技术中心运维部", str(a)[:120])
        check("查无此主机返回 None（不算错误）", c.lookup("not-in-inventory") is None)
        err = raises(lambda: CmdbAdapter(m.url, "wrong-token-789").lookup("hq-app-01"))
        check("令牌错误：报错且错误文本不含令牌", bool(err) and "wrong-token-789" not in err, err or "")
        check("请求合契约：GET /api/v1/assets?hostname=、Bearer 令牌", not m.violations, f"违约 {m.violations}")

        tmp = base / "cmdb"
        tmp.mkdir()
        s = replace(load_settings(), data_dir=tmp, db_path=tmp / "ops-agent.db", cmdb_source="http", cmdb_url=m.url, cmdb_token=MOCK_TOKEN)
        inj = Injector.from_settings(s)
        inj.reset()
        inj.inject("S07")
        Patrol.from_settings(s).run_once()
        iid = list_incidents(s.db_path)[0]["incident_id"]
        d = asyncio.run(DiagnosisService(s).diagnose_incident(iid))
        ctx = (d.get("context") or {}).get("cmdb") or {}
        check("诊断结论带 context.cmdb：资产编号 YS-SRV-0101、负责人周屿，且不改变诊断结论（根因已定、可自动修）",
              (ctx.get("asset") or {}).get("asset_id") == "YS-SRV-0101" and d["verdict"] == "confirmed" and d["disposition"]["direction"] == "auto_fix",
              json.dumps(ctx, ensure_ascii=False)[:160])
        srv = build_server(replace(s, web_port=0))
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/incidents/{iid}"
            body = json.loads(urllib.request.urlopen(url, timeout=10).read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()
        check("演示台事故接口可见 CMDB 资产（/api/incidents/<事故号> 的 diagnosis.context.cmdb）",
              ((body.get("diagnosis") or {}).get("context") or {}).get("cmdb", {}).get("asset", {}).get("owner") == "周屿"
              and body.get("disclaimer") == "数据均为虚构，仅做演示用途")
    down = context_for(replace(load_settings(), cmdb_source="http", cmdb_url="http://127.0.0.1:9", cmdb_token=MOCK_TOKEN, cmdb_timeout_s=2), "hq-app-01")
    check("CMDB 不可达：context 只记 error，不抛异常（诊断不依赖 CMDB）", bool(down) and down["asset"] is None and bool(down["error"]), (down or {}).get("error", ""))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="opsagent-integ-") as tmp:
        base = Path(tmp)
        contracts()
        zabbix(base)
        nightingale(base)
        cmdb(base)
    print()
    if _failures:
        print(f"备接适配器契约测试失败：{len(_failures)} 项 —— {_failures}")
        return 1
    print("备接适配器契约测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
