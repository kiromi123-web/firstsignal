// 本周精选: the few leads worth acting on this week, each written up as a brief; below it, the 回头看 record.
import { api } from "../api.js";
import { emptyState, errorState, scoreRing, skeletons } from "../components.js";
import { icon } from "../icons.js";
import { $, $$, esc, fmtBJ, relTime } from "../util.js";
import {
  FIT_HINT, FIT_NEEDS_BRIEF, REVIEW_NOTE, bindLaunchActions, briefBlock, dayLabel, fitBadge, fitReasons, hasProfile, isDate, isNum,
  projectButton, stageChip, thenNow, verdictChip,
} from "../launchUi.js";

const DAYS = 7, LIMIT = 3, TRACK_LIMIT = 50;
const CLAIM_ZH = { 已核实: "收入已核实", 自述未核实: "收入是作者自己说的，没核实", 无收入数据: "没有收入数据" };
const onPage = () => location.hash.startsWith("#/picks");
const settle = (p) => p.then((value) => ({ value }), (error) => ({ error }));

const head = () => `<header class="ln-head">
  <div class="eyebrow">本周精选</div>
  <h1><span class="text-sheen">这周最值得动手的几条线索</span></h1>
  <p>每周只挑最值得动手的几条，每条写成一份能照着做的简报。</p></header>`;

function fitBlock(lead, hasProf) {
  if (lead.fit) {
    return `<details class="fit-det"><summary>${fitBadge(lead.fit)}<span class="fit-more">看原因</span></summary>${fitReasons(lead.fit)}</details>`;
  }
  // no fit: either nothing was filled in yet, or there is no brief to compare against
  if (hasProf === false || (hasProf === null && lead.brief)) return `<p class="fit-hint">${icon("target")}${FIT_HINT}</p>`;
  if (hasProf && !lead.brief && lead.brief_status !== "blocked") return `<p class="fit-hint muted">${FIT_NEEDS_BRIEF}</p>`;
  return "";
}

function pickCard(lead, i, hasProf) {
  const ev = lead.event;
  const id = String(ev.id);
  const href = esc(`#/event/${encodeURIComponent(id)}`);
  const title = ev.headline || ev.title || "（没有标题）";
  const claim = ev.claim_status ? (Object.prototype.hasOwnProperty.call(CLAIM_ZH, ev.claim_status) ? CLAIM_ZH[ev.claim_status] : ev.claim_status) : "";
  const meta = [
    isDate(ev.first_seen) ? `<span title="北京时间 ${esc(fmtBJ(ev.first_seen, true))}">${esc(relTime(ev.first_seen))}发现</span>` : "",
    claim ? `<span>${esc(claim)}</span>` : "",
  ].join("");
  return `<article class="glass pick" data-lead="${esc(id)}" data-idx="${i}">
    <header class="pick-head">${isNum(ev.score) ? scoreRing(ev.score) : ""}
      <div class="pick-main">
        <div class="pick-rank">精选第 ${i + 1} 条</div>
        <h2 class="pick-title"><a href="${href}">${esc(title)}</a></h2>
        ${ev.headline && ev.title && ev.headline !== ev.title ? `<div class="pick-orig muted">原文：${esc(ev.title)}</div>` : ""}
        ${ev.one_liner_zh ? `<p class="pick-liner">${esc(ev.one_liner_zh)}</p>` : ""}
        <div class="pick-tags">${stageChip(lead.stage)}${meta}</div>
        ${fitBlock(lead, hasProf)}
      </div>
    </header>
    <div class="pick-brief">${briefBlock(lead, { steps: ev.next_steps })}</div>
    <footer class="pick-foot">${projectButton(id, lead.project)}<a class="link" href="${href}">看详情</a></footer>
  </article>`;
}

function trackRow(r) {
  const title = r.title || r.event_id || "（没有标题）";
  const name = r.event_id ? `<a class="link" href="${esc(`#/event/${encodeURIComponent(r.event_id)}`)}">${esc(title)}</a>` : esc(title);
  const sub = [
    isDate(r.first_seen) ? `${esc(fmtBJ(r.first_seen, true).slice(0, 10))} 发现` : "",
    isNum(r.score) ? `${esc(+r.score.toFixed(1))} 分` : "",
  ].filter(Boolean).join(" · ");
  return `<tr>
    <td class="trk-title">${name}${sub ? `<div class="trk-sub muted">${sub}</div>` : ""}</td>
    <td data-th="第几天回看"><div class="trk-v">${dayLabel(r)}${isDate(r.ts) ? `<div class="trk-sub muted" title="北京时间 ${esc(fmtBJ(r.ts, true))}">${esc(relTime(r.ts))}</div>` : ""}</div></td>
    <td data-th="当时 → 现在"><div class="trk-v">${thenNow(r)}</div></td>
    <td data-th="结论"><div class="trk-v">${verdictChip(r.verdict) || '<span class="muted">—</span>'}</div></td>
    <td data-th="收藏 / 出单"><div class="trk-v">${esc(isNum(r.saved) ? r.saved : 0)} 人收藏 · ${esc(isNum(r.won) ? r.won : 0)} 人出单</div></td>
  </tr>`;
}

function trackSection(res) {
  const top = `<div class="ln-sec-head"><h2 class="ln-h2">回头看</h2>
    <p>挑出来的线索，过几天会再回头看一眼：国内有没有人跟上，当时的判断准不准。</p></div>`;
  if (res.error) return `<section class="ln-track">${top}${errorState(res.error)}</section>`;
  const d = res.value && typeof res.value === "object" ? res.value : {};
  const s = d.summary && typeof d.summary === "object" ? d.summary : {};
  const rows = (Array.isArray(d.rows) ? d.rows : []).filter((r) => r && typeof r === "object");
  const kpi = (label, v, sub) => `<div class="glass kpi"><div class="kpi-label">${label}</div>
    <div class="kpi-value">${isNum(v) ? esc(v) : "—"}</div><div class="kpi-sub">${sub}</div></div>`;
  const body = rows.length
    ? `<div class="glass trk"><div class="table-wrap"><table class="tbl trk-tbl">
        <thead><tr><th>线索</th><th>第几天回看</th><th>当时 → 现在（V2EX 帖子 · 全网中文网页）</th><th>结论</th><th>收藏 / 出单</th></tr></thead>
        <tbody>${rows.map(trackRow).join("")}</tbody></table></div></div>`
    : '<div class="glass ln-none">线索满 3 天、7 天、30 天时会自动回看一次，目前还没有到期的。</div>';
  return `<section class="ln-track">${top}
    <section class="kpis">
      ${kpi("回看过的线索", s.reviewed, isNum(s.baseline_only) && s.baseline_only > 0
        ? `其中 ${esc(s.baseline_only)} 条是第一次查，只记了基准` : "满 3 天、7 天、30 天各看一次")}
      ${kpi("窗口还开着", s.still_open, "帖子数没怎么涨")}
      ${kpi("已有人跟进", s.followed, "已经有人在聊、在做")}
      ${kpi("已经拥挤", s.crowded, "相关帖子已经很多")}
    </section>
    ${body}
    <p class="ln-fine">${REVIEW_NOTE}</p></section>`;
}

export async function renderPicks(root) {
  root.innerHTML = `<div class="view launch">${head()}${skeletons(2)}</div>`;
  const [picksR, trackR, hasProf] = await Promise.all([
    settle(api.launchPicks({ days: DAYS, limit: LIMIT })),
    settle(api.launchTrack({ limit: TRACK_LIMIT })),
    hasProfile(),
  ]);
  if (!onPage()) return;

  const leads = new Map();
  const got = picksR.value && Array.isArray(picksR.value.picks) ? picksR.value.picks : [];
  got.filter((l) => l && l.event && l.event.id !== null && l.event.id !== undefined).forEach((l) => leads.set(String(l.event.id), l));
  const days = isNum(picksR.value?.days) ? picksR.value.days : DAYS;
  let picksHtml;
  if (picksR.error) {
    picksHtml = errorState(picksR.error);
  } else if (!leads.size) {
    picksHtml = emptyState("这周还没有挑出来的线索",
      `最近 ${esc(days)} 天里没有够格的。可以先去<a class="link" href="#/">情报流</a>逛逛，看中哪条，点进去就能加入「我的项目」。`, "target");
  } else {
    picksHtml = `<div class="picks">${[...leads.values()].map((l, i) => pickCard(l, i, hasProf)).join("")}</div>`;
  }
  root.innerHTML = `<div class="view launch">${head()}${picksHtml}${trackSection(trackR)}</div>`;

  const view = $(".view", root);
  bindLaunchActions(view, {
    onBrief: async (id, brief) => {
      let lead = null;
      try { lead = await api.launchLead(id); } catch { /* keep the card we already have */ }
      if (!lead || !lead.event || String(lead.event.id) !== id) lead = { ...leads.get(id) };
      if (!lead.event) return;
      if (!lead.brief && lead.brief_status !== "blocked") { lead.brief = brief; lead.brief_status = "ready"; }
      leads.set(id, lead);
      const card = $$(".pick", view).find((el) => el.dataset.lead === id);
      if (card) card.outerHTML = pickCard(lead, +card.dataset.idx || 0, hasProf);
    },
    onProject: (id, p) => { const lead = leads.get(id); if (lead) lead.project = p || {}; },
  });
}
