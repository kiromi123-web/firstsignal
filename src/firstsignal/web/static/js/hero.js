// Board hero, after the Scrolltide "Citrine" template: live badge, sheen headline, two floating cards
// (left = today's count, right = rotating "海外 → 国内" lead card), CTAs and a source strip, over the globe video.
import { icon, srcIcon } from "./icons.js";
import { BARRIER_LABEL, BOARDS, SOURCE_ZH, esc, now, relTime } from "./util.js";
import { toggle as toggleChat } from "./chat.js";

const COPY = {
  tech: { h: ["海外先火起来的生意，", "比别人早一步看到。"],
    lede: "每小时扫一遍 Hacker News、X、GitHub、Reddit、Product Hunt，找出海外已经有人付钱、国内却还用不了或没人做的产品。",
    a: "海外 · 已经在发生", b: "国内 · 机会" },
  stocks: { h: ["公告先于新闻，", "事实先于观点。"],
    lede: "美股 8-K、港交所、巨潮资讯的一手公告，加上停牌与异动，第一时间翻译成中文。只讲事实，不给买卖建议。",
    a: "发生了什么", b: "为什么值得看" },
  crypto: { h: ["上币、漏洞、资金异动，", "第一时间落进雷达。"],
    lede: "交易所上新、安全事件、协议资金大幅流动。仅供研究，不构成任何投资建议。", a: "发生了什么", b: "为什么值得看" },
  cn: { h: ["全网在聊什么，", "哪一条能借势变现。"],
    lede: "百度、抖音、知乎、B 站、头条等热榜每小时汇总，筛出有明确消费、工具或内容需求的话题。",
    a: "热点", b: "能怎么借势" },
};

const ARROW = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>';
const PLAY = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>';
const DOWN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M6 13l6 6 6-6"/></svg>';

let timer = null;
const HAS_ICON = new Set(["hackernews", "github", "reddit", "x", "rss", "policy_watch"]);
// Sources without a drawn logo get a two-letter monogram instead of the generic link glyph.
const srcBadge = (name) => HAS_ICON.has(name) ? srcIcon(name)
  : `<b class="mono-badge">${esc((SOURCE_ZH[name] || name).replace(/[^A-Za-z0-9\u4e00-\u9fff]/g, "").slice(0, 2))}</b>`;

function copyFor(board) {
  const cust = BOARDS[board]?.custom;
  if (cust) return { h: [`${cust.name}，`, "每天替你盯着这个行业。"], lede: cust.description || `${cust.pinned ? "按设定的关键词" : "按你设定的关键词"}，每天从新闻、论坛和开源社区里捞出值得看的变化。`, a: "发生了什么", b: "为什么值得看" };
  return COPY[board] || COPY.tech;
}

function leadLines(ev, board) {
  const x = ev.llm || {};
  const top = x.headline_zh || ev.title_zh || ev.title;
  let bottom;
  if (board === "tech") {
    const zh = x.zh_check;
    const webHits = zh && zh.web && typeof zh.web.hits === "number" ? zh.web.hits : null;
    const zhNote = webHits !== null ? (webHits === 0 ? "中文网页还没出现" : `中文网页近 30 天 ${webHits} 篇`)
      : zh && typeof zh.total === "number" ? (zh.total === 0 ? "中文社区还没人讨论" : `中文社区已有 ${zh.total} 条讨论`) : "";
    bottom = x.barrier_desc_zh || BARRIER_LABEL[ev.barrier_type] || x.one_liner_zh || "";
    if (zhNote && bottom.length < 40) bottom = `${bottom}${bottom ? " · " : ""}${zhNote}`;
  } else {
    bottom = x.why_matters_zh || x.one_liner_zh || ev.gist_zh || "";
  }
  return { top, bottom: bottom || "等待 AI 研判" };
}

function leadCard(leads, board, c) {
  if (!leads.length) {
    return `<div class="hcard right"><div class="hc-label">${esc(c.a)}</div>
      <div class="hc-line">还没有过线的线索</div><div class="hc-swap"><span>${DOWN}</span></div>
      <div class="hc-label">${esc(c.b)}</div><div class="hc-line accent">下一次扫描后出现</div></div>`;
  }
  const ev = leads[0];
  const { top, bottom } = leadLines(ev, board);
  return `<a class="hcard right" id="hc-lead" href="#/event/${encodeURIComponent(ev.id)}">
    <div class="hc-rot" id="hc-rot">
      <div class="hc-head"><span class="hc-label">${esc(c.a)} · ${esc(SOURCE_ZH[ev.first_source] || ev.first_source)}</span></div>
      <div class="hc-line" id="hc-top">${esc(top)}</div>
      <div class="hc-swap"><span>${DOWN}</span></div>
      <div class="hc-label">${esc(c.b)}</div>
      <div class="hc-line accent" id="hc-bottom">${esc(bottom)}</div>
    </div>
    <div class="hc-foot"><span class="tabular" id="hc-meta">${leadMeta(ev)}</span>
      ${leads.length > 1 ? `<span class="hc-dots" id="hc-dots">${leads.map((_, i) => `<i class="${i ? "" : "on"}"></i>`).join("")}</span>` : ""}
      <span class="go">看详情<i>✓</i></span></div></a>`;
}

// Rotating lead card: candidates (stored score ≥ cand) in 按热度 order, whatever sort the feed below uses.
const hotScore = (e) => e.display_score ?? e.score;
// the card rotates in 按热度 order, so it shows the heat first and the stored score beside it
const leadMeta = (ev) => `热度 ${Math.round(hotScore(ev))} · 原分 ${Math.round(ev.score)} · ${relTime(ev.first_seen)}`;
const heroLeads = (events, cand) => events.filter((e) => e.score >= cand).sort((a, b) => hotScore(b) - hotScore(a)).slice(0, 5);

export function heroHTML(board, stats, events, sources) {
  const c = copyFor(board);
  const minScore = stats.min_score ?? 60;
  const cand = stats.candidate_score ?? minScore;
  const leads = heroLeads(events, cand);
  const dayAgo = now() - 86400e3;
  const fresh = events.filter((e) => e.score >= cand && new Date(e.first_seen).getTime() >= dayAgo).length;
  const today = stats.events_today ?? 0;
  // whole board, not just the loaded events (按热度 cuts the stale tail of the 1000)
  const hot = stats.events_above_min ?? events.filter((e) => e.score >= minScore).length;
  const active = sources.filter((s) => s.enabled);
  const stack = [...active].sort((a, b) => HAS_ICON.has(b.name) - HAS_ICON.has(a.name)).slice(0, 5);
  const when = stats.last_run_at ? `${relTime(stats.last_run_at)}更新` : "等待首次扫描";
  return `<section class="fs-hero" aria-label="${esc(BOARDS[board]?.label || "")}">
    <div class="fs-hero-bg" aria-hidden="true">
    </div>
    <div class="fs-hero-in">
      <div class="hero-badge"><span class="live-dot"></span>实时 · 正在监控 <b class="tabular">${active.length}</b> 个信源 · ${esc(when)}</div>
      <h1><span class="text-sheen">${esc(c.h[0])}</span><span class="text-sheen-accent">${esc(c.h[1])}</span></h1>
      <p class="lede">${esc(c.lede)}</p>
      <div class="hero-row">
        <div class="hcard left">
          <div class="hc-head"><span class="hc-label">24 小时内新线索</span><span class="hc-live"><span class="live-dot"></span>Live</span></div>
          <div class="hc-stat tabular">${fresh}</div>
          <div class="hc-sub">今天扫了 ${today.toLocaleString("zh-CN")} 条新动态，共 ${hot} 条值得推送</div>
          <div class="hc-stack">${stack.map((s) => `<span title="${esc(SOURCE_ZH[s.name] || s.name)}">${srcBadge(s.name)}</span>`).join("")}
            ${active.length > stack.length ? `<span class="more tabular">+${active.length - stack.length}</span>` : ""}</div>
        </div>
        <div class="hero-ctas">
          <a class="cta cta-primary" href="#feed-list" id="hero-go">看今天的线索 ${ARROW}</a>
          <button class="cta cta-ghost" type="button" id="hero-ai"><span class="play">${PLAY}</span>问问 AI</button>
        </div>
        ${leadCard(leads, board, c)}
      </div>
      <div class="hero-sources"><h3>信号来自</h3><ul>
        ${active.slice(0, 12).map((s) => `<li>${HAS_ICON.has(s.name) ? srcIcon(s.name) : '<i class="src-dot"></i>'}${esc(SOURCE_ZH[s.name] || s.name)}</li>`).join("")}
      </ul></div>
    </div>
  </section>`;
}

export function mountHero(root, board, stats, events) {
  clearInterval(timer);
  const vid = root.querySelector(".fs-hero video");
  if (vid && matchMedia("(prefers-reduced-motion: reduce)").matches) { vid.removeAttribute("autoplay"); vid.pause(); }
  root.querySelector("#hero-ai")?.addEventListener("click", () => toggleChat(true));
  root.querySelector("#hero-go")?.addEventListener("click", (e) => {
    e.preventDefault();
    root.querySelector("#kpis-slot")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  const cand = stats.candidate_score ?? stats.min_score ?? 60;
  const leads = heroLeads(events, cand);
  const card = root.querySelector("#hc-lead");
  if (!card || leads.length < 2) return;
  const c = copyFor(board);
  let i = 0, paused = false;
  card.addEventListener("mouseenter", () => { paused = true; });
  card.addEventListener("mouseleave", () => { paused = false; });
  timer = setInterval(() => {
    if (paused || !document.body.contains(card)) { if (!document.body.contains(card)) clearInterval(timer); return; }
    i = (i + 1) % leads.length;
    const ev = leads[i], rot = card.querySelector("#hc-rot");
    rot.classList.add("out");
    setTimeout(() => {
      const { top, bottom } = leadLines(ev, board);
      card.href = `#/event/${encodeURIComponent(ev.id)}`;
      rot.querySelector(".hc-label").textContent = `${c.a} · ${SOURCE_ZH[ev.first_source] || ev.first_source}`;
      card.querySelector("#hc-top").textContent = top;
      card.querySelector("#hc-bottom").textContent = bottom;
      card.querySelector("#hc-meta").textContent = leadMeta(ev);
      card.querySelectorAll("#hc-dots i").forEach((d, k) => d.classList.toggle("on", k === i));
      rot.classList.remove("out");
    }, 350);
  }, 6000);
}
