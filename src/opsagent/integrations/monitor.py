"""告警 / 资产接入适配器：Zabbix 与夜莺（Nightingale）（三期备接，企业接口 #3）。

两个适配器对外同一接口：
- fetch_alerts() → list[MonitorAlert]：拉取当前未恢复的告警，映射成本系统的告警（节点、规则、级别、标题、证据）；
- fetch_assets() → list[MonitorAsset]：拉取被监控主机清单（主机名、IP、标签）；
- ingest(store, node_ids) → 逐条交给 IncidentStore.raise_alert（source=alert），走与 Webhook 入口同一条去重与开事故路径；
  主机名不在本系统节点清单里的告警跳过并列明原因，不猜映射。

接口契约（请求方法、路径、鉴权头、必需字段）写在 contracts/zabbix-api.json 与 contracts/nightingale-api.json，
scripts/integrations_selfcheck.py 起 mock 服务按契约校验请求并回放响应。
- Zabbix：JSON-RPC 2.0（POST <url>/api_jsonrpc.php，Authorization: Bearer <API token>，Zabbix 6.4+ 的令牌方式）。
  告警 = problem.get（当前问题）+ trigger.get（selectHosts 取主机名）；资产 = host.get（selectInterfaces 取 IP、selectTags）。
  级别映射：severity 4/5（High/Disaster）→ critical，2/3（Warning/Average）→ warning，0/1（未分类/信息）不接入。
- 夜莺 v6/v7：GET <url>/api/n9e/alert-cur-events/list、GET <url>/api/n9e/targets，鉴权头 X-User-Token。
  级别映射：severity 1 → critical，2 → warning，3（info）不接入。
规则名：告警带标签 opsagent_rule=<规则> 时用它（与巡检规则同名才能与巡检告警去重合并），否则取告警名规范化。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from opsagent.config import Settings
from opsagent.integrations.http import IntegrationError, request_json


@dataclass(frozen=True)
class MonitorAlert:
    node_id: str
    rule: str
    level: str  # critical / warning
    title: str
    description: str
    source_ref: str  # 对端的事件号，便于回查
    tags: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MonitorAsset:
    node_id: str
    ip: str | None
    tags: dict[str, str]
    source_ref: str


def _rule(tags: dict[str, str], name: str) -> str:
    if tags.get("opsagent_rule"):
        return tags["opsagent_rule"].strip().lower()
    return re.sub(r"\s+", " ", name).strip().lower()


class MonitorAdapter:
    name = "base"

    def fetch_alerts(self) -> list[MonitorAlert]:  # pragma: no cover
        raise NotImplementedError

    def fetch_assets(self) -> list[MonitorAsset]:  # pragma: no cover
        raise NotImplementedError

    def ingest(self, store: Any, node_ids: tuple[str, ...]) -> dict[str, Any]:
        """把拉到的告警交给 IncidentStore.raise_alert（与 Webhook 入口同一条去重路径）。"""
        from opsagent.store.incidents import AlertInput  # noqa: PLC0415

        created, merged, skipped = [], [], []
        for a in self.fetch_alerts():
            if a.node_id not in node_ids:
                skipped.append(f"{a.source_ref}：主机 {a.node_id} 不在节点清单（{', '.join(node_ids)}）")
                continue
            res = store.raise_alert(AlertInput(
                node_id=a.node_id, rule=a.rule, level=a.level, title=a.title, source="alert", summary=a.description,
                items=({"kind": "other", "ref": f"{self.name}:{a.source_ref}", "summary": a.description[:300]},)))
            (created if res.created else merged).append(res.incident_id)
        return {"source": self.name, "created": created, "merged": merged, "skipped": skipped}


class ZabbixAdapter(MonitorAdapter):
    name = "zabbix"

    def __init__(self, url: str, token: str, timeout: float = 5.0) -> None:
        self.url = url.rstrip("/") + "/api_jsonrpc.php"
        self.token = token
        self.timeout = timeout
        self._id = 0

    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        self._id += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": self._id}
        resp = request_json("POST", self.url, headers={"Authorization": f"Bearer {self.token}"}, body=body,
                            timeout=self.timeout, secrets=(self.token,))
        if not isinstance(resp, dict) or resp.get("jsonrpc") != "2.0":
            raise IntegrationError(f"Zabbix {method} 返回不是 JSON-RPC 2.0")
        if "error" in resp:
            err = resp["error"] or {}
            raise IntegrationError(f"Zabbix {method} 报错 {err.get('code')}：{err.get('message')} {err.get('data', '')}".strip())
        if "result" not in resp:
            raise IntegrationError(f"Zabbix {method} 返回缺 result")
        return resp["result"]

    def fetch_alerts(self) -> list[MonitorAlert]:
        problems = self._rpc("problem.get", {"output": ["eventid", "objectid", "clock", "name", "severity"], "selectTags": "extend",
                                             "recent": False, "sortfield": ["eventid"], "sortorder": "DESC"})
        trigger_ids = sorted({p["objectid"] for p in problems})
        hosts: dict[str, str] = {}
        if trigger_ids:
            for t in self._rpc("trigger.get", {"triggerids": trigger_ids, "output": ["triggerid", "description"],
                                               "selectHosts": ["host"]}):
                if t.get("hosts"):
                    hosts[t["triggerid"]] = t["hosts"][0]["host"]
        out = []
        for p in problems:
            sev = int(p["severity"])
            if sev < 2:
                continue
            tags = {t["tag"]: t.get("value", "") for t in p.get("tags", [])}
            host = hosts.get(p["objectid"])
            if host is None:
                continue
            out.append(MonitorAlert(host, _rule(tags, p["name"]), "critical" if sev >= 4 else "warning", p["name"],
                                    f"Zabbix 问题 {p['eventid']}：{p['name']}（severity={sev}）", f"event/{p['eventid']}", tags))
        return out

    def fetch_assets(self) -> list[MonitorAsset]:
        rows = self._rpc("host.get", {"output": ["hostid", "host", "name", "status"], "selectInterfaces": ["ip"], "selectTags": "extend"})
        return [MonitorAsset(h["host"], (h.get("interfaces") or [{}])[0].get("ip"), {t["tag"]: t.get("value", "") for t in h.get("tags", [])},
                             f"host/{h['hostid']}") for h in rows]


class NightingaleAdapter(MonitorAdapter):
    name = "nightingale"

    def __init__(self, url: str, token: str, timeout: float = 5.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _get(self, path: str) -> Any:
        resp = request_json("GET", self.url + path, headers={"X-User-Token": self.token}, timeout=self.timeout, secrets=(self.token,))
        if not isinstance(resp, dict) or "dat" not in resp or "err" not in resp:
            raise IntegrationError(f"夜莺 {path} 返回缺 dat/err")
        if resp["err"]:
            raise IntegrationError(f"夜莺 {path} 报错：{resp['err']}")
        dat = resp["dat"] or {}
        if not isinstance(dat.get("list"), list):
            raise IntegrationError(f"夜莺 {path} 返回 dat.list 不是数组")
        return dat["list"]

    @staticmethod
    def _tags(raw: list[str] | None) -> dict[str, str]:
        out = {}
        for t in raw or []:
            k, _, v = str(t).partition("=")
            out[k] = v
        return out

    def fetch_alerts(self) -> list[MonitorAlert]:
        out = []
        for e in self._get("/api/n9e/alert-cur-events/list?p=1&limit=200"):
            sev = int(e["severity"])
            if sev not in (1, 2):
                continue
            tags = self._tags(e.get("tags"))
            out.append(MonitorAlert(e["target_ident"], _rule(tags, e["rule_name"]), "critical" if sev == 1 else "warning", e["rule_name"],
                                    f"夜莺告警 {e['id']}：{e['rule_name']}" + (f"；{e['rule_note']}" if e.get("rule_note") else ""),
                                    f"alert-cur-events/{e['id']}", tags))
        return out

    def fetch_assets(self) -> list[MonitorAsset]:
        return [MonitorAsset(t["ident"], t.get("host_ip"), self._tags(t.get("tags")), f"targets/{t['ident']}")
                for t in self._get("/api/n9e/targets?p=1&limit=200")]


def build_monitor(settings: Settings) -> MonitorAdapter | None:
    if settings.monitor_source == "zabbix":
        return ZabbixAdapter(settings.monitor_url, settings.monitor_token, settings.monitor_timeout_s)
    if settings.monitor_source == "nightingale":
        return NightingaleAdapter(settings.monitor_url, settings.monitor_token, settings.monitor_timeout_s)
    return None


def main(argv: list[str] | None = None) -> int:
    """命令行：`uv run python -m opsagent.integrations.monitor pull`（拉一次告警入库）/ `assets`（列资产）。"""
    import argparse  # noqa: PLC0415
    import json  # noqa: PLC0415
    import sys  # noqa: PLC0415

    from opsagent.config import load_settings  # noqa: PLC0415
    from opsagent.nodes.store import NodeStore  # noqa: PLC0415
    from opsagent.store.incidents import IncidentStore  # noqa: PLC0415

    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Zabbix / 夜莺告警与资产接入（备接）")
    ap.add_argument("cmd", choices=("pull", "assets"))
    args = ap.parse_args(argv)
    settings = load_settings()
    adapter = build_monitor(settings)
    if adapter is None:
        print("未启用：OPSAGENT_MONITOR_SOURCE=none", file=sys.stderr)
        return 2
    try:
        if args.cmd == "pull":
            out: Any = adapter.ingest(IncidentStore.from_settings(settings), NodeStore.from_settings(settings).node_ids)
        else:
            out = [a.__dict__ for a in adapter.fetch_assets()]
    except IntegrationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
