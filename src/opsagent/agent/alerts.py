"""告警入口的公共部分：Webhook 载荷校验、探针结论 → 告警。巡检与 Webhook 共用 store.incidents 落库。

Webhook 载荷（JSON 对象）：
  node         必填  节点号，必须是已知节点（hq-app-01 / hq-db-01 / prod-app-01 / ci-01）
  rule / title 至少填一个。rule 是规则名（去重用），没有就取 title；title 是人读的标题，没有就取 rule
  level        必填  critical 或 warning（不分大小写）
  description  必填  告警描述
  evidence     可选  证据，字符串数组，或 [{kind, ref, summary}] 数组；最多 20 条
未知字段忽略。字符串长度上限：node 64、rule 100、title 200、description 2000、单条证据 500。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from opsagent.nodes.probe import HealthReport
from opsagent.store.incidents import LEVELS, AlertInput

MAX_EVIDENCE = 20
_LIMITS = {"node": 64, "rule": 100, "title": 200, "description": 2000}
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class PayloadError(ValueError):
    """载荷不合规；errors 列出全部问题，调用方原样回给发送方。"""

    def __init__(self, errors: Sequence[str]) -> None:
        super().__init__("；".join(errors))
        self.errors = list(errors)


def normalize_rule(rule: str) -> str:
    """规则名归一：去首尾空白、连续空白合一、转小写。去重键用归一后的值。"""
    return re.sub(r"\s+", " ", rule.strip()).lower()


def _text(payload: dict[str, Any], name: str, errors: list[str], required: bool = False) -> str:
    v = payload.get(name)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            errors.append(f"缺少必填字段 {name}")
        return ""
    if not isinstance(v, str):
        errors.append(f"字段 {name} 必须是字符串")
        return ""
    v = v.strip()
    if _CTRL.search(v):
        errors.append(f"字段 {name} 含控制字符")
    if len(v) > _LIMITS[name]:
        errors.append(f"字段 {name} 过长（{len(v)} > {_LIMITS[name]}）")
    return v


def parse_webhook(payload: Any, known_nodes: Iterable[str], seen_at: datetime | None = None) -> AlertInput:
    """校验 Webhook 载荷并转成 AlertInput；任何问题抛 PayloadError（带全部错误）。"""
    if not isinstance(payload, dict):
        raise PayloadError(["载荷必须是 JSON 对象"])
    errors: list[str] = []
    node = _text(payload, "node", errors, required=True)
    nodes = tuple(known_nodes)
    if node and node not in nodes:
        errors.append(f"未知节点 {node!r}，可用节点：{', '.join(nodes)}")
    rule = _text(payload, "rule", errors)
    title = _text(payload, "title", errors)
    if not rule and not title and not any("rule" in e or "title" in e for e in errors):
        errors.append("rule 与 title 至少填一个")
    description = _text(payload, "description", errors, required=True)

    raw_level = payload.get("level")
    level = ""
    if raw_level is None or (isinstance(raw_level, str) and not raw_level.strip()):
        errors.append("缺少必填字段 level")
    elif not isinstance(raw_level, str) or raw_level.strip().lower() not in LEVELS:
        errors.append(f"level 非法：{raw_level!r}，只能是 {' / '.join(LEVELS)}")
    else:
        level = raw_level.strip().lower()

    items: list[dict[str, str]] = []
    raw_ev = payload.get("evidence")
    if raw_ev is not None:
        if not isinstance(raw_ev, list):
            errors.append("evidence 必须是数组")
        elif len(raw_ev) > MAX_EVIDENCE:
            errors.append(f"evidence 最多 {MAX_EVIDENCE} 条")
        else:
            for n, e in enumerate(raw_ev, 1):
                if isinstance(e, str) and e.strip():
                    items.append({"kind": "webhook", "ref": f"evidence[{n}]", "summary": e.strip()[:500]})
                elif isinstance(e, dict) and isinstance(e.get("summary"), str) and e["summary"].strip():
                    items.append({"kind": str(e.get("kind") or "webhook")[:40], "ref": str(e.get("ref") or f"evidence[{n}]")[:200],
                                  "summary": e["summary"].strip()[:500]})
                else:
                    errors.append(f"evidence[{n}] 必须是非空字符串或带 summary 的对象")
    if errors:
        raise PayloadError(errors)

    items.insert(0, {"kind": "webhook", "ref": "description", "summary": description})
    return AlertInput(
        node_id=node, rule=normalize_rule(rule or title), level=level, title=title or rule,
        items=tuple(items), source="alert", seen_at=seen_at, summary=description,
    )


def alerts_from_report(report: HealthReport, seen_at: datetime | None = None, trace_id: str | None = None) -> list[AlertInput]:
    """探针结论 → 告警：warning/critical 的原因按规则名（探针 code）分组，每个（节点, 规则）一条。

    级别取该规则下最高严重度；证据 = 每个命中对象一条（subject + 探针原文，含命中的指标值）。
    info 级（如证书 14 天内到期预警）不出告警。
    """
    groups: dict[str, list] = {}
    for r in report.blocking():
        groups.setdefault(r.code, []).append(r)
    out = []
    for code, reasons in groups.items():
        level = "critical" if any(r.severity == "critical" for r in reasons) else "warning"
        details = [r.detail for r in reasons]
        title = details[0] if len(details) == 1 else f"{details[0]} 等 {len(details)} 项"
        out.append(AlertInput(
            node_id=report.node_id, rule=code, level=level, title=title,
            items=tuple({"kind": "probe", "ref": f"{report.node_id}/{r.subject}", "summary": r.detail} for r in reasons),
            source="patrol", seen_at=seen_at, trace_id=trace_id, summary="；".join(details),
        ))
    return out
