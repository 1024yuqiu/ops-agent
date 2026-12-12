"use strict";
// 演示台前端：所有数据来自 /api/*，不含任何写死的节点数据。用 textContent 构造 DOM，不拼 HTML。
// 页面受 CSP default-src 'self' 约束：图标用 createElementNS 生成的内联 SVG，宽度等动态样式经 CSSOM 设置。

const STATUS_CN = { healthy: "健康", degraded: "降级", down: "故障" };
const SEV_CN = { critical: "严重", warning: "告警", info: "提示" };

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return e;
}
const badge = (cls, text) => el("span", { class: "badge " + cls }, text);
const statusBadge = (s) => badge(s, STATUS_CN[s] || s);
const fmt = (v) => (v === null || v === undefined ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v));

// ---------- 图标（线性 24×24，描边） ----------
const SVG_NS = "http://www.w3.org/2000/svg";
const ICONS = {
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M14 14h7v7h-7z M3 14h7v7H3z",
  zap: "M13 2L3 14h9l-1 8 10-12h-9l1-8z",
  alert: "M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z M12 9v4 M12 17h.01",
  clipboard: "M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2 M9 2h6v4H9z M9 14l2 2 4-4",
  chart: "M12 20V10 M18 20V4 M6 20v-4",
  server: "M4 2h16a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2z M4 14h16a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2z M6 6h.01 M6 18h.01",
  check: "M22 11.08V12a10 10 0 1 1-5.93-9.14 M22 4L12 14.01l-3-3",
  warn: "M12 2a10 10 0 1 0 0 20a10 10 0 1 0 0-20z M12 8v4 M12 16h.01",
  x: "M12 2a10 10 0 1 0 0 20a10 10 0 1 0 0-20z M15 9l-6 6 M9 9l6 6",
  left: "M19 12H5 M12 19l-7-7 7-7",
  right: "M5 12h14 M12 5l7 7-7 7",
  info: "M12 2a10 10 0 1 0 0 20a10 10 0 1 0 0-20z M12 16v-4 M12 8h.01",
  terminal: "M4 17l6-6-6-6 M12 19h8",
  reset: "M1 4v6h6 M3.51 15a9 9 0 1 0 2.13-9.36L1 10",
  inbox: "M22 12h-6l-2 3h-4l-2-3H2 M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z",
  activity: "M22 12h-4l-3 9L9 3l-3 9H2",
  sliders: "M4 21v-7 M4 10V3 M12 21v-9 M12 8V3 M20 21v-5 M20 12V3 M1 14h6 M9 8h6 M17 16h6",
  layers: "M12 2L2 7l10 5 10-5-10-5z M2 17l10 5 10-5 M2 12l10 5 10-5",
  file: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z M14 2v6h6 M16 13H8 M16 17H8 M10 9H8",
  shield: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z M9 12l2 2 4-4",
  search: "M11 3a8 8 0 1 0 0 16a8 8 0 1 0 0-16z M21 21l-4.35-4.35",
  list: "M8 6h13 M8 12h13 M8 18h13 M3 6h.01 M3 12h.01 M3 18h.01",
  book: "M4 19.5A2.5 2.5 0 0 1 6.5 17H20 M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z",
  db: "M12 2c4.97 0 9 1.34 9 3s-4.03 3-9 3-9-1.34-9-3 4.03-3 9-3z M21 12c0 1.66-4 3-9 3s-9-1.34-9-3 M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5",
  play: "M5 3l14 9-14 9V3z",
};
function icon(name) {
  const s = document.createElementNS(SVG_NS, "svg");
  s.setAttribute("viewBox", "0 0 24 24");
  s.setAttribute("class", "ic");
  s.setAttribute("aria-hidden", "true");
  const p = document.createElementNS(SVG_NS, "path");
  p.setAttribute("d", ICONS[name] || ICONS.info);
  s.append(p);
  return s;
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  let body = null;
  try { body = await r.json(); } catch (e) { /* 非 JSON */ }
  if (!r.ok) throw new Error((body && body.error) || (r.status + " " + r.statusText));
  return body;
}

function bar(pct) {
  const cls = pct >= 95 ? "bad" : pct >= 90 ? "warn" : "";
  const fill = el("i", { class: cls });
  fill.style.width = Math.min(100, pct) + "%";  // 经 CSSOM 设置，不被 CSP 拦
  return el("div", { class: "bar", role: "presentation" }, fill);
}

// ---------- 通用版式 ----------
function emptyBox(ic, title, text) {
  return el("div", { class: "empty" }, el("div", { class: "empty-icon" }, icon(ic)), el("b", {}, title), text ? el("p", {}, text) : null);
}

function table(headers, rows, emptyText) {
  return el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, el("tr", {}, headers.map((h) => el("th", {}, h)))),
    el("tbody", {}, rows.length ? rows : [el("tr", {}, el("td", { colspan: headers.length, class: "empty-cell" }, emptyBox("inbox", "暂无记录", emptyText)))])));
}

function section(title, ic, ...kids) {
  return el("section", { class: "section" }, el("h2", {}, ic ? icon(ic) : null, title), ...kids);
}

function crumb(...parts) {
  const items = [["演示台", "/"], ...parts];
  const out = [];
  items.forEach(([text, href], i) => {
    if (i) out.push(el("span", { class: "sep", "aria-hidden": "true" }, "/"));
    out.push(href && i < items.length - 1 ? el("a", { href }, text) : el("span", {}, text));
  });
  return el("div", { class: "crumb" }, out);
}

function pageHead(parts, title, sub, actions) {
  return el("div", { class: "page-head" },
    el("div", { class: "ph-text" }, crumb(...parts), el("h1", {}, title), sub ? el("p", { class: "sub" }, sub) : null),
    actions ? el("div", { class: "ph-actions" }, actions) : null);
}

function backLink(href, text) {
  return el("p", { class: "back" }, el("a", { href }, icon("left"), text));
}

function noticeBox(cls, ic, ...kids) {
  return el("div", { class: "notice" + (cls ? " " + cls : "") }, el("div", { class: "notice-row" }, icon(ic), el("div", {}, ...kids)));
}

function mountNav() {
  const here = location.pathname;
  const items = [["/", "节点总览", "grid"], ["/scenarios", "场景控制区", "zap"], ["/incidents", "事故列表", "alert"], ["/approvals", "方案审批", "clipboard"], ["/report", "成绩单", "chart"]];
  document.getElementById("nav").append(...items.map(([href, text, ic]) => {
    const on = here === href || (href === "/" && here.startsWith("/node/"));
    return el("a", { href, class: on ? "on" : "", "aria-current": on ? "page" : null }, icon(ic), el("span", {}, text));
  }));
}

function show(...nodes) {
  const main = document.getElementById("main");
  main.replaceChildren(...nodes.flat().filter((n) => n !== null && n !== undefined));
}
function showError(err) {
  show(noticeBox("err", "x", el("b", {}, "读取失败："), err.message,
    el("div", {}, el("button", { class: "ghost", onclick: () => location.reload() }, icon("reset"), "重新加载"))));
}

// ---------- 节点总览 ----------
function statCard(cls, ic, label, value, unit) {
  return el("div", { class: "stat " + cls + (value > 0 ? " has" : "") },
    el("div", { class: "stat-icon" }, icon(ic)),
    el("div", {}, el("div", { class: "stat-label" }, label), el("div", { class: "stat-value" }, fmt(value), el("small", {}, unit))));
}

async function overview() {
  const d = await api("/api/nodes");
  const nodes = (d.nodes || []).filter(Boolean);
  const stats = el("div", { class: "stats" },
    statCard("total", "server", "模拟节点", nodes.length, "台"),
    statCard("healthy", "check", STATUS_CN.healthy, d.counts.healthy, "台"),
    statCard("degraded", "warn", STATUS_CN.degraded, d.counts.degraded, "台"),
    statCard("down", "x", STATUS_CN.down, d.counts.down, "台"));
  const cards = nodes.map((n) => el("a", { class: "card " + n.status, href: "/node/" + n.node_id },
    el("div", { class: "card-head" },
      el("div", {}, el("h3", {}, n.node_id), n.description ? el("div", { class: "desc" }, n.description) : null),
      statusBadge(n.status)),
    el("div", { class: "chips" }, el("span", { class: "chip role" }, n.role), n.hosted_systems.map((h) => el("span", { class: "chip" }, h))),
    el("div", { class: "kv" }, el("span", {}, "服务运行"),
      el("b", { class: n.services_running < n.services_total ? "alert" : "" }, n.services_running + " / " + n.services_total)),
    n.volumes.map((v) => el("div", { class: "vol" },
      el("div", { class: "kv" }, el("span", {}, "卷 " + v.name + (v.mount ? "（" + v.mount + "）" : "")), el("b", {}, v.used_pct + "%")), bar(v.used_pct))),
    n.lit_rules.length ? el("div", { class: "lit" }, "点亮规则：", n.lit_rules.map((r) => el("span", { class: "chip rule mono" }, r))) : null,
    el("div", { class: "card-foot" },
      el("span", {}, "未闭环事故 ", el("b", { class: n.open_incidents ? "kv-alert" : "" }, n.open_incidents)),
      el("span", { class: "go" }, "查看详情", icon("right")))));
  const inj = Object.keys(d.active_injections);
  show(pageHead([["节点总览"]], "节点总览", "Agent 巡检的全部模拟节点。卡片颜色就是探针结论，点开卡片看服务、指标、配置和日志。"),
    stats,
    inj.length ? noticeBox("warnbox", "zap", "当前未复位的注入场景：" + inj.join("、")) : null,
    nodes.length ? el("div", { class: "grid nodes" }, cards) : el("div", { class: "section" }, emptyBox("server", "还没有节点", "模拟节点初始化后会出现在这里。")));
}

// ---------- 单节点详情 ----------
const NODE_METRIC_CN = { cpu_pct: "CPU 使用率", mem_used_pct: "内存使用率", conn_count: "连接数" };

async function nodeDetail() {
  const id = decodeURIComponent(location.pathname.split("/").pop());
  const d = await api("/api/nodes/" + encodeURIComponent(id));
  const m = d.metrics;
  const kpis = el("div", { class: "kpis" }, Object.entries(m.node).map(([k, v]) => {
    const pct = /_pct$/.test(k) && typeof v === "number";
    return el("div", { class: "kpi" },
      el("div", { class: "k" }, el("span", {}, NODE_METRIC_CN[k] || k), el("code", {}, k)),
      el("div", { class: "v" }, fmt(v), pct ? el("small", {}, "%") : null, k === "conn_count" && m.conn_limit ? el("small", {}, "/ " + m.conn_limit) : null),
      pct ? bar(v) : null);
  }));
  const res = [
    ...m.volumes.map((v) => el("div", { class: "row vol-row" },
      el("div", { class: "kv" }, el("span", {}, "卷 " + v.name + "（" + v.mount + "，" + v.total_gb + "GB）"),
        el("span", { class: "r" }, badge(v.smart === "PASSED" ? "ok" : "failed", "SMART " + v.smart), el("b", {}, v.used_pct + "%"))),
      bar(v.used_pct))),
    ...m.certs.map((c) => el("div", { class: "row" }, el("span", {}, "证书 " + c.name), el("span", { class: "r" }, "到期 " + c.not_after + "（剩 " + c.days_left + " 天）"))),
    ...m.backups.map((b) => el("div", { class: "row" }, el("span", {}, "备份 " + b.name),
      el("span", { class: "r" }, badge(b.last_result === "ok" ? "ok" : "failed", b.last_result), "最近成功 " + b.last_success_at))),
    ...m.dependencies.map((x) => el("div", { class: "row" }, el("span", {}, "依赖 " + x.name + " ", el("span", { class: "mono muted" }, x.host + ":" + x.port)),
      el("span", { class: "r" }, badge(x.reachable ? "ok" : "failed", x.reachable ? "可达" : "不可达")))),
  ];
  show(
    backLink("/", "返回总览"),
    pageHead([["节点总览", "/"], [d.node_id]], [d.node_id, " ", statusBadge(d.probe.status)],
      d.description + "　·　未闭环事故：" + d.open_incidents + "　·　状态更新：" + d.updated_at),
    section("探针结论与点亮的规则", "activity",
      d.probe.reasons.length
        ? table(["规则", "级别", "对象", "说明"], d.probe.reasons.map((r) => el("tr", {},
          el("td", { class: "mono" }, r.code), el("td", {}, badge(r.severity, SEV_CN[r.severity] || r.severity)), el("td", {}, r.subject), el("td", {}, r.detail))))
        : noticeBox("ok", "check", "探针全绿，没有点亮任何规则。")),
    section("服务清单与状态", "layers",
      table(["服务", "类型", "状态", "端口", "PID", "运行账号", "健康检查", "响应 ms", "上次退出"], d.services.map((s) => el("tr", {},
        el("td", {}, el("b", {}, s.name)), el("td", { class: "mono" }, s.kind), el("td", {}, badge(s.state, s.state)), el("td", { class: "mono" }, fmt(s.port)), el("td", { class: "mono" }, fmt(s.pid)),
        el("td", { class: "mono" }, s.run_as), el("td", {}, fmt(s.http_status)), el("td", {}, fmt(s.response_ms)),
        el("td", { class: "mono" }, s.last_exit ? (s.last_exit.signal || "code " + s.last_exit.code) + " @ " + s.last_exit.at : "—"))))),
    el("div", { class: "cols" },
      section("指标要点", "chart", kpis, res.length ? el("div", { class: "rows" }, res) : null),
      section("配置要点", "sliders",
        table(["配置项", "值"], d.config.map((c) => el("tr", {}, el("td", { class: "mono" }, c.key), el("td", { class: "mono" }, fmt(c.value))))))),
    section("最近日志（新的在上）", "terminal",
      d.logs.length
        ? el("div", { class: "term" }, el("div", { class: "term-bar" }, el("i"), el("i"), el("i"), d.node_id + " · " + d.logs.length + " 条"),
          el("pre", { class: "logs" }, d.logs.map((r) => el("div", { class: r.level },
            el("span", { class: "ts" }, r.ts), " ", el("span", { class: "lv" }, r.level.padEnd(5)), " ", el("span", { class: "src" }, "[" + r.source + "]"), " " + r.message))))
        : emptyBox("terminal", "暂无日志")),
  );
}

// ---------- 场景控制区 ----------
async function scenarios() {
  const d = await api("/api/scenarios");
  const msg = el("div", { id: "msg" });
  const say = (text, err) => msg.replaceChildren(noticeBox(err ? "err" : "ok", err ? "x" : "check", text));
  const act = async (path, label, body) => {
    try {
      const r = await api(path, { method: "POST", headers: { "X-Demo-Action": "1", "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
      await scenarios();
      document.getElementById("msg").replaceChildren(noticeBox("ok", "check", label + "完成：", el("pre", { class: "mono" }, JSON.stringify(r))));
    } catch (e) { say(label + "失败：" + e.message, true); }
  };
  const cards = d.scenarios.map((s) => el("div", { class: "scn" + (s.injected ? " injected" : "") },
    el("div", { class: "scn-head" }, el("span", { class: "scn-id" }, s.scenario_id),
      s.injected ? badge("down wrap", "已注入 " + s.injected_at) : badge("ok", "未注入")),
    el("h3", {}, s.title),
    el("dl", { class: "meta" }, el("dt", {}, "目标节点"), el("dd", { class: "mono" }, s.target_node), el("dt", {}, "故障类型"), el("dd", { class: "mono" }, s.fault_type)),
    el("div", { class: "scn-foot" },
      el("span", { class: "tag " + (s.auto_fixable ? "auto" : "manual") }, s.auto_fixable ? "可自动修" : "不可修，转人工"),
      el("button", { class: "ghost", disabled: !d.writable || s.injected, onclick: () => { if (confirm("向 " + s.target_node + " 注入 " + s.scenario_id + "？（仅改模拟节点）")) act("/api/scenarios/" + s.scenario_id + "/inject", "注入 " + s.scenario_id); } }, icon("zap"), "注入"))));
  const reset = el("button", { class: "danger", disabled: !d.writable, onclick: () => { if (confirm("复位 4 台节点到健康基线并清空注入记录？")) act("/api/reset", "复位"); } }, icon("reset"), "一键复位");
  show(pageHead([["场景控制区"]], "场景控制区", "预置的故障场景。注入后巡检会发现异常、生成事故，Agent 按 SOP 诊断并给出处置方案。", reset),
    noticeBox("", "info", d.writable
      ? ["按钮直接调用注入器，只改本机模拟节点。也可用命令行：", el("code", {}, d.cli_hint)]
      : ["本服务未绑回环地址，写操作已关闭。请用命令行注入：", el("code", {}, d.cli_hint)]),
    demoActs(d, act),
    msg,
    section(["全部场景 ", el("span", { class: "muted" }, "（" + d.scenarios.length + "）")], "list",
      d.scenarios.length ? el("div", { class: "grid" }, cards) : emptyBox("zap", "没有可用场景")));
}

// ---------- 事故列表（只读：巡检与 Webhook 产生的事故、告警计数、生命周期、诊断摘要） ----------
const LIFE_CLS = { new: "info", acknowledged: "warning", closed: "ok", in_progress: "warning" };
const SOURCE_CN = { patrol: "巡检", alert: "Webhook" };
const VERDICT_CLS = { confirmed: "critical", insufficient_evidence: "warning", no_anomaly: "ok" };
const DIR_CLS = { auto_fix: "info", handoff: "warning", none: "ok" };
const STANCE_CN = { supports: "支持", refutes: "排除", context: "背景" };
const RESULT_CLS = { pass: "ok", fail: "failed", unknown: "warning" };

function diagCell(g) {
  if (!g) return el("span", { class: "muted" }, "未诊断");
  return el("div", {}, badge(VERDICT_CLS[g.verdict] || "info", g.verdict_cn), " ", badge(DIR_CLS[g.direction] || "info", g.direction_cn),
    g.root_cause ? el("div", { class: "muted" }, g.root_cause.length > 60 ? g.root_cause.slice(0, 60) + "…" : g.root_cause) : null);
}

const dlItem = (label, ...val) => el("div", {}, el("dt", {}, label), el("dd", {}, ...val));
const dlMono = (label, val) => el("div", {}, el("dt", {}, label), el("dd", { class: "mono" }, val));

async function incidents() {
  const id = new URLSearchParams(location.search).get("id");
  if (id) return incidentDetail(id);
  const d = await api("/api/incidents");
  const open = d.incidents.filter((i) => i.open).length;
  const cards = d.incidents.map((i) => {
    const href = "/incidents?id=" + encodeURIComponent(i.incident_id);
    const ev = i.evidence_summary || [];
    return el("article", { class: "inc" + (i.open ? " open" : "") },
      el("div", { class: "inc-head" },
        el("div", { class: "l" }, el("a", { class: "inc-id", href }, i.incident_id), badge(i.level, SEV_CN[i.level] || i.level),
          badge(LIFE_CLS[i.lifecycle] || "info", i.lifecycle_cn), el("code", {}, i.status)),
        el("span", { class: "inc-count" }, "告警数", el("b", {}, i.alert_count))),
      el("div", { class: "inc-body" },
        el("dl", { class: "dl" },
          dlItem("节点", el("span", { class: "mono" }, i.node_id)), dlItem("来源", SOURCE_CN[i.source] || i.source),
          dlItem("规则", el("span", { class: "mono" }, fmt(i.rule)), i.title && i.title !== i.rule ? el("div", { class: "muted" }, i.title) : null),
          dlItem("故障类型", fmt(i.fault_type)), dlMono("首次发现", i.first_seen), dlMono("最近发现", i.last_seen), dlMono("关闭时间", fmt(i.closed_at))),
        el("div", { class: "inc-side" },
          el("div", {}, el("h4", {}, "证据摘要"), ev.length
            ? el("ul", { class: "ev" }, ev.slice(0, 3).map((s) => el("li", {}, s)), ev.length > 3 ? el("li", { class: "muted" }, "…另 " + (ev.length - 3) + " 条") : null)
            : el("span", { class: "muted" }, "—")),
          el("div", {}, el("h4", {}, "诊断"), diagCell(i.diagnosis)))),
      el("div", { class: "inc-foot" }, el("a", { href }, "查看诊断详情", icon("right"))));
  });
  show(pageHead([["事故列表"]], "事故列表",
    d.incidents.length ? "共 " + d.incidents.length + " 起，未关闭 " + open + " 起。同一节点同一规则在去重时间窗内的重复告警合并为一起事故，“告警数”为合并次数。点事故号看诊断结论。本页只读，确认/关闭/诊断走命令行。" : null),
    d.incidents.length ? el("div", { class: "inc-list" }, cards)
      : el("div", { class: "section" }, emptyBox("inbox", "还没有事故", "跑一次巡检（python -m opsagent.agent.patrol）或向 /api/webhook/alert 发一条告警后，这里会出现。")));
}

// ---------- 单个事故：诊断结论（只读） ----------
function argText(a) {
  return Object.entries(a || {}).filter(([k]) => k !== "node_id").map(([k, v]) => k + "=" + (typeof v === "string" ? v : JSON.stringify(v))).join(" ");
}

async function incidentDetail(id) {
  const d = await api("/api/incidents/" + encodeURIComponent(id));
  const inc = d.incident, g = d.diagnosis;
  const head = [
    backLink("/incidents", "返回事故列表"),
    pageHead([["事故列表", "/incidents"], [inc.incident_id]],
      [inc.incident_id, " ", badge(LIFE_CLS[inc.lifecycle] || "info", inc.lifecycle_cn), " ", el("code", {}, inc.status)],
      inc.node_id + " · 规则 " + fmt(inc.rule) + " · 告警 " + inc.alert_count + " 次 · 首次发现 " + inc.detected_at + (inc.title ? " · " + inc.title : "")),
  ];
  if (!g) {
    return show(head, el("div", { class: "section" }, emptyBox("search", "该事故还没有诊断结论"),
      noticeBox("", "terminal", "命令行：", el("code", {}, "uv run python -m opsagent.agent.diagnosis run " + inc.incident_id))));
  }
  const disp = g.disposition, conf = g.confidence;
  const ev = g.evidence.filter((e) => !(e.kind === "sop" && e.stance === "context"));
  show(head,
    section(["诊断结论 ", badge(VERDICT_CLS[g.verdict] || "info", g.verdict_cn), g.fault_type ? " " : null, g.fault_type ? el("code", {}, g.fault_type) : null], "search",
      noticeBox(g.root_cause ? "" : "err", g.root_cause ? "info" : "warn", el("b", {}, "根因："), g.root_cause || "不下结论（" + g.verdict_cn + "）"),
      g.missing && g.missing.length ? el("div", {}, el("b", {}, "缺失证据："), el("ul", {}, g.missing.map((m) => el("li", {}, m)))) : null),
    section(["建议处置方向 ", badge(DIR_CLS[disp.direction] || "info", disp.direction_cn)], "shield",
      el("p", {}, disp.summary),
      disp.handoff_trigger ? el("p", {}, el("b", {}, "转人工依据："), disp.handoff_trigger) : null,
      (disp.preconditions || []).length ? el("div", {}, el("b", {}, "执行前须核验："), el("ul", {}, disp.preconditions.map((p) => el("li", {}, p)))) : null,
      (disp.suggested_actions || []).length ? el("div", {}, el("b", {}, "建议人工动作："), el("ul", {}, disp.suggested_actions.map((p) => el("li", {}, p)))) : null,
      el("p", { class: "muted" }, "诊断阶段只读：" + disp.attempted_actions + "。")),
    planBox(inc, disp),
    cmdbBox(g.context && g.context.cmdb),
    section(["置信说明 ", badge(conf.level === "high" ? "ok" : conf.level === "medium" ? "warning" : "failed", conf.level)], "activity",
      el("p", {}, conf.statement),
      el("ul", {}, conf.basis.map((b) => el("li", {}, b)), conf.gaps.map((x) => el("li", { class: "muted" }, "缺口：" + x)))),
    section("引用的 SOP", "book",
      table(["篇目", "篇名", "章节", "用途", "检索名次", "原文核对"], g.sop_refs.map((r) => el("tr", {},
        el("td", { class: "mono" }, r.doc_id), el("td", {}, r.title), el("td", {}, r.sections.join("、")), el("td", {}, r.roles.join("、")),
        el("td", {}, r.search_rank ? "第 " + r.search_rank + " 名" : "—"), el("td", {}, r.verified ? badge("ok", "章节存在") : badge("failed", "未核对")))))),
    section("证据链（" + ev.length + " 条，均来自 MCP 工具返回）", "list",
      table(["#", "来源工具", "节点", "参数", "关键值 / 原文摘录", "对应步骤", "立场"], ev.map((e) => el("tr", {},
        el("td", { class: "mono" }, e.id), el("td", { class: "mono" }, e.tool + " #" + e.call_id), el("td", { class: "mono" }, fmt(e.node_id)),
        el("td", { class: "mono" }, argText(e.args)), el("td", {}, e.excerpt), el("td", {}, e.step), el("td", {}, STANCE_CN[e.stance] || e.stance))))),
    section("按 SOP 排查步骤逐项判定", "clipboard",
      g.hypotheses.map((h) => el("div", { class: "hyp" },
        el("h3", {}, h.name, " ", el("span", { class: "mono muted" }, h.sop + " · " + h.key), " ", badge(h.status === "confirmed" ? "critical" : h.status === "inconclusive" ? "warning" : "ok", h.status)),
        h.note ? el("p", { class: "muted" }, h.note) : null,
        table(["SOP", "步骤", "SOP 原文", "结果", "判定", "证据"], h.checks.map((c) => el("tr", {},
          el("td", { class: "mono" }, c.sop), el("td", {}, c.section + (c.step ? " " + c.step : "")), el("td", { class: "muted" }, c.step_text),
          el("td", {}, badge(RESULT_CLS[c.result] || "info", c.result)), el("td", {}, c.detail), el("td", { class: "mono" }, c.evidence.join(" ")))))))),
    g.excluded.length ? section("已排除", "x", el("ul", {}, g.excluded.map((x) => el("li", {}, x)))) : null,
    section("工具调用（审计，" + d.tool_calls.length + " 次）", "terminal",
      table(["审计号", "时间", "工具", "参数", "状态", "耗时 ms"], d.tool_calls.map((c) => el("tr", {},
        el("td", { class: "mono" }, c.audit_id), el("td", { class: "mono" }, c.ts), el("td", { class: "mono" }, c.tool),
        el("td", { class: "mono" }, argText(c.args)), el("td", {}, badge(c.status === "ok" ? "ok" : "failed", c.status)), el("td", {}, fmt(c.duration_ms)))))),
    el("p", { class: "meta-line" }, "诊断 " + g.diagnosis_id + " · 引擎 " + g.engine + " · " + g.started_at + " → " + g.finished_at),
  );
}
// ---------- 成绩单（四期）：数字只取 /api/scorecard 里报告算好的 display 字符串，与 results/eval-report.md、README 同源 ----------
async function report() {
  const d = await api("/api/scorecard");
  if (!d.available) {
    return show(pageHead([["成绩单"]], "成绩单", "Agent 在模拟环境里跑评测集得到的检测率、诊断正确率、闭环率等数字。"),
      noticeBox("err", "info", "模拟环境评测数据 · " + d.disclaimer),
      el("div", { class: "placeholder" }, el("div", { class: "empty" }, el("div", { class: "empty-icon" }, icon("chart"))),
        el("h2", {}, "还没有正式评测结果"), el("p", {}, d.message)));
  }
  const s = d.summary;
  const cards = (ms) => el("div", { class: "metric-cards" }, ms.map((m) => el("div", { class: "metric" },
    el("div", { class: "name" }, m.name), el("span", { class: "score" }, m.display),
    el("div", { class: "sample" }, "样本量：" + m.sample), el("div", { class: "def" }, m.definition))));
  show(pageHead([["成绩单"]], "成绩单",
    "评测轮次 " + d.run_id + "（" + d.started_at + " → " + d.finished_at + "，UTC）· 评测集 " + d.evalset.id + " v" + d.evalset.version +
      " · " + d.case_count + " 个用例 × " + d.evalset.repeats + " 次 = " + d.record_count + " 次运行 · " + (d.official_rule || "")),
    noticeBox("err", "info", el("b", {}, "模拟环境评测数据 · " + d.disclaimer + "。"), d.environment_note + "。"),
    section("关键数字", "chart", cards(s.metrics)),
    section("成本与耗时", "activity", cards([s.cost, ...s.timing])),
    section("逐场景汇总", "list",
      table(["用例", "名称", "类别", "次数", "检测", "诊断正确", "SOP top-1", "SOP top-3", "处置结果", "平均耗时"], s.per_case.map((c) => el("tr", {},
        el("td", { class: "mono" }, c.case_id), el("td", {}, c.title), el("td", {}, c.track), el("td", {}, c.runs), el("td", {}, c.detected),
        el("td", {}, c.diagnosis), el("td", {}, c.sop_top1), el("td", {}, c.sop_top3), el("td", {}, c.outcome), el("td", { class: "nowrap" }, c.wall_mean_s + " 秒"))))),
    section("各轮对照（全部保留，不挑轮次）", "layers",
      table(["轮次", "正式口径", "评测集", "检测率", "诊断正确率", "闭环通过率", "转人工正确率", "SOP top-1", "SOP top-3", "回滚成功率", "每单成本", "每单全程耗时"],
        d.history.map((h) => el("tr", {}, el("td", { class: "mono" }, h.run_id), el("td", {}, h.official ? badge("ok", "是") : "否"), el("td", {}, "v" + h.evalset_version),
          ["detection", "diagnosis_accuracy", "closed_loop_pass", "handoff_accuracy", "sop_top1", "sop_top3", "rollback_success", "cost_per_incident", "time_per_incident"]
            .map((k) => el("td", { class: "nowrap" }, h.key[k])))))),
    el("p", { class: "meta-line" }, "逐次明细见仓库 results/eval-report.md；复跑：uv run python scripts/run_eval.py。"));
}

// ---------- 三期：演示剧本、方案卡、CMDB、审批页 ----------
const PLAN_STATE_CN = { pending: "待审批", approved: "已批准", rejected: "已驳回", expired: "超时作废" };
const PLAN_STATE_CLS = { pending: "warning", approved: "ok", rejected: "failed", expired: "failed" };
const INC_STATUS_CN = { awaiting_approval: "待审批 / 待执行", executing: "执行中", verifying: "验收未通过，回滚中", resolved: "已修复关闭",
  rolled_back: "已回滚，转人工复核", approval_rejected: "方案被驳回", approval_expired: "审批超时作废", diagnosing: "已诊断", handoff: "转人工" };
const EVENT_CN = { plan_submitted: "提交方案", approval_decided: "审批", approval_expired: "审批超时", snapshot_saved: "执行前快照",
  exec_denied: "执行被拒", filter_blocked: "安全过滤拦截", exec_step: "执行", exec_aborted: "执行中止", verify: "验收", rollback: "回滚",
  incident_closed: "事故关闭", note: "备注" };

function demoActs(d, act) {
  const acts = (d.demo && d.demo.acts) || [];
  if (!acts.length) return null;
  return section(["演示剧本 ", el("span", { class: "mono muted" }, "content/demo/demo-script.json")], "play",
    el("div", { class: "acts" }, acts.map((a) => el("div", { class: "act" },
      el("div", {}, el("b", {}, a.title), el("span", {}, "注入 " + a.scenario + (a.variant ? "（演示变体 " + a.variant + "：" + ((d.demo.variants[a.variant] || {}).title || "") + "）" : ""))),
      el("button", { class: "ghost", disabled: !d.writable, onclick: () => { if (confirm("注入 " + a.scenario + (a.variant ? " + " + a.variant : "") + "？（仅改模拟节点）")) act("/api/scenarios/" + a.scenario + "/inject", a.title, a.variant ? { variant: a.variant } : null); } }, icon("zap"), "注入")))));
}

function cmdbBox(c) {
  if (!c) return null;
  const a = c.asset;
  return section("资产信息（CMDB，诊断上下文）", "db",
    a ? table(["字段", "值"], Object.entries(a).map(([k, v]) => el("tr", {}, el("td", { class: "mono" }, k), el("td", {}, Array.isArray(v) ? v.join("、") : fmt(v)))))
      : noticeBox("err", "warn", "CMDB 查询未得到资产：" + (c.error || "无")));
}

function planBox(inc, disp) {
  const box = section("修复方案", "clipboard");
  if (inc.plan_id) {
    box.append(el("p", {}, "方案 ", el("a", { class: "mono", href: "/approvals?id=" + encodeURIComponent(inc.plan_id) }, inc.plan_id), " · 审批 ",
      badge(PLAN_STATE_CLS[inc.approval_state] || "info", PLAN_STATE_CN[inc.approval_state] || fmt(inc.approval_state)),
      " · 事故 ", el("span", {}, INC_STATUS_CN[inc.status] || inc.status)));
  } else if (disp.direction === "auto_fix") {
    const msg = el("span", { class: "muted" });
    box.append(el("div", { class: "toolbar" }, el("button", { class: "primary", onclick: async () => {
      try {
        const r = await api("/api/incidents/" + encodeURIComponent(inc.incident_id) + "/propose", { method: "POST", headers: { "X-Demo-Action": "1" } });
        location.href = "/approvals?id=" + encodeURIComponent(r.plan_id);
      } catch (e) { msg.textContent = "生成失败：" + e.message; }
    } }, icon("file"), "按 SOP 生成修复方案并提交审批"), msg));
  } else {
    box.append(el("p", { class: "muted" }, "转人工类事故不进自动处置闭环。"));
  }
  return box;
}

async function approvals() {
  const id = new URLSearchParams(location.search).get("id");
  if (id) return approvalDetail(id);
  const d = await api("/api/plans");
  show(pageHead([["方案审批"]], "方案审批",
    "方案由 Agent 按诊断结论与 SOP 处置命令生成，每步带回滚命令。批准后才执行：执行前快照 → 逐步执行（每条命令先过安全过滤）→ 验收 → 不通过自动回滚。审批只在本页发生。"),
    table(["方案", "事故", "节点", "故障类型", "步数", "审批", "审批人", "提交时间", "事故状态"], d.plans.map((p) => el("tr", {},
      el("td", { class: "mono" }, el("a", { href: "/approvals?id=" + encodeURIComponent(p.plan_id) }, p.plan_id)),
      el("td", { class: "mono" }, el("a", { href: "/incidents?id=" + encodeURIComponent(p.incident_id) }, p.incident_id)), el("td", { class: "mono" }, p.node_id),
      el("td", { class: "mono" }, fmt(p.fault_type)), el("td", {}, (p.plan.steps || []).length),
      el("td", {}, badge(PLAN_STATE_CLS[p.approval_state] || "info", PLAN_STATE_CN[p.approval_state] || fmt(p.approval_state))),
      el("td", {}, fmt(p.approver)), el("td", { class: "mono" }, fmt(p.approval_requested_at)),
      el("td", {}, INC_STATUS_CN[p.status] || p.status))),
    "还没有修复方案。可自动修复的事故在诊断详情页“按 SOP 生成修复方案并提交审批”后，方案会出现在这里等待审批。"));
}

async function approvalDetail(id) {
  const d = await api("/api/plans/" + encodeURIComponent(id));
  const p = d.plan, inc = d.incident;
  const msg = el("div", {});
  const who = el("select", { "aria-label": "审批人" }, d.approvers.map((a) => el("option", { value: a }, a + "（审批人）")));
  const reason = el("input", { type: "text", placeholder: "驳回理由（驳回必填）", size: 40, "aria-label": "驳回理由" });
  const decide = async (action) => {
    if (action === "reject" && !reason.value.trim()) { msg.replaceChildren(noticeBox("err", "warn", "驳回必须填写理由")); return; }
    try {
      await api("/api/plans/" + encodeURIComponent(id) + "/" + action, { method: "POST", headers: { "X-Demo-Action": "1", "Content-Type": "application/json" },
        body: JSON.stringify({ approver: who.value, reason: reason.value }) });
      await approvalDetail(id);
    } catch (e) { msg.replaceChildren(noticeBox("err", "x", "操作失败：" + e.message)); }
  };
  const pending = inc.approval_state === "pending";
  const events = d.events.map((e) => el("tr", {},
    el("td", { class: "mono" }, e.ts), el("td", {}, badge(e.event_type === "filter_blocked" || e.event_type === "exec_denied" || e.event_type === "exec_aborted" ? "failed"
      : e.event_type === "rollback" ? "warning" : "info", EVENT_CN[e.event_type] || e.event_type)),
    el("td", {}, fmt(e.step_no)), el("td", { class: "mono" }, e.command || ""),
    el("td", {}, e.exit_code === null || e.exit_code === undefined ? "" : String(e.exit_code)),
    el("td", {}, e.decision ? badge(e.decision === "passed" || e.decision === "approved" ? "ok" : "failed", e.decision) : "", e.filter_rule ? " " + e.filter_rule : ""),
    el("td", {}, e.reason || "", e.stdout ? el("pre", { class: "logs" }, e.stdout) : null, e.stderr ? el("pre", { class: "logs" }, el("div", { class: "ERROR" }, e.stderr)) : null)));
  const verify = inc.verify_result_json && inc.verify_result_json.results ? inc.verify_result_json.results : [];
  const pack = inc.handoff_json;
  show(el("p", { class: "back" }, el("a", { href: "/approvals" }, icon("left"), "返回方案列表"), " · ",
      el("a", { href: "/incidents?id=" + encodeURIComponent(inc.incident_id) }, "事故 " + inc.incident_id)),
    pageHead([["方案审批", "/approvals"], [id]],
      [id, " ", badge(PLAN_STATE_CLS[inc.approval_state] || "info", PLAN_STATE_CN[inc.approval_state] || fmt(inc.approval_state)), " ",
        el("span", { class: "muted" }, INC_STATUS_CN[inc.status] || inc.status), d.running ? badge("warning", "执行中…") : null],
      p.summary),
    el("p", { class: "meta-line" }, "节点 " + inc.node_id + " · 根因：" + fmt(inc.root_cause)),
    el("p", { class: "meta-line" }, "依据：" + (p.sop_refs || []).join("、") + " · 执行前快照配置项：" + ((p.snapshot_keys || []).join("、") || "（节点状态指纹）") +
      " · 回滚顺序：" + (p.rollback_order === "forward" ? "按步骤顺序（SOP 回滚方法）" : "按步骤逆序")),
    (p.preconditions || []).length ? noticeBox("warnbox", "warn", el("b", {}, "审批前请核验："), el("ul", {}, p.preconditions.map((x) => el("li", {}, x)))) : null,
    Object.keys(p.residual_symptoms || {}).length ? noticeBox("", "info", el("b", {}, "验收不要求消失的症状（SOP 写明允许暂留，不进复跑探针）："),
      el("ul", {}, Object.entries(p.residual_symptoms).map(([k, v]) => el("li", {}, el("span", { class: "mono" }, k), "：", fmt(v))))) : null,
    section("逐步命令（每步都带回滚命令）", "terminal",
      table(["步", "命令", "预期效果", "回滚命令", "执行前快照"], (p.steps || []).map((s) => el("tr", {},
        el("td", {}, s.step_no), el("td", { class: "mono" }, s.command), el("td", {}, s.expected_effect), el("td", { class: "mono" }, s.rollback_command),
        el("td", { class: "mono" }, (s.snapshot_keys || []).join("、")))))),
    section("验收探针", "activity",
      table(["探针", "类型", "对象", "期望", "结果"], (p.verify_probes || []).map((q) => {
        const r = verify.find((x) => x.probe_id === q.probe_id);
        return el("tr", {}, el("td", { class: "mono" }, q.probe_id), el("td", { class: "mono" }, q.type), el("td", { class: "mono" }, q.target), el("td", {}, fmt(q.expect)),
          el("td", {}, r ? badge(r.passed ? "ok" : "failed", (r.passed ? "通过" : "未通过") + " 实测 " + fmt(r.observed)) : "—"));
      }))),
    section("审批", "shield",
      pending && d.writable ? el("div", { class: "decide" }, who,
        el("button", { class: "primary", onclick: () => { if (confirm("批准后立即执行（仅作用于模拟节点）？")) decide("approve"); } }, icon("check"), "批准并执行"),
        reason, el("button", { class: "danger", onclick: () => decide("reject") }, icon("x"), "驳回"))
        : el("p", {}, "审批人：" + fmt(inc.approver) + " · 决定时间：" + fmt(inc.approval_decided_at) + (inc.approval_reason ? " · 理由：" + inc.approval_reason : "")),
      msg),
    pack && inc.status === "rolled_back" ? noticeBox("err", "reset", el("b", {}, "已回滚，转人工复核："), pack.summary,
      el("ul", {}, (pack.suggested_actions || []).map((x) => el("li", {}, x))),
      el("div", {}, "回滚后与执行前快照一致：" + (inc.rollback_restored ? "是" : "否"))) : null,
    section("执行与审计（逐条原始输出）", "list",
      table(["时间", "动作", "步", "命令", "退出码", "决定", "说明 / 输出"], events)));
  if (d.running || inc.status === "executing" || inc.status === "verifying") setTimeout(() => approvalDetail(id).catch(showError), 1500);
}

mountNav();
const page = document.body.dataset.page;
const pages = { overview, node: nodeDetail, scenarios, incidents, report, approvals };
Promise.resolve(pages[page]()).catch(showError);
