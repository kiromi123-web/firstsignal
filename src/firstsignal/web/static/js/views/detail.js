// 事件详情: hero, score breakdown, reasons, diffusion timeline, evidence, next steps, review date.
// Tech leads also get the launch panels (项目简报 / 适不适合你 / 动手工具 / 回头看) when /api/launch answers.
import { api } from "../api.js";
import { barrierChip, emptyState, errorState, scoreRing, sourceIcon, toast } from "../components.js";
import { icon } from "../icons.js";
import { setChatContext } from "../chat.js";
import {
  $, BOARDS, COMP_MAX, COMP_ZH, LAYER_ZH, METRIC_ZH, PEN_ZH, SOURCE_ZH, esc, fmtBJ, fmtDateBJ, fmtDelta, fmtNum,
  fmtUTC, now, relTime, safeUrl, scoreCls, stages,
} from "../util.js";
import {
  FIT_HINT, FIT_NEEDS_BRIEF, REVIEW_NOTE, bindLaunchActions, blockedNote, briefBlock, copyText, fitBadge, fitReasons,
  hasProfile, isDate, nextStepList, projectButton, reviewList, setBtnBusy, stageChip,
} from "../launchUi.js";

const PENDING = '<span class="pending">待 LLM 补充</span>';
const RING_C = { hi: "var(--accent)", mid: "var(--coral)", lo: "var(--slate)" };
const backTo = (b) => `<a class="back" href="${esc((BOARDS[b] || BOARDS.tech).route)}">${icon("arrowLeft")}返回${esc((BOARDS[b] || BOARDS.tech).label)}</a>`;
let back = backTo("tech");
const panel = (ico, title, body, aside = "") =>
  `<section class="glass panel"><h2>${icon(ico)}${title}${aside ? `<span class="aside">${aside}</span>` : ""}</h2>${body}</section>`;

function hero(ev, lead) {
  const first = (ev.items || [])[0];
  const src = esc(SOURCE_ZH[ev.first_source] || ev.first_source);
  const tech = !ev.board || ev.board === "tech";
  return `<section class="glass hero" style="--c:${RING_C[scoreCls(ev.score)]}">
    ${scoreRing(ev.score, "lg")}
    <div style="min-width:0;flex:1">
      <h1>${esc(ev.llm?.headline_zh || ev.title_zh || ev.title)}</h1>
      ${(ev.llm?.headline_zh || ev.title_zh) ? `${(ev.llm?.what_zh || ev.gist_zh) ? `<div style="font-size:13.5px;color:var(--text-2);margin:-4px 0 6px">${esc(ev.llm?.what_zh || ev.gist_zh)}</div>` : ""}<div class="muted" style="font-size:12.5px;margin:-4px 0 8px">原文：${esc(ev.title)}</div>` : ""}
      <div class="hero-meta">${barrierChip(ev.barrier_type)}${tech ? stageChip(lead?.stage || ev.stage) : ""}
        <span class="sep">·</span><span>首发 ${sourceIcon(ev.first_source)} <b>${src}</b></span>
        <span class="sep">·</span><span title="${fmtUTC(ev.first_seen)}">北京时间 ${fmtBJ(ev.first_seen, true)}（${relTime(ev.first_seen)}）</span>
        ${first?.url ? `<span class="sep">·</span><a class="link" href="${esc(safeUrl(first.url))}" target="_blank" rel="noopener">原文 ${icon("external")}</a>` : ""}
      </div>
      ${tech && lead ? `<div class="hero-acts">${projectButton(ev.id, lead.project)}</div>` : ""}
    </div>
  </section>`;
}

function bars(ev) {
  const row = (name, val, max, pen = false) => {
    const w = Math.max(0, Math.min(100, (Math.abs(val) / (max || 1)) * 100));
    return `<div class="bar-row ${pen ? "pen" : ""}"><span class="bar-name" title="${esc(name)}">${esc(name)}</span>
      <div class="bar-track"><div class="bar-fill" data-w="${w.toFixed(1)}"></div></div>
      <span class="bar-val">${fmtNum(+val.toFixed(1))}${pen ? "" : `<span class="max"> /${max}</span>`}</span></div>`;
  };
  const comps = Object.entries(ev.components || {}).map(([k, v]) => row(COMP_ZH[k] || k, v, COMP_MAX[k] || 25));
  const pens = Object.entries(ev.penalties || {}).filter(([, v]) => v).map(([k, v]) => row(`扣分：${PEN_ZH[k] || k}`, v, 20, true));
  return `<div class="bars">${comps.join("")}${pens.join("")}
    <div class="bar-total"><span>合计</span><span>${ev.score.toFixed(1)} / 100</span></div></div>`;
}

function reasons(ev) {
  if (!(ev.reasons || []).length) return '<p class="muted">没有命中任何打分规则。</p>';
  const lis = ev.reasons.map((r) => {
    const i = r.indexOf("：");
    const tag = i > 0 && i < 8 ? r.slice(0, i) : "依据";
    const text = i > 0 && i < 8 ? r.slice(i + 1) : r;
    const neg = /（-\d|^晚期|^无门槛|^风险/.test(r);
    return `<li class="${neg ? "neg" : ""}"><span class="tag">${esc(tag)}</span><span>${esc(text)}</span></li>`;
  });
  return `<ul class="reasons">${lis.join("")}</ul>`;
}

function timeline(ev) {
  const st = stages(ev);
  const t0 = st.filter((s) => s.ts).map((s) => s.ts).sort()[0];
  const lis = st.map((s) => {
    if (!s.ts) return `<li class="missing"><span class="node"></span><div class="vt-title">${s.label}</div>
      <div class="vt-time">尚未出现${s.key === "zh" ? " — 中文圈还没跟上，这就是信息差" : ""}</div></li>`;
    const isFirst = s.ts === t0;
    const delta = isFirst ? '<span class="vt-delta">首发</span>' : `<span class="vt-delta">${fmtDelta(new Date(s.ts) - new Date(t0))}</span>`;
    return `<li class="${isFirst ? "first" : ""}"><span class="node"></span>
      <div class="vt-title">${s.label} ${delta}</div>
      <div class="vt-time">${fmtUTC(s.ts)} · 北京时间 ${fmtBJ(s.ts, true)}</div></li>`;
  });
  return `<ol class="vtl">${lis.join("")}</ol>`;
}

function metrics(m) {
  return Object.entries(m || {})
    .filter(([k, v]) => METRIC_ZH[k] && v !== null && v !== "" && typeof v !== "object")
    .map(([k, v]) => `<span class="metric">${METRIC_ZH[k]} ${fmtNum(v)}</span>`).join("");
}

function evidence(ev) {
  const items = [...(ev.items || [])].sort((a, b) => String(a.published_at).localeCompare(String(b.published_at)));
  if (!items.length) return '<p class="muted">无证据条目。</p>';
  return `<div class="evidence">${items.map((it) => `<a class="evi" href="${esc(safeUrl(it.url))}" target="_blank" rel="noopener">
    ${sourceIcon(it.source)}
    <div class="evi-body"><div class="evi-title">${esc(it.title)}${icon("external")}</div>
      <div class="evi-meta"><span>${esc(SOURCE_ZH[it.source] || it.source)} · ${esc(LAYER_ZH[it.layer] || it.layer)}</span>
        ${it.author ? `<span>@${esc(it.author)}</span>` : ""}
        <span title="${fmtUTC(it.published_at)}">${fmtBJ(it.published_at, true)}</span>${metrics(it.metrics)}</div>
    </div></a>`).join("")}</div>`;
}

/** The brief's own copy of 「下一步」 (with the hours and money estimated for each entry), or "" when the lead has
 *  no such brief — then the judgement's list below is the one shown. One list per page, never both. */
const costedSteps = (lead) => (lead && lead.brief_status !== "blocked" ? nextStepList(lead.brief, null) : "");

function nextSteps(ev, lead) {
  const llm = ev.llm || {};
  const ideas = llm.bridge_ideas_zh || [];
  const steps = [0, 1, 2].map((i) => `<li>${ideas[i] ? esc(ideas[i]) : PENDING}</li>`).join("");
  const val = (k) => (llm[k] ? esc(llm[k]) : PENDING);
  const claim = { 已核实: "✅ 收入已核实", 自述未核实: "⚠️ 收入为作者自述，未核实", 无收入数据: "无收入数据" }[llm.claim_status] || "";
  const zh = llm.zh_check;
  const zhLine = !llm.zh_check && !("zh_check" in llm) ? "未检测"
    : !zh ? "检测失败（V2EX 搜索不可用）"
    : zh.total === 0 ? `V2EX 全站「${esc(zh.term)}」0 条 → 中文圈尚未出现`
    : `V2EX 全站「${esc(zh.term)}」${esc(zh.total)} 条${zh.first_seen ? `，首帖 ${esc(zh.first_seen.slice(0, 10))}` : ""}`
      + (zh.examples || []).map((x) => `<br><a class="link" href="${esc(safeUrl(x.url))}" target="_blank" rel="noopener">${esc(x.title)}</a>`).join("");
  // 博查：全网中文网页里真正提到这个词的篇数（前 ~50 条结果、近 30 天），比 V2EX 关键词命中更少误撞
  const web = zh && typeof zh.web === "object" ? zh.web : null;
  const webLine = !web ? "" : `<br><b>全网中文网页（博查）</b>：近 ${esc(web.days || 30)} 天前 ${esc(web.results)} 条结果里 ${esc(web.hits)} 篇提到「${esc(web.term)}」${
    web.hits ? `（近 7 天 ${esc(web.hits_7d ?? 0)} 篇${(web.sites || []).length ? `；${esc(web.sites.join("、"))}` : ""}）` : " → 中文网页还没出现"}`
    + (web.examples || []).map((x) => `<br><a class="link" href="${esc(safeUrl(x.url))}" target="_blank" rel="noopener">${esc(x.title)}</a>${x.site ? ` <span class="muted">${esc(x.site)}</span>` : ""}`).join("");
  // Google Trends（SerpApi，近 90 天全球）：只代表海外热度，国内 Google 不通
  const tr = ev.trend && typeof ev.trend === "object" && ev.trend.label ? ev.trend : null;
  const trendLine = tr ? `<dt>海外搜索热度</dt><dd>Google 搜「${esc(tr.term)}」：${esc(tr.label)}${
    Array.isArray(tr.weekly) && tr.weekly.length ? `<br><span class="trend-bars" title="近 13 周每周平均（Google 0–100 指数）">${
      tr.weekly.map((v) => `<i style="height:${Math.max(2, Math.min(100, Number(v) || 0)) * 0.2}px"></i>`).join("")}</span>` : ""}</dd>` : "";
  const xy = (llm.xianyu_keywords_zh || []).map((k) =>
    `<a class="link" href="https://www.goofish.com/search?q=${encodeURIComponent(k)}" target="_blank" rel="noopener">${esc(k)}</a>`).join("、");
  return `<dl class="kv" style="margin:0 0 14px">${llm.what_zh ? `<dt>这是什么</dt><dd>${esc(llm.what_zh)}</dd>` : ""}<dt>为什么值得看</dt><dd>${val("one_liner_zh")}</dd>
      ${claim ? `<dt>可信度</dt><dd>${claim}</dd>` : ""}
      <dt>中文扩散</dt><dd>${zhLine}${webLine}</dd>
      ${trendLine}
      ${xy ? `<dt>闲鱼抽检</dt><dd>${xy}<br><span class="muted" style="font-size:12px">点开搜一下，记下挂单数和价格区间；跌到 9.9 = 窗口在关</span></dd>` : ""}
      <dt>国内机会</dt><dd>${val("barrier_desc_zh")}</dd><dt>主要风险</dt><dd>${val("risk_zh")}</dd></dl>
    <div class="ln-slot" id="ln-steps">${costedSteps(lead) || `<ol class="steps">${steps}</ol>`}</div>
    ${ev.llm ? "" : '<p class="muted" style="font-size:12px;margin:12px 0 0">配置 LLM（见 README）后，扫描时会自动补充这些字段。</p>'}`;
}

function review(ev, lead) {
  const md = ev.card?.markdown
    ? `<details class="md" style="margin-top:12px"><summary>查看已推送情报卡 Markdown</summary><pre>${esc(ev.card.markdown)}</pre></details>` : "";
  const reviews = Array.isArray(lead?.reviews) ? lead.reviews.filter((r) => r && typeof r === "object") : [];
  if (reviews.length) return `${reviewList(reviews)}<p class="ln-fine">${REVIEW_NOTE}</p>${md}`;
  const due = ev.review_due;
  const days = Math.ceil((new Date(due) - now()) / 86400e3);
  const body = `<div class="review"><span class="big">${fmtDateBJ(due)}</span>
    <span class="muted">${days > 0 ? `${days} 天后` : "已到期"} · 验证：门槛是否仍存在、中文圈是否出现同类供给</span></div>`;
  return body + md;
}

// ---------- launch panels (tech leads only) ----------
const TOOLS = [
  ["xianyu", "闲鱼文案", "一条能直接挂到闲鱼上的标题和描述"],
  ["tutorial", "中文教程大纲", "一篇中文上手教程该分哪几节"],
  ["landing", "落地页文案", "一页介绍页要写的标题和卖点"],
];
const LEAD_WAIT_MS = 8000;  // the page never waits longer than this for /api/launch/leads

const briefPanel = (lead) => panel("layers", "项目简报", briefBlock(lead, { compact: true }));

function fitPanel(lead, hasProf) {
  const title = "适不适合你";
  if (lead.fit) return panel("target", title, fitReasons(lead.fit), fitBadge(lead.fit));
  // no fit: either nothing was filled in yet, or there is no brief to compare against
  if (hasProf === false || (hasProf === null && lead.brief)) return panel("target", title, `<p class="fit-hint">${FIT_HINT}</p>`);
  if (hasProf && !lead.brief && lead.brief_status !== "blocked") return panel("target", title, `<p class="fit-hint muted">${FIT_NEEDS_BRIEF}</p>`);
  return "";
}

function toolBox([kind, label, hint], got) {
  const has = !!got && typeof got.text === "string" && got.text !== "";
  const btn = (text) => `<button class="btn sm ln-btn" type="button" data-tool="${kind}"><span class="spinner" aria-hidden="true"></span><span class="btn-label">${text}</span></button>`;
  if (!has) return `<div class="tool" data-tool-box="${kind}"><div class="tool-head">${btn(label)}<span class="tool-hint">${hint}</span></div></div>`;
  return `<div class="tool" data-tool-box="${kind}">
    <div class="tool-head"><div class="tool-name"><b>${label}</b>${isDate(got.created_at) ? `<span title="北京时间 ${esc(fmtBJ(got.created_at, true))}">${esc(relTime(got.created_at))}生成</span>` : ""}</div>
      <div class="tool-acts"><button class="btn sm" type="button" data-copy="${kind}">复制</button>${btn("重新生成")}</div></div>
    <pre class="tool-out" tabindex="0">
${esc(got.text)}</pre>
  </div>`;
}

/** The tools already generated for this lead, limited to the kinds this page knows. */
function leadTools(lead) {
  const out = {};
  for (const [kind] of TOOLS) {
    const got = lead.tools && typeof lead.tools === "object" ? lead.tools[kind] : null;
    if (got && typeof got === "object") out[kind] = got;
  }
  return out;
}

function toolsPanel(lead, tools) {
  if (lead.tools_allowed === false) return panel("bolt", "动手工具", blockedNote(lead.blocked_reason));
  return panel("bolt", "动手工具", `<p class="ln-fine tools-why">点一下，AI 按这条线索起一份初稿。发出去之前自己改一遍。</p>
    <div class="tools">${TOOLS.map((t) => toolBox(t, tools[t[0]])).join("")}</div>`);
}

/** Wire the launch panels: 生成简报 / 加入我的项目 (shared), the three tools, copy. */
function mountLaunch(view, ev, firstLead) {
  let lead = firstLead;
  const tools = leadTools(lead);
  const fill = (sel, html) => { const el = $(sel, view); if (el) el.innerHTML = html; };
  // Without a fit the panel depends on whether 「我的情况」 was ever filled in, which takes one more request.
  const syncFit = async () => {
    const at = lead;
    const known = at.fit ? true : await hasProfile();
    if (view.isConnected && at === lead) fill("#ln-fit", fitPanel(lead, known));
  };
  if (!lead.fit) syncFit();

  bindLaunchActions(view, {
    onBrief: async (id, brief) => {
      let fresh = null;
      try { fresh = await api.launchLead(id); } catch { /* keep what we have */ }
      lead = fresh && fresh.event ? fresh : { ...lead };
      if (!lead.brief && lead.brief_status !== "blocked") { lead.brief = brief; lead.brief_status = "ready"; }
      if (!view.isConnected) return;
      fill("#ln-brief", briefPanel(lead));
      const costed = costedSteps(lead);  // the new brief brings its own copy of 「下一步」, with hours
      if (costed) fill("#ln-steps", costed);
      await syncFit();
    },
    onProject: (_id, p) => { lead.project = p || {}; },
  });

  view.addEventListener("click", async (e) => {
    const hit = e.target.closest("[data-copy], [data-tool]");
    if (!hit || hit.disabled) return;
    const def = TOOLS.find(([k]) => k === (hit.dataset.copy || hit.dataset.tool));
    if (!def) return;
    const kind = def[0];
    if (hit.hasAttribute("data-copy")) {
      const ok = !!tools[kind] && await copyText(tools[kind].text);
      toast(ok ? "已复制" : "没复制成功", ok ? "" : "可以手动选中文字再复制。", ok ? "ok" : "err");
      return;
    }
    setBtnBusy(hit, true, "正在生成…");
    try {
      const r = await api.launchTool(ev.id, kind);
      if (!r || typeof r.text !== "string" || !r.text) throw new Error("服务没有返回内容");
      tools[kind] = { text: r.text, created_at: r.created_at };
      const box = $(`[data-tool-box="${kind}"]`, view);
      if (box) box.outerHTML = toolBox(def, tools[kind]);
    } catch (err) {
      toast("没生成出来", err.message || String(err), "err", 7000);
      if (hit.isConnected) setBtnBusy(hit, false, tools[kind] ? "重新生成" : def[1]);
    }
  });
}

function marketPanel(ev) {
  const x = ev.llm || {};
  const val = (k) => (x[k] ? esc(x[k]) : PENDING);
  const wp = (x.watch_points_zh || []).map((w) => `<li>${esc(w)}</li>`).join("");
  return `<dl class="kv" style="margin:0 0 14px"><dt>一句话</dt><dd>${val("one_liner_zh")}</dd>
      ${x.claim_status ? `<dt>信息性质</dt><dd>${esc(x.claim_status)}</dd>` : ""}
      <dt>发生了什么</dt><dd>${val("what_happened_zh")}</dd>
      <dt>为什么值得注意</dt><dd>${val("why_matters_zh")}</dd>
      <dt>相关标的</dt><dd>${val("affected_zh")}</dd>
      <dt>风险</dt><dd>${val("risk_zh")}</dd></dl>
    ${wp ? `<div class="muted" style="font-size:12.5px;margin-bottom:6px">后续可验证的节点</div><ol class="steps">${wp}</ol>` : ""}
    <p class="board-note" style="margin-top:12px">${esc(BOARDS[ev.board]?.note || "")}</p>`;
}

export async function renderDetail(root, id) {
  root.innerHTML = `<div class="view">${back}<div class="skeleton" style="height:140px"></div></div>`;
  // Asked for alongside the event; an error or a slow answer only means the launch panels are left out.
  const leadReq = Promise.race([
    api.launchLead(id).catch(() => null),
    new Promise((resolve) => { setTimeout(() => resolve(null), LEAD_WAIT_MS); }),
  ]);
  let ev;
  try {
    ev = await api.event(id);
  } catch (err) {
    root.innerHTML = `<div class="view">${back}${err.status === 404
      ? emptyState("找不到这个事件", `事件 <code>${esc(id)}</code> 不存在，可能已被重新聚类。回到情报流重新选择。`, "search",
        '<a class="btn" href="#/">返回情报流</a>')
      : errorState(err)}</div>`;
    return;
  }
  document.title = `${ev.llm?.headline_zh || ev.title_zh || ev.title} · FirstSignal 情报雷达`;
  setChatContext({ kind: "event", id: ev.id, board: ev.board || "tech" }, ev.llm?.headline_zh || ev.title_zh || ev.title);
  back = backTo(ev.board);
  const market = ev.board && ev.board !== "tech";
  const got = market ? null : await leadReq;
  const lead = got && typeof got === "object" && got.event ? got : null;
  const right = market
    ? panel("sparkles", "事件解读", marketPanel(ev))
    : `${panel("route", "扩散时间线", timeline(ev), "UTC / 北京时间")}
        <div class="ln-slot" id="ln-brief">${lead ? briefPanel(lead) : ""}</div>
        <div class="ln-slot" id="ln-fit">${lead && lead.fit ? fitPanel(lead, true) : ""}</div>
        ${panel("sparkles", "下一步", nextSteps(ev, lead))}
        ${lead ? toolsPanel(lead, leadTools(lead)) : ""}
        ${panel("calendar", "回头看", review(ev, lead))}`;
  root.innerHTML = `<div class="view">${back}${hero(ev, lead)}
    <div class="detail-grid">
      <div class="col">
        ${panel("chart", "打分明细", bars(ev), `阈值 ${esc(ev.min_score ?? 60)}`)}
        ${panel("list", "打分依据", reasons(ev))}
        ${panel("link", "证据", evidence(ev), `${(ev.items || []).length} 条`)}
      </div>
      <div class="col">
        ${right}
      </div>
    </div></div>`;
  requestAnimationFrame(() => root.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = `${el.dataset.w}%`; }));
  if (lead) mountLaunch($(".view", root), ev, lead);
}
