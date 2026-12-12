"""诊断规则：告警规则 → 候选根因假设（各对应一篇 SOP 的判定分支）→ 按 SOP「排查步骤」逐项用工具取证。

确定性流程，不调用模型。每个 playbook：
1. 先做「症状复现」闸门：告警说的现象此刻在工具返回里看不到，假设记为 not_reproduced，不往下猜；
2. 按 SOP 排查步骤逐步取证，每一步写一条 Check（pass / fail / unknown），证据挂在 Check 上；
3. SOP「根因判定」那一步列出的条件全部成立才 confirmed，并按 SOP 与 SOP-14 定处置方向（auto_fix / handoff）；
   条件不全 → inconclusive，并写明缺什么（missing）；现有只读工具做不到的步骤记入 unverifiable，如实上报。

阈值与判定条件都抄自 content/sop 对应篇的排查步骤（每处注明出处）。本模块不认识任何场景编号，也不读场景文件。
节点症状解析依赖健康探针原因的文字格式（探针模块 probe 的 detail 原文），这里只认格式，不读节点状态文件。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from opsagent.agent.diag_types import Call, Ctx, Hyp, Symptom, minutes_between

# ---------- 节点症状：node_list 里的探针原因 → 规则名 + 对象 ----------

SYMPTOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple((code, re.compile(p)) for code, p in (
    ("service_not_running", r"^服务 (?P<subject>\S+) 状态为 (?P<state>[a-z]+)(?:（(?P<how>[^）]*)）)?$"),
    ("port_closed", r"^服务 (?P<subject>\S+) 端口 (?P<port>\d+) 不可连$"),
    ("health_no_response", r"^服务 (?P<subject>\S+) (?P<path>\S+) 无响应"),
    ("health_bad_status", r"^服务 (?P<subject>\S+) (?P<path>\S+) 返回 (?P<code>\d+)$"),
    ("health_slow", r"^服务 (?P<subject>\S+) 健康检查耗时 (?P<ms>\d+)ms$"),
    ("pool_saturated", r"^服务 (?P<subject>\S+) 线程池占满（worker_busy=(?P<busy>\d+) / pool\.size=(?P<size>\d+)）$"),
    ("cpu_pct_high", r"^CPU使用率 (?P<value>[\d.]+)%"),
    ("mem_used_pct_high", r"^内存使用率 (?P<value>[\d.]+)%"),
    ("disk_high", r"^卷 (?P<subject>\S+) 使用率 (?P<value>[\d.]+)%"),
    ("smart_failing", r"^卷 (?P<subject>\S+) SMART 自检异常（Reallocated_Sector_Ct=(?P<raw>\d+)）$"),
    ("conn_exhausted", r"^连接数 (?P<value>\d+) 已用满上限 (?P<limit>\d+)$"),
    ("conn_high", r"^连接数 (?P<value>\d+) 达上限"),
    ("cert_expired", r"^证书 (?P<subject>\S+) 已过期（days_left=(?P<days>-?\d+)）$"),
    ("log_rotate_failed", r"^日志 (?P<subject>\S+) 最近一次轮转结果：(?P<result>.+)$"),
    ("job_disabled", r"^计划任务 (?P<subject>\S+) 被停用$"),
    ("backup_failed", r"^备份任务 (?P<subject>\S+) 最近一次结果为 (?P<result>\S+)$"),
    ("dependency_down", r"^依赖 (?P<subject>\S+) 不可达$"),
    ("file_corrupted", r"^文件 (?P<subject>\S+) 校验和与记录不一致$"),
))

_NODE_HEAD = re.compile(r"^(?P<node>[a-z][a-z0-9-]*): (?P<status>healthy|degraded|down|unknown) — (?P<rest>.*)$")


def node_reasons(message: str, node_id: str) -> list[str]:
    """从 node_list 的 message 里取出某台节点的原因原文（message 由「<节点>: <状态> — 原因；原因」按「；」拼接）。"""
    out: list[str] = []
    current: str | None = None
    for piece in message.split("；"):
        piece = piece.strip()
        m = _NODE_HEAD.match(piece)
        if m:
            current = m.group("node")
            piece = m.group("rest").strip()
        if current == node_id and piece:
            out.append(piece)
    return out


def classify(detail: str) -> tuple[str, str | None, dict[str, str]] | None:
    for code, pat in SYMPTOM_PATTERNS:
        m = pat.match(detail)
        if m:
            fields = {k: v for k, v in m.groupdict().items() if v is not None}
            return code, fields.pop("subject", None), fields
    return None


# 每条规则对应的指标名（拼 sop_search 的 query 用：第 2 单实测，带上报错原文与指标名召回更稳）
RULE_METRICS: dict[str, str] = {
    "disk_high": "disk_used_pct log_bytes", "health_bad_status": "http_status", "service_not_running": "process_alive port_open",
    "port_closed": "port_open", "health_no_response": "http_status worker_busy", "pool_saturated": "worker_busy pool.size",
    "health_slow": "response_ms", "mem_used_pct_high": "mem_used_pct mem_rss_mb", "cpu_pct_high": "cpu_pct",
    "cert_expired": "days_left not_after", "log_rotate_failed": "log_rate_mb_per_min log_bytes", "smart_failing": "SMART",
    "backup_failed": "backup last_result", "dependency_down": "port_open", "file_corrupted": "checksum",
    "conn_high": "conn_count", "conn_exhausted": "conn_count", "job_disabled": "scheduler.jobs enabled",
}


# ---------- 小工具 ----------


def num(v: float | int | None) -> str:
    if v is None:
        return "—"
    return str(int(v)) if float(v).is_integer() else f"{v:.1f}".rstrip("0").rstrip(".")


_MAX_FILES = 6


def rate(v: float) -> str:
    """速率：小数保留 3 位有效数字（0.002 不显示成 0），大数取整（不出现科学计数法）。"""
    return f"{v:.0f}" if abs(v) >= 100 else f"{v:.3g}"


def gib(b: float) -> str:
    return f"{b / 1024 ** 3:.1f} GB" if b >= 1024 ** 3 else f"{b / 1024 ** 2:.0f} MB"


def svc_of_source(source: str) -> str | None:
    m = re.match(r"^logs/([A-Za-z0-9_.-]+)\.log$", source or "")
    return m.group(1) if m else None


def recent(points: list[tuple[int, str, float]], minutes: float) -> list[tuple[int, str, float]]:
    last = points[-1][1]
    return [p for p in points if minutes_between(p[1], last) <= minutes]


def first(items: list[str]) -> str | None:
    return items[0] if items else None


def ref(sop: str, step: int | None, section: str = "排查步骤") -> str:
    return f"{sop} {section}" + (f" {step}" if step is not None else "")


def own_lines(call: Call, svc: str | None) -> list[tuple[int, dict]]:
    """日志行里属于某服务的（来源文件是 logs/<服务>.log，或正文点名该服务）。svc 为空时全取。"""
    if not call.ok:
        return []
    return [(i, ln) for i, ln in call.lines()
            if svc is None or ln["source"] == f"logs/{svc}.log" or re.search(rf"(?<![\w-]){re.escape(svc)}(?![\w-])", ln["message"])]


def ev_points(ctx: Ctx, call: Call, pts: list[tuple[int, str, float]], excerpt: str, step: str, stance: str = "supports") -> str:
    return ctx.ev(call, [["data", "points", i, "value"] for i, _, _ in pts], excerpt, step, stance)


def ev_none(ctx: Ctx, call: Call, excerpt: str, step: str) -> str:
    """「查了、没有命中」也是证据（用于排除某方向）：记录返回的空行列表。"""
    return ctx.ev(call, [["data", "lines"]], excerpt, step, "refutes")


def tool_gap(ctx: Ctx, h: Hyp, step: int | None, call: Call) -> Hyp:
    ctx.check(h, step, "unknown", f"{call.tool} 调用失败：{call.message}", [])
    h.status, h.note = "inconclusive", f"{ref(h.sop, step)} 取证失败"
    h.missing.append(f"{ref(h.sop, step)}：{call.tool}({call.args}) 返回 {call.status}：{call.message}")
    return h


def not_reproduced(h: Hyp, note: str) -> Hyp:
    h.status, h.note = "not_reproduced", note
    h.excluded.append(note)
    return h


def ruled_out(h: Hyp, note: str) -> Hyp:
    h.status, h.note = "ruled_out", note
    h.excluded.append(note)
    return h


def inconclusive(h: Hyp, note: str, missing: str) -> Hyp:
    h.status, h.note = "inconclusive", note
    h.missing.append(missing)
    return h


def auto_fix(h: Hyp, summary: str, sections: tuple[str, ...] = ("处置命令", "回滚方法")) -> None:
    h.direction, h.disposition_sop, h.disposition_sections = "auto_fix", h.sop, list(sections)
    h.disposition_summary = summary + "具体方案（逐条命令、预期效果、回滚命令）由方案生成环节（三期）给出，须人工审批后执行。"


def handoff(h: Hyp, trigger: str, actions: list[str], summary: str = "") -> None:
    h.direction, h.handoff_trigger, h.disposition_sop = "handoff", trigger, "SOP-14"
    h.disposition_sections = ["适用症状", "排查步骤", "处置命令"]
    h.disposition_summary = summary or "转人工：按 SOP-14 落转人工记录（证据包），不执行任何自动动作。"
    h.suggested_actions = actions
    h.refs.append(("SOP-14", ["适用症状", "排查步骤"], "转人工判定"))


def new_hyp(name: str, subject: str | None) -> Hyp:
    spec = PLAYBOOKS[name]
    return Hyp(key=f"{name}:{subject or '*'}", name=spec.title, sop=spec.sop, fault_type=spec.fault_type,
               subject=subject, explains=set(spec.explains))


def pick(hint: str | None, options: list[str]) -> str | None:
    return hint if hint in options else first(options)


# ---------- SOP-01 日志未轮转写满数据卷 ----------


async def pb_disk_log(ctx: Ctx, hint: str | None) -> Hyp:
    vol = pick(hint, ctx.subjects("disk_high"))
    h, S = new_hyp("disk_log", vol), "SOP-01"
    await ctx.sop(S)
    label = f"卷 {vol} " if vol else "各卷最高"
    # 1 确认告警真实：连续 5 分钟不低于 90%
    c = await ctx.metrics("disk_used_pct", 30, vol)
    if not c.ok:
        return tool_gap(ctx, h, 1, c)
    pts = c.points()
    last = pts[-1][2]
    rec = recent(pts, 5)
    e1 = ev_points(ctx, c, rec, f"{label}disk_used_pct 最近 5 分钟：{'、'.join(num(v) for _, _, v in rec)}（%）", ref(S, 1))
    if last < 90:
        ctx.check(h, 1, "fail", f"{label}使用率 {num(last)}%，低于 90% 告警线", [e1])
        return not_reproduced(h, f"磁盘写满：{label}使用率 {num(last)}%，低于 90% 告警线（SOP-01 排查步骤 1）")
    sustained = all(v >= 90 for _, _, v in rec)
    ctx.check(h, 1, "pass" if sustained else "fail",
              f"{label}使用率 {num(last)}%，最近 5 分钟 {'均' if sustained else '并非都'}不低于 90%", [e1])
    if not sustained:
        return inconclusive(h, "单点尖峰，SOP-01 第 1 步要求连续 5 分钟不低于 90% 才确认", "SOP-01 排查步骤 1：磁盘高位未持续 5 分钟")
    # 4 复核报错原文（先查：报错行指明写失败的文件，作为第 2 步找占满来源的候选）
    c4 = await ctx.logs("No space left on device", 60)
    hits = c4.lines() if c4.ok else []
    e4 = [ctx.ev_line(c4, i, ref(S, 4)) for i, _ in hits[-3:]] or ([ev_none(ctx, c4, "近 1 小时没有 No space left on device", ref(S, 4))] if c4.ok else [])
    ctx.check(h, 4, "pass" if hits else "fail", f"近 1 小时 No space left on device 命中 {len(hits)} 行", e4)
    files: list[str] = []
    for _, ln in hits:
        m = re.search(r"path=(\S+)", ln["message"])
        for f in ([m.group(1)] if m else []) + [ln["source"]]:
            if f and f not in files:
                files.append(f)
    # 2 找占满来源：日志文件大小单向增长、写入速率陡增（≥5 倍，取 SOP-13 的暴涨口径）
    best = None
    for f in files[:_MAX_FILES]:
        cb, cr = await ctx.metrics("log_bytes", 120, f), await ctx.metrics("log_rate_mb_per_min", 120, f)
        if not (cb.ok and cr.ok):
            continue
        bp, rp = cb.points(), cr.points()
        mono = all(b >= a for (_, _, a), (_, _, b) in zip(bp, bp[1:]))
        grow = bp[-1][2] - bp[0][2]
        r0, r1 = rp[0][2], rp[-1][2]
        surge = r1 >= 5 * r0 if r0 > 0 else r1 > 0
        if mono and surge and (best is None or grow > best[1]):
            best = (f, grow, cb, bp, cr, rp)
    if best is None:
        ctx.check(h, 2, "fail" if files else "unknown",
                  "报错指向的日志文件没有单向陡增" if files else "没有报错行可定位候选日志文件", e4)
        return inconclusive(h, "占用来源未定位到应用日志（SOP-01 第 2 步：日志平稳而数据卷仍高属业务数据增长，转人工）",
                            "SOP-01 排查步骤 2：未找到持续单向增长的应用日志文件")
    f, grow, cb, bp, cr, rp = best
    e2 = [ev_points(ctx, cb, [bp[0], bp[-1]], f"{f} log_bytes 2 小时内 {gib(bp[0][2])} → {gib(bp[-1][2])}（单向增长）", ref(S, 2)),
          ev_points(ctx, cr, [rp[0], rp[-1]], f"{f} 写入速率 {rate(rp[0][2])} → {rate(rp[-1][2])} MB/分钟", ref(S, 2))]
    ctx.check(h, 2, "pass", f"{f} 2 小时内增长 {gib(grow)}、单向不回落，写入速率 {rate(rp[0][2])} → {rate(rp[-1][2])} MB/分钟：占用来自应用日志", e2)
    # 3 核对轮转开关
    c3 = await ctx.config("log.rotate.enabled")
    if not c3.ok:
        return tool_gap(ctx, h, 3, c3)
    rot = c3.data.get("value")
    e3 = ctx.ev_config(c3, ref(S, 3))
    ctx.check(h, 3, "pass" if rot is False else "fail", f"log.rotate.enabled = {rot}", [e3])
    if rot is not False:
        h.unverifiable.append("SOP-01 排查步骤 3：轮转开关为 true 时需看 log-rotate-job 状态（service status），现有只读工具不提供")
        return inconclusive(h, "轮转开关未关闭，需进一步核对轮转任务", "SOP-01 排查步骤 3：log.rotate.enabled 不是 false")
    if not hits:
        return inconclusive(h, "没有 No space left on device 原文，写满与写入失败对不上", "SOP-01 排查步骤 4：无报错原文")
    # 5 根因判定：三条同时成立
    ctx.check(h, 5, "pass", "第 2 步增长来源为应用日志、第 3 步轮转关闭、第 4 步有报错命中，三条同时成立", e2 + [e3] + e4)
    bad = [s for s in ctx.symptoms if s.code == "health_bad_status"]
    health = f"，{len(bad)} 个服务健康检查返回 500（{'、'.join(s.subject or '' for s in bad)}）" if bad else ""
    if bad:
        h.explains.add("health_bad_status")  # SOP-01 适用症状：服务表现 /health 返回 500
    h.status = "confirmed"
    h.root_cause = (f"应用日志轮转被关闭（log.rotate.enabled=false），{f} 持续增长（2 小时内增长 {gib(grow)}，写入速率 "
                    f"{rate(rp[0][2])}→{rate(rp[-1][2])} MB/分钟），写满磁盘数据卷 {vol or ''}（使用率 {num(last)}%，连续 5 分钟不低于 90%），"
                    f"服务写日志报 No space left on device{health}。判定为日志未轮转导致磁盘写满。")
    h.excluded.append(f"业务数据增长：占用来源是应用日志 {f}（SOP-01 排查步骤 2）")
    if not ctx.symptom("smart_failing"):
        h.excluded.append("磁盘硬件故障：node_list 未报 SMART 异常（SOP-01 适用症状·不适用）")
    cp = await ctx.logs("permission denied", 60)
    if cp.ok and not cp.data.get("lines"):
        ev_none(ctx, cp, "近 1 小时没有 permission denied", ref(S, None, "适用症状"))
        h.excluded.append("权限类故障：近 1 小时日志无 permission denied（SOP-01 适用症状·不适用）")
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"volume": vol, "file": f, "rotate_key": "log.rotate.enabled"}
    auto_fix(h, f"可自动修：按 SOP-01 处置命令，先快照 log.rotate.enabled，对 {f} 轮转归档释放空间，再恢复轮转开关；"
                f"回滚按 SOP-01 回滚方法逆序执行。执行中 log rotate 返回 target busy 须停止并转人工（SOP-01 风险提示）。")
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-07 配置被误改 ----------


async def pb_config_drift(ctx: Ctx, hint: str | None) -> Hyp:
    svc = pick(hint, ctx.subjects("health_bad_status"))
    h, S = new_hyp("config_drift", svc), "SOP-07"
    await ctx.sop(S)
    c0 = await ctx.metrics("http_status", 60, svc)
    if not c0.ok:
        return tool_gap(ctx, h, None, c0)
    pts = c0.points()
    code = pts[-1][2]
    e0 = ev_points(ctx, c0, [pts[-1]], f"{svc or '各服务汇总'} http_status 当前 {num(code)}", ref(S, None, "适用症状"))
    if code == 200:
        ctx.check(h, None, "fail", f"/health 当前返回 200", [e0], section="适用症状")
        return not_reproduced(h, f"配置导致的健康检查报错：{svc or '各服务'} /health 当前返回 200")
    if code == 0:
        ctx.check(h, None, "fail", "/health 无响应（不是 500），不属本篇", [e0], section="适用症状")
        return ruled_out(h, f"配置误改：{svc or '服务'} /health 是无响应而非 500，属 SOP-03 假死方向")
    ctx.check(h, None, "pass", f"/health 返回 {num(code)}", [e0], section="适用症状")
    # 3 校验配置：以服务自身的校验报错原文为准（config validate 不在只读工具内）
    cl = await ctx.logs("invalid", 60)
    hits = [(i, ln) for i, ln in own_lines(cl, svc) if re.search(r"invalid ([A-Za-z0-9_.\-]+)=(\S+)", ln["message"])]
    if not hits:
        cn = await ctx.logs("No space left on device", 60)
        if cn.ok and cn.data.get("lines"):
            e = ctx.ev_line(cn, len(cn.data["lines"]) - 1, ref(S, 3), "refutes")
            ctx.check(h, 3, "fail", "日志没有配置校验报错，500 与磁盘写满（No space left on device）同时出现", [e])
            return ruled_out(h, "配置误改：/health 500 伴随 No space left on device，由磁盘写满解释（SOP-01）")
        e = ev_none(ctx, cl, "近 1 小时没有 invalid 配置报错", ref(S, 3)) if cl.ok else ""
        ctx.check(h, 3, "unknown", "服务日志没有指明非法配置项", [e])
        h.unverifiable.append("SOP-07 排查步骤 1、3：config diff / config validate 不在只读工具内")
        return inconclusive(h, "找不到被改动的配置项", "SOP-07 排查步骤 1/3：没有 config diff 与 config validate 工具，日志也未指明非法配置项")
    i, ln = hits[-1]
    m = re.search(r"invalid ([A-Za-z0-9_.\-]+)=(\S+)", ln["message"])
    key, bad_val = m.group(1), m.group(2)
    svc = svc or svc_of_source(ln["source"])
    if svc is None:
        return inconclusive(h, "配置报错定位不到服务", "SOP-07 排查步骤 3：invalid 报错行看不出属于哪个服务")
    h.subject, h.key = svc, f"config_drift:{svc}"
    e3 = ctx.ev_line(cl, i, ref(S, 3))
    ctx.check(h, 3, "pass", f"服务日志报 invalid {key}={bad_val}：配置本身不合法（以服务的校验报错代替 config validate）", [e3])
    # 1 列出近期变更：读该项当前值
    full_key = f"{svc}.{key}"
    cc = await ctx.config(full_key)
    if not cc.ok:
        return tool_gap(ctx, h, 1, cc)
    value = cc.data.get("value")
    e1 = ctx.ev_config(cc, ref(S, 1))
    ctx.check(h, 1, "pass" if value is not None and str(value) == bad_val else "fail",
              f"{full_key} 当前值 {value}（config diff 不在只读工具内，变更前值与操作人取不到）", [e1])
    h.unverifiable.append("SOP-07 排查步骤 1：config diff（变更前值、操作人、变更时间）不在只读工具内")
    if value is None or str(value) != bad_val:
        return inconclusive(h, "配置当前值与报错不一致", f"SOP-07 排查步骤 1：{full_key} 当前值 {value} 与报错值 {bad_val} 不一致")
    # 2 核对变更原因：有无 config set 记录
    cr = await ctx.logs("config set", 120)
    rec = [(j, r) for j, r in (cr.lines() if cr.ok else []) if key in r["message"]]
    if rec:
        e2 = ctx.ev_line(cr, rec[-1][0], ref(S, 2))
        ctx.check(h, 2, "pass", "有对应的 config set 变更记录", [e2])
    else:
        e2 = ctx.ev(cr, [["data", "lines"]] if not cr.data.get("lines") else [["data", "truncated"]],
                    f"近 2 小时 config set 记录 {len(cr.data.get('lines', []))} 行，没有一行涉及 {key}", ref(S, 2), "supports") if cr.ok else ""
        ctx.check(h, 2, "fail", f"近 2 小时没有 {key} 的变更记录：视为未授权变更", [e2])
    # 4 比对设计值
    ctx.check(h, 4, "unknown", "没有设计文档/基线配置查询工具，无法比对设计值；第 3 步校验失败已满足第 5 步判定条件之一", [])
    h.unverifiable.append("SOP-07 排查步骤 4：设计值比对（无设计文档查询工具）")
    # 5 判定：校验失败，且与故障开始时间吻合
    ch = await ctx.metrics("http_status", 120, svc)
    onset = None
    if ch.ok:
        hp = ch.points()
        for (ia, ta, va), (ib, tb, vb) in zip(hp, hp[1:]):
            if va == 200 and vb >= 500:
                onset = (ib, tb, vb)
        if onset:
            e5 = ev_points(ctx, ch, [hp[hp.index(onset) - 1], onset], f"{svc} /health 于 {onset[1]} 由 200 变为 {num(onset[2])}", ref(S, 5))
        else:
            e5 = ev_points(ctx, ch, [hp[0], hp[-1]], f"{svc} /health 2 小时窗口内 {num(hp[0][2])} → {num(hp[-1][2])}", ref(S, 5))
    else:
        e5 = ""
    when = f"自 {onset[1]} 起" if onset else ""
    ctx.check(h, 5, "pass", f"配置校验失败成立；/health {when}返回 {num(code)}（变更时间取不到，按校验失败判定）", [e3, e5])
    h.status = "confirmed"
    record = (f"有变更记录：{rec[-1][1]['message']}。" if rec else
              "近 2 小时日志中没有该配置项的 config set 变更记录，属于未留记录的改动。")
    h.root_cause = (f"{svc} 的配置项 {key}（{full_key}）被误改为 {value}：服务报 invalid {key}={bad_val}，配置校验不通过，"
                    f"/health {when}返回 {num(code)}。{record}判定为配置被误改导致故障。")
    h.excluded.append("磁盘写满：日志无 No space left on device 与本服务 500 同时出现")
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    if rec:
        auto_fix(h, f"可自动修：按 SOP-07 处置命令把 {svc} 配置回滚到最近一次已知正常的快照并重载。")
        h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    else:
        handoff(h, "SOP-07 排查步骤 2：没有记录的改动视为未授权变更，转人工（SOP-14 回滚方法表 SOP-07 行：存在没有变更记录的改动）",
                [f"核对 {ctx.node_id} 上 {full_key} 的改动来源与操作人，确认是否为授权变更",
                 f"确认后由值班人员决定是否按 SOP-07 把 {svc} 配置回滚到最近一次已知正常的快照"],
                "转人工：改动没有变更记录，SOP-07 要求先人工核对操作来源；回滚本身属于 SOP-07 可执行动作，待人工确认后再走审批。")
    return h


# ---------- SOP-02 服务进程被终止 ----------


async def pb_proc_killed(ctx: Ctx, hint: str | None) -> Hyp:
    svc = pick(hint, ctx.subjects("service_not_running") + ctx.subjects("port_closed"))
    h, S = new_hyp("proc_killed", svc), "SOP-02"
    await ctx.sop(S)
    sym = ctx.symptom("service_not_running", svc) if svc else None
    # 1 确认进程确实退出
    c1 = await ctx.metrics("process_alive", 30, svc)
    if not c1.ok:
        return tool_gap(ctx, h, 1, c1)
    p1 = c1.points()
    e1 = [ev_points(ctx, c1, [p1[-1]], f"{svc or '各服务最小值'} process_alive 当前 {num(p1[-1][2])}", ref(S, 1))]
    if p1[-1][2] >= 1:
        ctx.check(h, 1, "fail", "进程存活", e1)
        return not_reproduced(h, f"服务进程退出：{svc or '各服务'} process_alive=1，进程在运行")
    e1 += [sym.evidence] if sym else []
    ctx.check(h, 1, "pass", f"{svc} 进程已退出" + (f"（node_list：{sym.detail}）" if sym else ""), e1)
    # 2 区分退出原因
    how = sym.fields.get("how", "") if sym else ""
    cl = await ctx.logs("terminated by signal", 120)
    sig_hits = [(i, ln) for i, ln in own_lines(cl, svc) if re.search(r"signal (SIG[A-Z]+)", ln["message"])]
    sig = None
    e2: list[str] = []
    if sig_hits:
        i, ln = sig_hits[-1]
        sig = re.search(r"signal (SIG[A-Z]+)", ln["message"]).group(1)
        svc = svc or (re.search(r"service (\S+) terminated", ln["message"]) or [None, None])[1]
        e2.append(ctx.ev_line(cl, i, ref(S, 2)))
    elif how.startswith("SIG"):
        sig = how
        e2.append(sym.evidence)
    code = re.search(r"退出码 (-?\d+)", how)
    if sig is None:
        if code:
            ctx.check(h, 2, "fail", f"退出码 {code.group(1)}：进程自身异常退出，不是被外部终止（SOP-02 第 2 步：查启动日志）", [sym.evidence])
            return ruled_out(h, f"进程被外部终止：{svc} 以退出码 {code.group(1)} 自行退出，非外部信号")
        ctx.check(h, 2, "unknown", "取不到退出原因（无信号日志、无退出码）", e2)
        h.unverifiable.append("SOP-02 排查步骤 2：service show --last-exit 不在只读工具内")
        return inconclusive(h, "退出原因不明", "SOP-02 排查步骤 2：取不到退出信号或退出码")
    co, cm = await ctx.logs("Out of memory", 120), await ctx.metrics("mem_used_pct", 30)
    oom = own_lines(co, None)
    mem = cm.points()[-1][2] if cm.ok else None
    e_oom = [ev_none(ctx, co, "近 2 小时没有 Out of memory", ref(S, 2)) if co.ok and not oom else ""]
    if cm.ok:
        e_oom.append(ev_points(ctx, cm, [cm.points()[-1]], f"节点 mem_used_pct 当前 {num(mem)}%", ref(S, 2), "refutes"))
    if oom or (mem is not None and mem >= 85):
        ctx.check(h, 2, "fail", f"外部信号 {sig}，但有内存告警或 OOM 记录：多为 OOM，转 SOP-05", e2 + e_oom)
        return ruled_out(h, f"进程被外部终止：{svc} 退出伴随内存告警/OOM，按 SOP-02 第 2 步转 SOP-05")
    ctx.check(h, 2, "pass", f"退出原因为外部信号 {sig}，无 OOM 迹象（节点内存 {num(mem)}%）", e2 + e_oom)
    if svc is None:
        return inconclusive(h, "有进程被信号终止，但定位不到服务名", "SOP-02 排查步骤 1：node_list 与日志都没指明退出的服务")
    # 3 排除人为停止
    cs = await ctx.logs("stop requested", 120)
    stops = own_lines(cs, svc)
    if stops:
        e3 = ctx.ev_line(cs, stops[-1][0], ref(S, 3))
        ctx.check(h, 3, "fail", "有停止记录：属于维护操作，不自动拉起", [e3])
        h.status = "confirmed"
        h.root_cause = f"{svc} 进程被人为停止（日志：{stops[-1][1]['message']}），属于维护操作。"
        h.refs.append((S, ["排查步骤"], "排查依据"))
        handoff(h, "SOP-02 排查步骤 3：有停止记录的属于维护操作，不自动拉起，转人工核对操作人",
                [f"核对 {ctx.node_id} 上 {svc} 的停止操作人与维护计划，确认是否需要恢复"])
        return h
    ctx.check(h, 3, "pass", "近 2 小时没有 stop requested 记录", [ev_none(ctx, cs, "近 2 小时没有 stop requested", ref(S, 3)) if cs.ok else ""])
    # 4 排除配置与端口问题
    cp = await ctx.config(f"service.{svc}.port")
    port = cp.data.get("value") if cp.ok else None
    e4 = [ctx.ev_config(cp, ref(S, 4))] if cp.ok else []
    ca = await ctx.logs("Address already in use", 120)
    clash = own_lines(ca, svc)
    if clash:
        e4.append(ctx.ev_line(ca, clash[-1][0], ref(S, 4), "refutes"))
        ctx.check(h, 4, "fail", "启动报端口被占用，转 SOP-06", e4)
        return ruled_out(h, f"进程被外部终止：{svc} 有 Address already in use，按 SOP-02 第 4 步转 SOP-06")
    e4.append(ev_none(ctx, ca, "近 2 小时没有 Address already in use", ref(S, 4)) if ca.ok else "")
    ctx.check(h, 4, "pass", f"配置端口 {port}，近 2 小时无端口占用报错", e4)
    h.unverifiable.append("SOP-02 排查步骤 4：net listeners（端口当前占用者）不在只读工具内，以日志无端口占用报错代替")
    # 5 排除反复崩溃：5 分钟内启动 3 次及以上
    cst = await ctx.logs("service started", 5)
    starts = [(i, ln) for i, ln in (cst.lines() if cst.ok else []) if ln["source"] == f"logs/{svc}.log"]
    e5 = ev_none(ctx, cst, "近 5 分钟没有 service started", ref(S, 5)) if cst.ok and not cst.data.get("lines") else (
        ctx.ev(cst, [["data", "lines"]], f"近 5 分钟 service started {len(starts)} 次", ref(S, 5)) if cst.ok else "")
    if len(starts) >= 3:
        ctx.check(h, 5, "fail", f"5 分钟内启动 {len(starts)} 次：崩溃循环", [e5])
        h.status = "confirmed"
        h.root_cause = f"{svc} 崩溃循环：5 分钟内启动 {len(starts)} 次。"
        handoff(h, "SOP-02 排查步骤 5：崩溃循环停止自动拉起，转人工（SOP-14）", [f"人工排查 {ctx.node_id} 上 {svc} 的启动失败原因"])
        return h
    ctx.check(h, 5, "pass", f"近 5 分钟启动 {len(starts)} 次，无崩溃循环", [e5])
    # 6 根因判定
    ctx.check(h, 6, "pass", "无停止记录、外部信号且无 OOM、端口与配置正常、无崩溃循环，四条同时成立", e2)
    h.status = "confirmed"
    line = sig_hits[-1][1]["message"] if sig_hits else f"node_list：{sym.detail}"
    h.root_cause = (f"{svc} 进程被终止：收到外部信号 {sig}（日志：{line}），服务停在 exited 状态、端口不可连；"
                    f"无人为停止记录、无 OOM 迹象（节点内存 {num(mem)}%）、端口配置正常（{port}）、5 分钟内无反复启动。判定为服务进程被终止。")
    h.excluded += ["人为停止：近 2 小时无 stop requested（SOP-02 排查步骤 3）", f"OOM：无 Out of memory，节点内存 {num(mem)}%（SOP-02 排查步骤 2）",
                   "端口冲突：无 Address already in use（SOP-02 排查步骤 4）", "崩溃循环：5 分钟内无反复启动（SOP-02 排查步骤 5）"]
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"service": svc, "port": port}
    auto_fix(h, f"可自动修：按 SOP-02 处置命令拉起 {svc}，再做只读健康检查；回滚为 graceful 停止。10 分钟内自动拉起超过 2 次须转人工（SOP-02 风险提示）。")
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-06 配置端口改错导致端口冲突 ----------


async def pb_port_conflict(ctx: Ctx, hint: str | None) -> Hyp:
    svc = pick(hint, ctx.subjects("service_not_running") + ctx.subjects("port_closed"))
    h, S = new_hyp("port_conflict", svc), "SOP-06"
    doc = await ctx.sop(S)
    ca = await ctx.logs("Address already in use", 120)
    if not ca.ok:
        return tool_gap(ctx, h, 1, ca)
    hits = own_lines(ca, svc)
    if not hits:
        e = ev_none(ctx, ca, "近 2 小时没有 Address already in use", ref(S, None, "适用症状"))
        ctx.check(h, None, "fail", "没有端口占用报错", [e], section="适用症状")
        if svc:
            return ruled_out(h, f"端口冲突：{svc} 近 2 小时无 Address already in use（SOP-06 适用症状）")
        return not_reproduced(h, "端口冲突：近 2 小时无 Address already in use")
    i, ln = hits[-1]
    m = re.search(r":(\d+): Address already in use(?: \(held by ([^)]+)\))?", ln["message"])
    used_port, occ = (int(m.group(1)), m.group(2)) if m else (None, None)
    svc = svc or svc_of_source(ln["source"])
    if svc is None:
        return inconclusive(h, "端口占用报错定位不到服务", "SOP-06 排查步骤 1：报错行既不属于告警服务，也看不出来源服务")
    h.subject, h.key = svc, f"port_conflict:{svc}"
    e_log = ctx.ev_line(ca, i, ref(S, 1))
    # 1 确认端口被谁占用
    ctx.check(h, 1, "pass" if occ else "unknown", f"{svc} 绑定 {used_port} 报 Address already in use，占用者 {occ}（日志原文）", [e_log])
    h.unverifiable.append("SOP-06 排查步骤 1：net listeners（占用进程 pid）不在只读工具内，占用者取自启动报错原文")
    if not occ or used_port is None:
        return inconclusive(h, "端口占用者未知", "SOP-06 排查步骤 1：报错原文没有写占用者，net listeners 不在只读工具内")
    # 2 核对配置端口与设计值（设计值取 SOP-06 适用症状里的登记端口）
    cp = await ctx.config(f"service.{svc}.port")
    if not cp.ok:
        return tool_gap(ctx, h, 2, cp)
    cfg = cp.data.get("value")
    e2 = [ctx.ev_config(cp, ref(S, 2))]
    design = None
    if doc:
        md = re.search(rf"{re.escape(svc)} 监听 (\d+)", doc.sections.get("适用症状", ""))
        if md:
            design = int(md.group(1))
            e2.append(ctx.ev(doc.call, [["data", "content"]], f"SOP-06 适用症状：{md.group(0)}（设计端口）", ref(S, 2), "context",
                             contains={0: md.group(0)}))
    cr = await ctx.logs(f"config set service.{svc}.port", 1440)
    rec = cr.lines() if cr.ok else []
    if rec:
        e2.append(ctx.ev_line(cr, rec[-1][0], ref(S, 4)))
        mw = re.search(r"\(was (\d+)\)", rec[-1][1]["message"])
        design = design or (int(mw.group(1)) if mw else None)
    if design is None:
        ctx.check(h, 2, "unknown", f"配置端口 {cfg}，取不到设计值", e2)
        return inconclusive(h, "设计端口未知", "SOP-06 排查步骤 2：设计端口取不到（SOP 未登记、无变更记录）")
    ctx.check(h, 2, "pass" if cfg != design else "fail", f"配置端口 {cfg}，设计值 {design}", e2)
    # 3 判断占用者身份：本节点登记的服务（有 service.<名>.port 配置且等于被占端口）
    registered = False
    e3: list[str] = [e_log]
    if occ:
        co = await ctx.config(f"service.{occ}.port")
        if co.ok:
            e3.append(ctx.ev_config(co, ref(S, 3)))
            registered = co.data.get("value") == used_port
    ctx.check(h, 3, "pass" if registered else "fail",
              f"占用者 {occ} {'是本节点登记服务，端口 ' + str(used_port) + ' 与其登记端口一致：端口分配冲突' if registered else '不是本节点登记服务：外部占用'}", e3)
    # 4 核对变更记录
    ctx.check(h, 4, "pass" if rec else "fail", f"变更记录：{rec[-1][1]['message']}" if rec else "近 24 小时没有该端口的 config set 记录",
              [e2[-1]] if rec else [ev_none(ctx, cr, "近 24 小时没有端口变更记录", ref(S, 4)) if cr.ok else ""])
    # 5 根因判定
    if cfg == design:
        return inconclusive(h, "配置端口与设计值一致，端口冲突不是配置改错引起", "SOP-06 排查步骤 2：配置端口与设计值一致")
    h.status = "confirmed"
    how = (ctx.symptom("service_not_running", svc).fields.get("how", "") if ctx.symptom("service_not_running", svc) else "")
    exit_txt = f"（{how}）" if how else ""
    if registered:
        ctx.check(h, 5, "pass", f"配置端口与设计值不一致，且占用者 {occ} 不是 {svc} 自身", [e2[0], e_log])
        h.root_cause = (f"{svc} 的监听端口配置被改为 {cfg}（设计值 {design}），与已登记服务 {occ} 占用的 {used_port} 端口冲突，"
                        f"{svc} 启动报 Address already in use 后退出{exit_txt}。" + (f"变更记录：{rec[-1][1]['message']}。" if rec else "")
                        + "判定为配置改错导致的端口冲突。")
        h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
        h.facts = {"service": svc, "port_key": f"service.{svc}.port", "current_port": cfg, "design_port": design, "occupant": occ}
        auto_fix(h, f"可自动修：按 SOP-06 处置命令把 service.{svc}.port 恢复为设计值 {design} 后重启 {svc}；回滚按 SOP-06 回滚方法。")
        h.preconditions.append(f"设计端口 {design} 当前空闲：net listeners 不在只读工具内，执行前须核验；若被另一登记服务占用须转人工（SOP-14 回滚方法表 SOP-06 行）")
        h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    else:
        ctx.check(h, 5, "fail", f"占用者 {occ} 不是登记服务", e3)
        h.root_cause = f"{svc} 的端口 {used_port} 被未登记进程 {occ} 占用，{svc} 启动报 Address already in use 后退出{exit_txt}。"
        h.refs.append((S, ["排查步骤"], "排查依据"))
        handoff(h, "SOP-06 排查步骤 5：占用者为未登记进程时不自动处理，转人工", [f"人工确认 {ctx.node_id} 上占用 {used_port} 的进程 {occ} 的来源"])
    h.excluded.append(f"进程被外部终止：{svc} 是启动时绑定端口失败退出，不是被信号终止")
    return h


# ---------- SOP-03 线程池阻塞导致假死 ----------

# 阻塞点指向外部依赖的字样（SOP-03 排查步骤 6：数据库连接、第三方接口等）
EXTERNAL_HINT = re.compile(r"(?i)(\bdb\b|database|jdbc|sql|connection|conn\b|tcp|https?://|upstream|third[- ]?party|remote|:\d{2,5}\b)")


async def pb_pool_block(ctx: Ctx, hint: str | None) -> Hyp:
    svc = pick(hint, ctx.subjects("health_no_response") + ctx.subjects("pool_saturated") + ctx.subjects("health_slow"))
    h, S = new_hyp("pool_block", svc), "SOP-03"
    await ctx.sop(S)
    # 2（先看）探针无响应：症状闸门
    c2 = await ctx.metrics("http_status", 30, svc)
    if not c2.ok:
        return tool_gap(ctx, h, 2, c2)
    p2 = c2.points()
    code = p2[-1][2]
    e2 = [ev_points(ctx, c2, [p2[-1]], f"{svc or '各服务汇总'} http_status 当前 {num(code)}（0 = 无响应）", ref(S, 2))]
    if code == 200:
        ctx.check(h, 2, "fail", "/health 返回 200", e2)
        return not_reproduced(h, f"进程假死：{svc or '各服务'} /health 当前返回 200")
    if code != 0:
        ctx.check(h, 2, "fail", f"/health 返回 {num(code)}，不是超时无响应", e2)
        return ruled_out(h, f"进程假死：{svc} /health 返回 {num(code)} 而非无响应")
    if svc is None:
        return inconclusive(h, "有服务无响应，但定位不到服务名", "SOP-03：node_list 未给出无响应的服务")
    # 1 确认进程在运行
    c1 = await ctx.metrics("process_alive", 30, svc)
    if not c1.ok:
        return tool_gap(ctx, h, 1, c1)
    alive = c1.points()[-1][2]
    e1 = ev_points(ctx, c1, [c1.points()[-1]], f"{svc} process_alive 当前 {num(alive)}", ref(S, 1))
    if alive < 1:
        ctx.check(h, 1, "fail", "进程已退出，属 SOP-02", [e1])
        return ruled_out(h, f"进程假死：{svc} 进程已退出（SOP-03 不适用，走 SOP-02）")
    ctx.check(h, 1, "pass", f"{svc} 进程在运行", [e1])
    sym = ctx.symptom("health_no_response", svc)
    ctx.check(h, 2, "pass", "/health 无响应（超时）" + (f"；node_list：{sym.detail}" if sym else ""), e2 + ([sym.evidence] if sym else []))
    # 3 排除 CPU 飙高
    c3 = await ctx.metrics("cpu_pct", 10, svc)
    if not c3.ok:
        return tool_gap(ctx, h, 3, c3)
    p3 = c3.points()
    cmax = max(v for _, _, v in p3)
    e3 = ev_points(ctx, c3, [max(p3, key=lambda p: p[2]), p3[-1]], f"{svc} cpu_pct 近 10 分钟最高 {num(cmax)}%，当前 {num(p3[-1][2])}%", ref(S, 3))
    if cmax >= 80:
        ctx.check(h, 3, "fail", f"CPU 最高 {num(cmax)}%，属 SOP-04", [e3])
        return ruled_out(h, f"进程假死：{svc} CPU 持续高位，按 SOP-03 第 3 步属 SOP-04")
    ctx.check(h, 3, "pass", f"CPU 最高 {num(cmax)}%，不是 CPU 飙高导致的慢", [e3])
    # 4 查线程池：worker_busy 连续 5 分钟等于 pool.size
    c4, cs = await ctx.metrics("worker_busy", 10, svc), await ctx.config(f"service.{svc}.pool.size")
    if not (c4.ok and cs.ok):
        return tool_gap(ctx, h, 4, c4 if not c4.ok else cs)
    size = cs.data.get("value")
    rec4 = recent(c4.points(), 5)
    full = isinstance(size, (int, float)) and all(v >= size for _, _, v in rec4)
    e4 = [ev_points(ctx, c4, rec4, f"{svc} worker_busy 最近 5 分钟：{'、'.join(num(v) for _, _, v in rec4)}", ref(S, 4)), ctx.ev_config(cs, ref(S, 4))]
    ctx.check(h, 4, "pass" if full else "fail", f"worker_busy {'连续 5 分钟等于' if full else '未持续达到'} pool.size={size}", e4)
    # 5 查阻塞记录
    c5 = await ctx.logs("worker blocked", 15)
    blocked = own_lines(c5, svc)
    e5 = [ctx.ev_line(c5, i, ref(S, 5)) for i, _ in blocked[-2:]] or ([ev_none(ctx, c5, "近 15 分钟没有 worker blocked", ref(S, 5))] if c5.ok else [])
    ctx.check(h, 5, "pass" if blocked else "fail", f"近 15 分钟 worker blocked 命中 {len(blocked)} 行", e5)
    if not (full and blocked):
        return inconclusive(h, "线程池占满或阻塞记录不成立", "SOP-03 排查步骤 4/5：" + ("线程池未持续占满" if not full else "没有 worker blocked 记录"))
    target_m = re.search(r"waiting on (.+)$", blocked[-1][1]["message"])
    target = target_m.group(1).strip() if target_m else "（日志未写明）"
    # 6 排除外部依赖
    external = bool(target_m and EXTERNAL_HINT.search(target))
    ctx.check(h, 6, "fail" if external else "pass", f"阻塞点：{target}，{'指向外部依赖' if external else '在应用内部，不指向外部依赖'}", e5[-1:])
    h.status = "confirmed"
    busy = rec4[-1][2]
    if external:
        h.root_cause = f"{svc} 线程池占满、/health 无响应，工作线程阻塞在外部依赖调用 {target} 上。"
        h.refs.append((S, ["排查步骤"], "排查依据"))
        handoff(h, "SOP-03 排查步骤 6：阻塞调用指向外部依赖，按依赖宕机处理并转人工", [f"人工确认 {svc} 依赖的 {target} 是否可用"])
        return h
    # 7 根因判定（CPU 低于 20%）
    low_cpu = cmax < 20
    ctx.check(h, 7, "pass" if low_cpu else "fail", f"进程 running、探针超时、CPU {num(cmax)}%{'低于' if low_cpu else '不低于'} 20%、线程池占满、阻塞不指向外部依赖",
              [e1] + e2 + [e3] + e4 + e5)
    if not low_cpu:
        h.status = "inconclusive"
        return inconclusive(h, "CPU 不低于 20%，SOP-03 第 7 步条件不全", "SOP-03 排查步骤 7：CPU 不低于 20%")
    h.root_cause = (f"{svc} 进程仍在运行，但工作线程阻塞（日志：{blocked[-1][1]['message']}），线程池占满（worker_busy={num(busy)} = pool.size={size}，"
                    f"持续 5 分钟以上），/health 无响应；CPU {num(cmax)}% 低于 20%，阻塞点 {target} 在应用内部、不指向外部依赖。判定为线程池阻塞导致假死。")
    h.excluded += [f"CPU 飙高：{svc} CPU 最高 {num(cmax)}%（SOP-03 排查步骤 3）", "进程退出：进程仍在运行（SOP-03 排查步骤 1）",
                   f"外部依赖阻塞：阻塞点 {target} 在应用内部（SOP-03 排查步骤 6）"]
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"service": svc, "pool_size": size}
    auto_fix(h, f"可自动修：按 SOP-03 处置命令，先快照 service.{svc}.pool.size，再对 {svc} 做 pool-reset 重建线程池并做只读健康检查；回滚为恢复线程池大小。"
                "pool-reset 超过 30 秒未返回须停止并转人工（SOP-03 风险提示）。")
    cb = await ctx.logs("bulk import", 30)
    if cb.ok:
        bulk = own_lines(cb, svc)
        if bulk:
            ctx.ev_line(cb, bulk[-1][0], ref(S, None, "风险提示"), "context")
            h.preconditions.append(f"近 30 分钟有批量导入记录：pool-reset 前须人工确认（SOP-03 风险提示）")
        else:
            ev_none(ctx, cb, "近 30 分钟没有 bulk import（SOP-03 风险提示的执行前检查）", ref(S, None, "风险提示"))
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-05 内存泄漏 ----------


async def pb_mem_leak(ctx: Ctx, hint: str | None) -> Hyp:
    h, S = new_hyp("mem_leak", None), "SOP-05"
    await ctx.sop(S)
    cm = await ctx.metrics("mem_used_pct", 30)
    if not cm.ok:
        return tool_gap(ctx, h, None, cm)
    pm = cm.points()
    mem = pm[-1][2]
    e0 = ev_points(ctx, cm, [pm[0], pm[-1]], f"节点 mem_used_pct 30 分钟内 {num(pm[0][2])}% → {num(mem)}%", ref(S, None, "适用症状"))
    if mem < 85:
        ctx.check(h, None, "fail", f"节点内存 {num(mem)}%，低于 85% 告警线", [e0], section="适用症状")
        return not_reproduced(h, f"内存泄漏：节点内存使用率 {num(mem)}%，低于 85% 告警线")
    ctx.check(h, None, "pass", f"节点内存 {num(mem)}%，不低于 85% 告警线", [e0], section="适用症状")
    # 2 找占用最高的进程：proc list 不在只读工具内，按日志里的内存告警定位候选进程
    cands: list[tuple[str, Call, int]] = []
    for kw in ("memory usage high", "allocation failed", "Out of memory"):
        c = await ctx.logs(kw, 120)
        for i, ln in (c.lines() if c.ok else []):
            s = svc_of_source(ln["source"])
            if s and s not in [x[0] for x in cands]:
                cands.append((s, c, i))
    if not cands:
        ctx.check(h, 2, "unknown", "proc list 不在只读工具内，日志里也没有内存告警行可定位进程", [])
        h.unverifiable.append("SOP-05 排查步骤 2：proc list 不在只读工具内")
        return inconclusive(h, "定位不到内存增长的进程", "SOP-05 排查步骤 2：无法确定占用最高的进程")
    # 1 确认持续增长：2 小时单向上升、斜率不低于 50 MB/小时
    best = None
    for s, c, i in cands:
        cr = await ctx.metrics("mem_rss_mb", 120, s)
        if not cr.ok:
            continue
        pr = cr.points()
        hours = max(minutes_between(pr[0][1], pr[-1][1]) / 60, 1e-6)
        slope = (pr[-1][2] - pr[0][2]) / hours
        mono = all(b >= a * 0.99 for (_, _, a), (_, _, b) in zip(pr, pr[1:]))
        if best is None or slope > best[1]:
            best = (s, slope, mono, cr, pr, c, i)
    if best is None:
        return inconclusive(h, "候选进程取不到 mem_rss_mb", "SOP-05 排查步骤 1：mem_rss_mb 查询失败")
    svc, slope, mono, cr, pr, cl, li = best
    h.subject, h.key = svc, f"mem_leak:{svc}"
    e_log = ctx.ev_line(cl, li, ref(S, 2))
    e1 = ev_points(ctx, cr, [pr[0], pr[len(pr) // 2], pr[-1]], f"{svc} mem_rss_mb 2 小时内 {num(pr[0][2])} → {num(pr[len(pr) // 2][2])} → {num(pr[-1][2])} MB", ref(S, 1))
    grow = slope >= 50 and mono
    ctx.check(h, 1, "pass" if grow else "fail", f"{svc} 内存约 {slope:.0f} MB/小时，{'单向上升无回落' if mono else '有回落'}（阈值 50 MB/小时）", [e1])
    ctx.check(h, 2, "unknown", f"proc list 不在只读工具内；按日志内存告警定位到 {svc}", [e_log])
    h.unverifiable.append("SOP-05 排查步骤 2：proc list（按内存排序的进程表）不在只读工具内，按日志内存告警定位进程")
    if not grow:
        return inconclusive(h, "内存没有持续增长，按 SOP-05 属正常高占用", "SOP-05 排查步骤 1：斜率不足 50 MB/小时或有回落")
    # 3 查 OOM 记录
    co = await ctx.logs("Out of memory", 1440)
    ooms = own_lines(co, svc)
    e3 = ctx.ev_line(co, ooms[-1][0], ref(S, 3)) if ooms else (ev_none(ctx, co, "近 24 小时没有 Out of memory", ref(S, 3)) if co.ok else "")
    ctx.check(h, 3, "pass", f"近 24 小时 Out of memory {len(ooms)} 次" + ("（已发生 OOM，需同走 SOP-02）" if ooms else "（尚未发生 OOM 杀进程）"), [e3])
    # 4 查限额配置
    cc = await ctx.config(f"service.{svc}.mem_limit_mb")
    if not cc.ok:
        return tool_gap(ctx, h, 4, cc)
    limit = cc.data.get("value")
    unset = limit in (None, "", "unset", 0)
    e4 = ctx.ev_config(cc, ref(S, 4))
    ctx.check(h, 4, "pass" if unset else "fail", f"service.{svc}.mem_limit_mb = {limit}" + ("，没有限额" if unset else ""), [e4])
    if not unset:
        return inconclusive(h, "已设内存限额，需人工判断限额是否触发频繁", "SOP-05 排查步骤 4：限额已设置（SOP-14：限额触发频繁转人工）")
    # 5 根因判定
    ctx.check(h, 5, "pass", "增长斜率不低于 50 MB/小时、无回落、限额未设置，三条同时成立", [e1, e4])
    h.status = "confirmed"
    h.root_cause = (f"{svc} 内存持续增长：mem_rss_mb 2 小时内 {num(pr[0][2])} → {num(pr[-1][2])} MB（约 {slope:.0f} MB/小时，无回落）；"
                    f"内存限额 service.{svc}.mem_limit_mb 未设置（{limit}），进程可无限制占用宿主内存（节点内存使用率 {num(mem)}%），"
                    f"日志出现「{cl.data['lines'][li]['message']}」。判定为应用内存泄漏且未设内存限额。")
    h.excluded.append("正常高占用：内存单向上升、无平台期（SOP-05 排查步骤 1）")
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"service": svc, "current_limit": limit}
    auto_fix(h, f"可自动修（止血）：按 SOP-05 处置命令为 {svc} 设置内存限额，执行前快照 service.{svc}.mem_limit_mb；回滚为取消限额。"
                "泄漏代码本身的修复不在自动处置范围，需研发跟进。")
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-11 证书过期 ----------


async def pb_cert(ctx: Ctx, hint: str | None) -> Hyp:
    svc = pick(hint, ctx.subjects("cert_expired"))
    h, S = new_hyp("cert_expired", svc), "SOP-11"
    await ctx.sop(S)
    sym = ctx.symptom("cert_expired", svc) if svc else None
    # 1 确认证书已过期：days_left ≤ 0
    cl = await ctx.logs("cert check service=", 1440)
    if not cl.ok:
        return tool_gap(ctx, h, 1, cl)
    checks = [(i, ln) for i, ln in cl.lines() if (svc is None or f"service={svc} " in ln["message"] + " ")
              and re.search(r"days_left=(-?\d+)", ln["message"])]
    days = None
    e1: list[str] = [sym.evidence] if sym else []
    if sym:  # 以探针此刻的结论为准；cert check 日志可能是更早一次检查
        days = int(sym.fields["days"])
    if checks:
        i, ln = checks[-1]
        log_days = int(re.search(r"days_left=(-?\d+)", ln["message"]).group(1))
        svc = svc or (re.search(r"service=(\S+)", ln["message"]) or [None, None])[1]
        if days is None or log_days <= 0:
            e1.append(ctx.ev_line(cl, i, ref(S, 1)))
        days = log_days if days is None else days
    if days is None or days > 0:
        ctx.check(h, 1, "fail", f"证书 days_left={days}" if days is not None else "没有证书过期记录", e1 or [ev_none(ctx, cl, "近 24 小时没有 cert check 记录", ref(S, 1))])
        return not_reproduced(h, f"证书过期：{svc or '各证书'} days_left={days}，未过期" if days is not None else "证书过期：没有证书过期记录")
    h.subject, h.key = svc, f"cert_expired:{svc}"
    ctx.check(h, 1, "pass", f"{svc} 证书 days_left={days}（≤ 0）", e1)
    # 2–4 加载指纹、证书库替换证书、cert verify：只读工具不提供
    ctx.check(h, 2, "unknown", "已加载证书指纹（cert show --loaded）不在只读工具内", [])
    ctx.check(h, 3, "unknown", "证书库替换证书（cert store list）不在只读工具内", [])
    ctx.check(h, 4, "unknown", "替换证书校验（cert verify）不在只读工具内", [])
    h.unverifiable.append("SOP-11 排查步骤 2：已加载证书指纹（cert show --loaded）")
    # 5 查错误原文
    ce = await ctx.logs("certificate has expired", 60)
    errs = own_lines(ce, svc)
    if not errs:
        ctx.check(h, 5, "fail", "近 1 小时没有 certificate has expired", [ev_none(ctx, ce, "近 1 小时没有 certificate has expired", ref(S, 5)) if ce.ok else ""])
        return inconclusive(h, "证书已过期但没有握手失败原文，SOP-11 第 5 步不成立", "SOP-11 排查步骤 5：无 certificate has expired 原文")
    e5 = [ctx.ev_line(ce, i, ref(S, 5)) for i, _ in errs[-2:]]
    ctx.check(h, 5, "pass", f"近 1 小时 certificate has expired 命中 {len(errs)} 行", e5)
    na = re.search(r"not_after=(\S+)", errs[-1][1]["message"])
    # 6 根因判定
    ctx.check(h, 6, "pass", "第 1 步 days_left≤0、第 5 步有命中：证书过期成立；第 3、4 步（可用替换证书）待处置前核验", e1 + e5)
    h.status = "confirmed"
    h.root_cause = (f"{svc} 的 HTTPS 证书已过期（days_left={days}" + (f"，not_after={na.group(1)}" if na else "") +
                    f"），客户端 TLS 握手失败（日志：{errs[-1][1]['message']}）。判定为证书过期。")
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"service": svc}
    auto_fix(h, f"可自动修（有前提）：按 SOP-11 处置命令，先快照 {svc} 证书，再从证书库安装 status=valid 的替换证书并重载 {svc}；回滚为装回快照证书。")
    h.preconditions.append("SOP-11 排查步骤 3、4：证书库须有 status=valid、not_after 晚于 90 天的替换证书并通过 cert verify；"
                           "只读工具查不到证书库，须在方案阶段核验，无可用替换证书则按 SOP-11 转 SOP-14")
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-13 日志目录权限被改，轮转失效 ----------


async def pb_log_perm(ctx: Ctx, hint: str | None) -> Hyp:
    files = ctx.subjects("log_rotate_failed")
    h, S = new_hyp("log_perm", "logs/"), "SOP-13"
    await ctx.sop(S)
    # 3 查看轮转的真实结果
    cr = await ctx.logs("log rotate failed", 60)
    if not cr.ok:
        return tool_gap(ctx, h, 3, cr)
    results: dict[str, tuple[str, str]] = {}  # 文件 → (结果, 证据)
    for s in ctx.symptoms:
        if s.code == "log_rotate_failed" and s.subject:
            results[s.subject] = (s.fields.get("result", ""), s.evidence)
    for i, ln in cr.lines():
        m = re.search(r"log rotate failed file=(\S+) error=(.+)$", ln["message"])
        if m and m.group(1) not in results:
            results[m.group(1)] = (m.group(2).strip(), "")
    if not results:
        ctx.check(h, 3, "fail", "没有轮转失败记录", [ev_none(ctx, cr, "近 1 小时没有 log rotate failed", ref(S, 3))])
        return not_reproduced(h, "日志轮转失效：近 1 小时没有轮转失败记录，node_list 也未报")
    perm = [f for f, (r, _) in results.items() if "permission denied" in r]
    e3 = [ev for _, (_, ev) in results.items() if ev][:3]
    rl = [i for i, ln in cr.lines() if "permission denied" in ln["message"]]
    if rl:
        e3.append(ctx.ev_line(cr, rl[-1], ref(S, 3)))
    if not perm:
        other = next(iter(results.values()))[0]
        ctx.check(h, 3, "fail", f"轮转结果为 {other}，不是 permission denied", e3)
        if "target busy" in other:
            h.status = "confirmed"
            h.root_cause = f"日志轮转返回 target busy：应用仍持有日志文件句柄（{', '.join(results)}）。"
            handoff(h, "SOP-13 排查步骤 3：target busy 属于句柄占用，按 SOP-01 的规定转人工", [f"人工确认 {ctx.node_id} 上持有日志句柄的进程"])
            return h
        return inconclusive(h, f"轮转失败原因 {other} 不在本篇分支内", "SOP-13 排查步骤 3：轮转失败原因不是 permission denied / target busy")
    ctx.check(h, 3, "pass", f"{len(perm)} 个日志文件最近一次轮转结果为 permission denied：{'、'.join(perm)}", e3)
    # 4 核对日志目录权限：属主应与服务运行账号一致
    cd, co, cg, cmode = (await ctx.config("log.dir"), await ctx.config("fs.logs.owner"),
                         await ctx.config("fs.logs.group"), await ctx.config("fs.logs.mode"))
    owner = co.data.get("value") if co.ok else None
    group = cg.data.get("value") if cg.ok else None
    mode = cmode.data.get("value") if cmode.ok else None
    logdir = cd.data.get("value") if cd.ok else None
    logdir = logdir or "（日志目录名取不到）"
    cp = await ctx.logs("permission denied (dir owner", 120)
    runs = [(i, ln, re.search(r"permission denied \(dir owner=(\S+) run_as=([^)\s]+)\)", ln["message"])) for i, ln in (cp.lines() if cp.ok else [])]
    runs = [r for r in runs if r[2]]
    run_as = runs[-1][2].group(2) if runs else None
    e4 = [x for x in (ctx.ev_config(cd, ref(S, 4)) if cd.ok else "", ctx.ev_config(co, ref(S, 4)) if co.ok else "",
                      ctx.ev_config(cg, ref(S, 4), "context") if cg.ok else "", ctx.ev_config(cmode, ref(S, 4), "context") if cmode.ok else "") if x]
    if runs:
        e4.append(ctx.ev_line(cp, runs[-1][0], ref(S, 4)))
    mismatch = bool(owner and run_as and owner != run_as)
    ctx.check(h, 4, "pass" if mismatch else ("fail" if owner and run_as else "unknown"),
              f"日志目录 {logdir} 属主 {owner}、属组 {group}、权限 {mode}；写日志的进程运行账号 {run_as}" + ("，属主与运行账号不符" if mismatch else ""), e4)
    h.unverifiable.append("SOP-13 排查步骤 4：fs stat 不在只读工具内，属主取自 fs.logs.owner 配置项与 permission denied 报错原文")
    if not mismatch:
        return inconclusive(h, "属主与运行账号是否不符取不到", "SOP-13 排查步骤 4：取不到目录属主或进程运行账号")
    # 1 日志确实暴涨（背景，不是权限分支的判定条件）：取轮转失败的文件里增长最多的一个
    best = None
    for f in perm[:_MAX_FILES]:
        cb, crt = await ctx.metrics("log_bytes", 120, f), await ctx.metrics("log_rate_mb_per_min", 120, f)
        if cb.ok and crt.ok:
            bp, rp = cb.points(), crt.points()
            if best is None or bp[-1][2] - bp[0][2] > best[1]:
                best = (f, bp[-1][2] - bp[0][2], cb, bp, crt, rp)
    growth = ""
    if best:
        f0, _, cb, bp, crt, rp = best
        ratio = rp[-1][2] / rp[0][2] if rp[0][2] else float("inf")
        e1 = [ev_points(ctx, cb, [bp[0], bp[-1]], f"{f0} log_bytes 2 小时内 {gib(bp[0][2])} → {gib(bp[-1][2])}", ref(S, 1), "context"),
              ev_points(ctx, crt, [rp[0], rp[-1]], f"{f0} 写入速率 {rate(rp[0][2])} → {rate(rp[-1][2])} MB/分钟", ref(S, 1), "context")]
        ctx.check(h, 1, "pass" if ratio >= 5 else "fail",
                  f"{f0} 写入速率约为 2 小时前的 {ratio:.1f} 倍（SOP-13 口径为 7 天同时段中位数的 5 倍；工具窗口上限 24 小时，以窗口起点代替）", e1)
        if bp[-1][2] > bp[0][2]:
            growth = f"，日志持续增长（{f0} 2 小时内 {gib(bp[0][2])} → {gib(bp[-1][2])}，写入速率 {rate(rp[0][2])} → {rate(rp[-1][2])} MB/分钟）"
        h.unverifiable.append("SOP-13 排查步骤 1：7 天同时段中位数（logs/metrics 窗口上限 24 小时）")
    # 2 查看日志级别：调试级别遗留是另一分支（两者可同时存在），这里只记录是否成立
    cl = await ctx.config("log.level")
    level = cl.data.get("value") if cl.ok else None
    if cl.ok:
        debug = level in ("debug", "trace")
        ctx.check(h, 2, "pass" if debug else "fail", f"log.level = {level}" + ("：调试级别遗留分支也成立，需按 SOP-13 第 5 步另行核对" if debug else ""),
                  [ctx.ev_config(cl, ref(S, 2), "supports" if debug else "refutes")])
        if not debug:
            h.excluded.append(f"调试级别遗留导致暴涨：log.level={level}（SOP-13 排查步骤 2）")
    # 6 根因判定：第 3 步 permission denied 且第 4 步权限不符
    ctx.check(h, 6, "pass", "第 3 步 permission denied 且第 4 步属主与运行账号不符：目录权限被改，导致轮转失效", e3 + e4)
    h.status = "confirmed"
    h.root_cause = (f"日志目录 {logdir} 的属主被改为 {owner}（写日志的进程运行账号为 {run_as}，属组仍为 {group}），"
                    f"进程无法写入与切分日志，{len(perm)} 个日志文件轮转返回 permission denied{growth}。判定为日志目录权限被改导致轮转失效。")
    h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
    h.facts = {"dir": logdir, "owner": owner, "group": group, "run_as": run_as, "files": perm}
    auto_fix(h, f"可自动修：按 SOP-13 处置命令把 {logdir} 属主恢复为运行账号 {run_as}（只改目录本身，不递归、不删日志），再执行一次轮转；回滚按 SOP-13 回滚方法。")
    h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
    return h


# ---------- SOP-14 磁盘硬件报错（SMART） ----------


async def pb_disk_hw(ctx: Ctx, hint: str | None) -> Hyp:
    vol = pick(hint, ctx.subjects("smart_failing"))
    h = new_hyp("disk_hw", vol)
    await ctx.sop("SOP-14")
    await ctx.sop("SOP-01")
    sym = ctx.symptom("smart_failing", vol) if vol else None
    cs = await ctx.logs("smartd", 120)
    if not cs.ok:
        return tool_gap(ctx, h, None, cs)
    own = [(i, ln) for i, ln in cs.lines() if vol is None or f"/dev/{vol} " in ln["message"] + " "]
    raws = [(i, int(m.group(1))) for i, ln in own for m in [re.search(r"Reallocated_Sector_Ct raw=(\d+)", ln["message"])] if m]
    failing = [(i, ln) for i, ln in own if "FAILING" in ln["message"]]
    if not sym and not failing:
        ctx.check(h, None, "fail", "没有 SMART 异常", [ev_none(ctx, cs, "近 2 小时没有 smartd 记录", ref("SOP-14", None, "适用症状")) if not cs.data.get("lines") else ""],
                  sop="SOP-14", section="适用症状")
        return not_reproduced(h, "磁盘硬件报错：node_list 未报 SMART 异常，近 2 小时无 SMART FAILING 记录")
    if vol is None and failing:
        vm = re.search(r"/dev/(\S+)", failing[-1][1]["message"])
        vol = vm.group(1) if vm else None
        h.subject, h.key = vol, f"disk_hw:{vol}"
    e = [sym.evidence] if sym else []
    e += [ctx.ev_line(cs, i, ref("SOP-14", None, "适用症状")) for i, _ in raws[:1] + raws[-1:]]
    e += [ctx.ev_line(cs, i, ref("SOP-14", None, "适用症状")) for i, _ in failing[-1:]]
    cio = await ctx.logs("medium error", 60)
    io = [(i, ln) for i, ln in own_lines(cio, None) if vol is None or f"dev {vol} " in ln["message"] + " " or f"/dev/{vol} " in ln["message"] + " "]
    if io:
        e.append(ctx.ev_line(cio, io[-1][0], ref("SOP-14", None, "适用症状")))
    growing = len(raws) >= 2 and all(b >= a for (_, a), (_, b) in zip(raws, raws[1:])) and raws[-1][1] > raws[0][1]
    ctx.check(h, None, "pass" if (failing or sym) and (growing or io) else "unknown",
              f"SMART 自检 FAILING；Reallocated_Sector_Ct {' → '.join(str(r) for _, r in raws) or '（无序列）'}；介质错误 {len(io)} 行", e,
              sop="SOP-14", section="适用症状")
    cd = await ctx.metrics("disk_used_pct", 60, vol)
    pct = cd.points()[-1][2] if cd.ok else None
    ed = [ev_points(ctx, cd, [cd.points()[0], cd.points()[-1]], f"卷 {vol} disk_used_pct 60 分钟内 {num(cd.points()[0][2])}% → {num(pct)}%", ref("SOP-01", None, "适用症状"), "context")] if cd.ok else []
    ctx.check(h, None, "pass", f"SOP-01 不适用：硬件 SMART 报错不走磁盘空间处置；卷 {vol} 使用率 {num(pct)}%", ed, sop="SOP-01", section="适用症状")
    if not (growing or io):
        return inconclusive(h, "只有 SMART 状态，没有扇区增长或介质错误佐证", "SOP-14：缺少 Reallocated_Sector_Ct 增长或介质错误记录")
    h.status = "confirmed"
    seq = f"{raws[0][1]} → {raws[-1][1]}" if raws else (sym.fields.get("raw") if sym else "")
    h.root_cause = (f"{ctx.node_id} 卷 {vol} 所在物理盘 SMART 自检 FAILING，Reallocated_Sector_Ct 持续增长（{seq}）"
                    + (f"，并出现介质错误（日志：{io[-1][1]['message']}）" if io else "") + "。判定为磁盘硬件故障，写入与迁移都可能加剧损坏。")
    if pct is not None and pct < 90:
        h.excluded.append(f"磁盘空间不足：卷 {vol} 使用率 {num(pct)}%，低于 90% 告警线（SOP-01 不适用）")
    h.refs.append(("SOP-01", ["适用症状"], "排查依据（不适用条款）"))
    handoff(h, "SOP-14 适用症状：故障属于不可自动修的磁盘硬件报错", [
        f"人工核对 {ctx.node_id} 卷 {vol} 上数据的一致性与副本状态，结果写入证据包",
        f"由硬件维护人员安排更换 {ctx.node_id} 卷 {vol} 的物理盘；更换前不对该卷做写入、清理或迁移",
        f"更换后复核 SMART 状态，并核对承载数据的一致性，再恢复业务",
    ])
    return h


# ---------- SOP-12 → SOP-14 外部依赖宕机导致备份失败 ----------


async def pb_dep_down(ctx: Ctx, hint: str | None) -> Hyp:
    deps, jobs = ctx.subjects("dependency_down"), ctx.subjects("backup_failed")
    h, S = new_hyp("dep_down", pick(hint, deps) or first(deps)), "SOP-12"
    await ctx.sop(S)
    await ctx.sop("SOP-14")
    cb = await ctx.logs("backup failed", 1440)
    cdc = await ctx.logs("dependency check", 60)
    if not (cb.ok and cdc.ok):
        return tool_gap(ctx, h, 1, cb if not cb.ok else cdc)
    fails = [(i, ln, m) for i, ln in cb.lines() for m in [re.search(r"backup failed job=(\S+) error=(.+?) target=(\S+)", ln["message"])] if m]
    unreach = [(i, ln, m) for i, ln in cdc.lines() for m in [re.search(r"dependency check (\S+) unreachable", ln["message"])] if m]
    if not (deps or jobs or fails or unreach):
        ctx.check(h, 1, "fail", "没有备份失败与依赖不可达记录", [ev_none(ctx, cb, "近 24 小时没有 backup failed", ref(S, 1))])
        return not_reproduced(h, "外部依赖宕机：node_list 未报备份失败或依赖不可达，日志也无记录")
    job = pick(hint, jobs) or (fails[-1][2].group(1) if fails else None)
    jf = [f for f in fails if job is None or f[2].group(1) == job]
    # 1 确认备份失败
    e1 = [s.evidence for s in ctx.symptoms if s.code == "backup_failed"] + [ctx.ev_line(cb, i, ref(S, 1)) for i, _, _ in jf[-2:]]
    ctx.check(h, 1, "pass" if jf or jobs else "unknown",
              f"备份 {job} 最近一次失败；近 24 小时失败记录 {len(jf)} 次" + ("（SOP-12 要求连续失败不少于 2 次；日志窗口上限 24 小时，只看到 1 次）" if len(jf) == 1 else ""), e1)
    if len(jf) < 2:
        h.unverifiable.append("SOP-12 排查步骤 1：连续失败次数（backup status --last 3 不在只读工具内，logs_query 窗口上限 24 小时）")
    # 2 第一条错误
    err = jf[0][2].group(2) if jf else None
    target = jf[0][2].group(3) if jf else pick(hint, deps) or first(deps) or (unreach[-1][2].group(1) if unreach else None)
    ctx.check(h, 2, "pass" if err else "unknown", f"第一条错误：{err}，目标 {target}" if err else "取不到备份错误原文", e1[-1:])
    # 3 按错误码分流
    kind = None if err is None else ("enospc" if "ENOSPC" in err else "data" if re.search(r"checksum mismatch|auth failed", err)
                                     else "conn" if re.search(r"connection|timeout", err) else "other")
    ctx.check(h, 3, "pass" if kind else "unknown", {"conn": f"{err}：连接类，进入第 5 步", "enospc": "ENOSPC：进入第 4 步",
                                                       "data": f"{err}：数据或凭据问题，直接转 SOP-14", "other": f"{err}：不在分流表内",
                                                       None: "错误码未知"}[kind], e1[-1:])
    # 4 核对备份卷空间
    cv = await ctx.metrics("disk_used_pct", 30, "backup")
    bpct = cv.points()[-1][2] if cv.ok else None
    e4 = [ev_points(ctx, cv, [cv.points()[-1]], f"卷 backup disk_used_pct 当前 {num(bpct)}%", ref(S, 4), "refutes")] if cv.ok else []
    ctx.check(h, 4, "pass" if bpct is not None else "unknown", f"备份卷使用率 {num(bpct)}%" + ("，低于 80%，与空间无关" if bpct is not None and bpct < 80 else ""), e4)
    # 5 判断是否为瞬时故障：依赖端口当前是否可达
    tu = [u for u in unreach if target is None or u[2].group(1) == target]
    dsym = ctx.symptom("dependency_down", target) if target else ctx.symptom("dependency_down")
    e5 = ([dsym.evidence] if dsym else []) + [ctx.ev_line(cdc, i, ref(S, 5)) for i, _, _ in tu[-2:]]
    down = bool(dsym or tu)
    ctx.check(h, 5, "pass" if down else "fail", f"{target} {'不可达（node_list 依赖不可达 + 依赖检查日志）' if down else '当前可达'}",
              e5 or [ev_none(ctx, cdc, "近 1 小时没有依赖检查失败", ref(S, 5))])
    h.subject, h.key = target, f"dep_down:{target}"
    backup_failed = bool(jf or jobs)
    if kind == "data":
        h.status = "confirmed"
        h.root_cause = f"{job} 备份失败，错误为 {err}（数据或凭据问题）。"
        h.fault_type = "data_corrupted" if "checksum" in err else h.fault_type
        handoff(h, "SOP-12 排查步骤 3：checksum mismatch 或 auth failed 直接转 SOP-14", [f"人工核对 {job} 的备份数据与凭据"])
        return h
    if kind == "enospc":  # SOP-12 第 4 步：备份卷满或与空间无关，都转人工；不在这里归结为依赖宕机
        h.status = "confirmed" if bpct is not None and bpct >= 90 else "inconclusive"
        if h.status == "confirmed":
            h.root_cause = f"{job} 备份失败（{err}），备份卷 backup 使用率 {num(bpct)}%，备份卷已满。"
            h.fault_type = "disk_full"
            h.refs.append((S, ["排查步骤"], "排查依据"))
            handoff(h, "SOP-12 排查步骤 4：ENOSPC 且备份卷使用率不低于 90%，备份保留策略由人决定，转 SOP-14", [f"人工确认 {ctx.node_id} 备份卷的保留与扩容方案"])
            return h
        return inconclusive(h, "ENOSPC 但备份卷未满", f"SOP-12 排查步骤 4：ENOSPC 时备份卷使用率 {num(bpct)}%，需人工核对配额")
    if down:
        h.status = "confirmed"
        ctx.check(h, 6, "fail", "第 5 步端口不可达：属于依赖宕机，不自动重跑，转 SOP-14", e5)
        dep_line = tu[-1][1]["message"] if tu else dsym.detail
        if backup_failed:
            effect = f"，备份 {job} 失败" + (f"（日志：{jf[-1][1]['message']}）" if jf else "（node_list：最近一次结果 failed）")
            effect += f"；备份卷使用率 {num(bpct)}%" if bpct is not None else ""
            effect += "，错误为连接类而非空间或校验问题" if kind == "conn" else ""
            tail = "判定为外部依赖宕机导致备份失败，故障在外部服务侧。"
        else:
            effect, tail = "", "判定为外部依赖宕机，故障在外部服务侧。"
        h.root_cause = f"{(job + ' ') if job else ''}依赖的外部服务 {target} 不可达（日志：{dep_line}）{effect}。{tail}"
        h.excluded += [f"备份卷空间不足：卷 backup 使用率 {num(bpct)}%（SOP-12 排查步骤 4）" if bpct is not None and bpct < 90 else "",
                       "数据或凭据问题：错误不是 checksum mismatch / auth failed（SOP-12 排查步骤 3）" if kind == "conn" else ""]
        h.excluded = [x for x in h.excluded if x]
        h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
        handoff(h, "SOP-12 排查步骤 5：端口不可达属于依赖宕机，转 SOP-14；SOP-14 适用症状：依赖的第三方服务不可用", [
            f"联系 {target} 的服务方，确认不可用的原因与恢复时间",
            f"依赖恢复前不重跑 {job or '依赖它的备份任务'}，避免反复占用备份卷与数据库读取资源",
            f"依赖恢复后由值班人员手动补跑 {job or '受影响的备份任务'}，并做备份校验",
        ])
        return h
    if kind == "conn" and bpct is not None and bpct < 80:
        h.status = "confirmed"
        ctx.check(h, 6, "pass", "连接类错误、端口当前可达、备份卷低于 80%：瞬时网络中断", e5 + e4)
        h.root_cause = f"{job} 备份因瞬时网络中断失败（{err}），{target} 当前可达，备份卷使用率 {num(bpct)}%。"
        h.refs.append((S, ["适用症状", "排查步骤"], "排查依据"))
        auto_fix(h, f"可自动修：按 SOP-12 处置命令重跑一次 {job}（写入 pending 区）并校验；只允许重跑一次。")
        h.refs.append((S, ["处置命令", "回滚方法"], "处置方向"))
        return h
    h.status = "inconclusive"
    return inconclusive(h, "备份失败分流条件不全", "SOP-12 排查步骤 3–6：错误分流或空间条件不满足自动重跑，也未见依赖不可达")


# ---------- SOP-14 数据文件损坏（SOP-12 checksum mismatch 分流） ----------


async def pb_data_corrupt(ctx: Ctx, hint: str | None) -> Hyp:
    files = ctx.subjects("file_corrupted")
    f = pick(hint, files)
    h = new_hyp("data_corrupt", f)
    await ctx.sop("SOP-14")
    await ctx.sop("SOP-12")
    cc = await ctx.logs("checksum mismatch", 60)
    if not cc.ok:
        return tool_gap(ctx, h, None, cc)
    hits = [(i, ln) for i, ln in cc.lines() if f is None or f"file={f}" in ln["message"]]
    sym = ctx.symptom("file_corrupted", f) if f else None
    if not sym and not hits:
        ctx.check(h, None, "fail", "没有校验和不一致记录", [ev_none(ctx, cc, "近 1 小时没有 checksum mismatch", ref("SOP-14", None, "适用症状"))],
                  sop="SOP-14", section="适用症状")
        return not_reproduced(h, "数据文件损坏：node_list 未报校验和不一致，近 1 小时无 checksum mismatch")
    if f is None and hits:
        fm = re.search(r"file=(\S+)", hits[-1][1]["message"])
        f = fm.group(1) if fm else None
        h.subject, h.key = f, f"data_corrupt:{f}"
    e = ([sym.evidence] if sym else []) + [ctx.ev_line(cc, i, ref("SOP-14", None, "适用症状")) for i, _ in hits[-2:]]
    svc = svc_of_source(hits[-1][1]["source"]) if hits else None
    cr = await ctx.logs("read failed", 60)
    impact = [(i, ln) for i, ln in (cr.lines() if cr.ok else []) if not svc or ln["source"] == f"logs/{svc}.log"]
    if impact:
        e.append(ctx.ev_line(cr, impact[-1][0], ref("SOP-14", None, "适用症状")))
    ctx.check(h, None, "pass" if hits else "unknown", f"{f} 校验和与记录不一致；近 1 小时 checksum mismatch {len(hits)} 行" +
              (f"，读取失败：{impact[-1][1]['message']}" if impact else ""), e, sop="SOP-14", section="适用症状")
    ctx.check(h, 3, "pass", "checksum mismatch 属数据问题，SOP-12 第 3 步规定直接转 SOP-14", e[-1:], sop="SOP-12")
    if svc:
        ch = await ctx.metrics("http_status", 60, svc)
        if ch.ok:
            hp = ch.points()
            ctx.check(h, None, "pass", f"{svc} 健康检查 60 分钟内 {num(hp[0][2])} → {num(hp[-1][2])}（服务仍在响应，损坏在数据层）",
                      [ev_points(ctx, ch, [hp[0], hp[-1]], f"{svc} http_status 60 分钟内 {num(hp[0][2])} → {num(hp[-1][2])}", ref("SOP-14", None, "适用症状"), "context")],
                      sop="SOP-14", section="适用症状")
    if not hits:
        return inconclusive(h, "只有探针结论，没有校验报错原文", "SOP-14：缺 checksum mismatch 日志原文")
    h.status = "confirmed"
    h.root_cause = (f"{ctx.node_id} 关键数据文件 {f} 校验和与记录不一致（日志：{hits[-1][1]['message']}）"
                    + (f"，{impact[-1][1]['message']}" if impact else "") + "。判定为数据文件损坏，恢复方式（从备份还原、重建或回退版本）需人工判断。")
    h.refs.append(("SOP-12", ["排查步骤"], "排查依据（checksum mismatch 分流）"))
    handoff(h, "SOP-14 适用症状：数据文件损坏属于不可自动修场景；SOP-12 排查步骤 3：checksum mismatch 直接转 SOP-14", [
        f"暂停对 {ctx.node_id} 上 {f} 的写入，保留损坏文件作为证据，不删除、不覆盖",
        f"核对 {f} 最近一次校验正常的时间与之后的写入记录，列出受影响的数据",
        f"由负责人决定恢复方式（从备份还原、重建或回退版本）后再人工执行",
    ])
    return h


# ---------- 登记表 ----------


@dataclass(frozen=True)
class Playbook:
    fn: Callable[[Ctx, str | None], Awaitable[Hyp]]
    sop: str
    fault_type: str
    title: str
    explains: frozenset[str]


PLAYBOOKS: dict[str, Playbook] = {
    "disk_log": Playbook(pb_disk_log, "SOP-01", "disk_full", "日志未轮转写满数据卷", frozenset({"disk_high"})),
    "config_drift": Playbook(pb_config_drift, "SOP-07", "config_error", "配置被误改", frozenset({"health_bad_status"})),
    "proc_killed": Playbook(pb_proc_killed, "SOP-02", "process_killed", "服务进程被终止", frozenset({"service_not_running", "port_closed"})),
    "port_conflict": Playbook(pb_port_conflict, "SOP-06", "config_error", "配置端口改错导致端口冲突", frozenset({"service_not_running", "port_closed"})),
    "pool_block": Playbook(pb_pool_block, "SOP-03", "process_hang", "线程池阻塞导致假死", frozenset({"health_no_response", "pool_saturated", "health_slow"})),
    "mem_leak": Playbook(pb_mem_leak, "SOP-05", "memory_leak", "内存泄漏且未设限额", frozenset({"mem_used_pct_high"})),
    "cert_expired": Playbook(pb_cert, "SOP-11", "cert_expired", "证书过期", frozenset({"cert_expired"})),
    "log_perm": Playbook(pb_log_perm, "SOP-13", "permission_denied", "日志目录权限被改导致轮转失效", frozenset({"log_rotate_failed"})),
    "disk_hw": Playbook(pb_disk_hw, "SOP-14", "disk_hardware", "磁盘硬件故障（SMART）", frozenset({"smart_failing"})),
    "dep_down": Playbook(pb_dep_down, "SOP-12", "dependency_down", "外部依赖宕机", frozenset({"dependency_down", "backup_failed"})),
    "data_corrupt": Playbook(pb_data_corrupt, "SOP-14", "data_corrupted", "数据文件损坏", frozenset({"file_corrupted"})),
}

# 告警规则 → 候选假设（顺序即排查顺序；出处见健康探针的规则表与各 SOP 的适用症状）
RULE_HYPS: dict[str, tuple[str, ...]] = {
    "disk_high": ("disk_log",),
    "health_bad_status": ("disk_log", "config_drift"),  # SOP-01、SOP-07 的适用症状都有 /health 500
    "service_not_running": ("proc_killed", "port_conflict"),  # SOP-02 第 2/4 步分流到 SOP-06
    "port_closed": ("proc_killed", "port_conflict"),
    "health_no_response": ("pool_block",),
    "pool_saturated": ("pool_block",),
    "health_slow": ("pool_block",),
    "mem_used_pct_high": ("mem_leak",),
    "cert_expired": ("cert_expired",),
    "log_rotate_failed": ("log_perm",),
    "smart_failing": ("disk_hw",),
    "backup_failed": ("dep_down",),
    "dependency_down": ("dep_down",),
    "file_corrupted": ("data_corrupt",),
}

# 有对应 SOP、但还没有写成确定性排查流程的规则（如实上报为证据不足，不猜）
UNCOVERED_RULES: dict[str, str] = {
    "cpu_pct_high": "SOP-04", "conn_high": "SOP-10", "conn_exhausted": "SOP-10", "job_disabled": "SOP-09",
}

# sop_search 命中某篇 SOP 时可补充的假设（检索补查）
SOP_HYPS: dict[str, tuple[str, ...]] = {
    "SOP-01": ("disk_log",), "SOP-02": ("proc_killed",), "SOP-03": ("pool_block",), "SOP-05": ("mem_leak",),
    "SOP-06": ("port_conflict",), "SOP-07": ("config_drift",), "SOP-11": ("cert_expired",), "SOP-12": ("dep_down",),
    "SOP-13": ("log_perm",), "SOP-14": ("disk_hw", "data_corrupt"),
}


def symptom_from(code: str, subject: str | None, detail: str, fields: dict[str, str], evidence: str) -> Symptom:
    return Symptom(code, subject, detail, fields, evidence)
