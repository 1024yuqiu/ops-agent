"""CMDB 资产查询适配器（三期备接，企业接口 #6）：按节点名查资产信息，喂进诊断上下文。

- 接口：GET <OPSAGENT_CMDB_URL>/api/v1/assets?hostname=<节点名>，鉴权头 Authorization: Bearer <令牌>；
  返回 {"data": [资产, ...], "total": n}，契约见 contracts/cmdb-api.json（必需字段、类型）。
- 查到：返回规范化后的资产信息（资产编号、环境、负责人、所属部门、承载业务、重要等级、维护窗口、机房位置等）；
  查不到：返回 None；对端不可达或返回不合契约：抛 IntegrationError。
- 诊断服务在出结论后调用（DiagnosisService），结果写在诊断结论的 context.cmdb 里，演示台事故页可见；
  查询失败只记在 context.cmdb.error，不影响诊断结论本身（诊断判定不依赖 CMDB）。
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from opsagent.config import Settings
from opsagent.integrations.http import IntegrationError, request_json

REQUIRED = ("hostname", "asset_id", "env", "owner", "department", "business", "criticality")
OPTIONAL = ("ip", "os", "location", "maintenance_window", "vendor", "purchase_date", "tags")


class CmdbAdapter:
    def __init__(self, url: str, token: str, timeout: float = 5.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def lookup(self, hostname: str) -> dict[str, Any] | None:
        q = urllib.parse.urlencode({"hostname": hostname})
        resp = request_json("GET", f"{self.url}/api/v1/assets?{q}", headers={"Authorization": f"Bearer {self.token}"},
                            timeout=self.timeout, secrets=(self.token,))
        if not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
            raise IntegrationError("CMDB 返回缺 data 数组")
        rows = [r for r in resp["data"] if isinstance(r, dict) and r.get("hostname") == hostname]
        if not rows:
            return None
        row = rows[0]
        missing = [k for k in REQUIRED if not row.get(k)]
        if missing:
            raise IntegrationError(f"CMDB 资产 {hostname} 缺必需字段：{', '.join(missing)}")
        return {k: row.get(k) for k in (*REQUIRED, *OPTIONAL) if k in row}


def build_cmdb(settings: Settings) -> CmdbAdapter | None:
    if settings.cmdb_source == "http":
        return CmdbAdapter(settings.cmdb_url, settings.cmdb_token, settings.cmdb_timeout_s)
    return None


def context_for(settings: Settings, node_id: str) -> dict[str, Any] | None:
    """诊断上下文用：未启用返回 None；启用时返回 {source, asset} 或 {source, error}，永不抛异常。"""
    adapter = build_cmdb(settings)
    if adapter is None:
        return None
    try:
        asset = adapter.lookup(node_id)
    except IntegrationError as exc:
        return {"source": "cmdb", "node_id": node_id, "asset": None, "error": str(exc)}
    return {"source": "cmdb", "node_id": node_id, "asset": asset, "error": None if asset else f"CMDB 里没有主机 {node_id}"}
