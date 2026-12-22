// 情报流 (default view): KPI strip, filter bar, event grid.
import { api } from "../api.js";
import { barrierChip, emptyState, errorState, heatTitle, miniTimeline, scoreRing, skeletons, sourceIcons } from "../components.js";
import { icon } from "../icons.js";
import { $, $$, BARRIER_HINT, BARRIER_LABEL, BOARDS, SOURCE_ZH, debounce, esc, feedQuery, fmtBJ, relTime } from "../util.js";
import { toast } from "../components.js";
import { openBoardModal } from "../boardModal.js";
import { loadMe } from "../session.js";
import { heroHTML, mountHero } from "../hero.js";
import { fitBadge, stageChip } from "../launchUi.js";
import { setChatContext } from "../chat.js";

// Filter state per board survives navigation between views.
const states = {};
let state;
let board = "tech";
let cache = { events: [], stats: null };
let sortSeq = 0;
const boardState = (b) => (states[b] ||= { threshold: null, showAll: false, barriers: new Set(), source: "", q: "", kind: "", sort: "hot" });
// 科技板块里有两类事件：具体线索（某个产品/帖子）和热门话题（同一个大产品的多条讨论合并）。
const isTopic = (e) => (e.canonical_key || "").startsWith("topic:");
const KINDS = [["", "全部"], ["lead", "具体线索"], ["topic", "热门话题"]];
// 排序：按热度 = 原分数按板块半衰期随「最后一次有新动静」衰减（服务器算，默认）；按分数 = 原分数，翻老的高分用；
// 按最新 = 首次出现时间。按热度时卡片圆环显示衰减后的「热度」分（排序就按它），旁边标原分数和研判分；其余排序显示原分数。
// 科技板块：填过「我的情况」的用户，事件上会带匹配度（fit），还可以「适合我优先」。
const SORTS = [["hot", "按热度"], ["score", "按分数"], ["new", "按最新"]];
const FIT_SORT = ["fit", "适合我优先"];
const SORT_HINT = { hot: "分数按时间衰减：越久没有新动静越靠后。圆环里是衰减后的热度分，旁边是原分数", score: "只按原分数排，老的高分线索也在前面", new: "按首次出现时间，最新的在前" };
const serverSort = (s) => (s === "fit" ? "hot" : s || "hot");
const fetchEvents = (s) => api.events(feedQuery({ board, sort: s, threshold: state.threshold, showAll: state.showAll }));
const queryKey = () => JSON.stringify(feedQuery({ board, sort: state.sort, threshold: state.threshold, showAll: state.showAll }));
const hasFit = (events) => board === "tech" && events.some((e) => e.fit);

function boardSources(stats) {
  const cust = BOARDS[board]?.custom;
  return cust ? cust.sources.map((name) => ({ name, enabled: true })) : stats.sources.filter((s) => (s.board || "tech") === board);
}

function kpis(stats, events) {
  const cust = BOARDS[board]?.custom;
  const mine = boardSources(stats);
  const enabled = mine.filter((s) => s.enabled);
  if (cust) stats = { ...stats, last_run_at: cust.last_run_at };
  // Count over the whole board (score_hist from /api/stats), not the 1000 loaded: under 按热度 the long tail of
  // old events is cut, which must not change this number. Falls back to the loaded list on older servers.
  const hist = stats.score_hist;
  const above = hist ? Object.entries(hist).reduce((n, [s, c]) => n + (+s >= state.threshold ? c : 0), 0)
    : events.filter((e) => e.score >= state.threshold).length;
  const k = (ico, label, value, sub) => `<div class="glass kpi"><div class="kpi-label">${icon(ico)}${label}</div>
    <div class="kpi-value">${value}</div><div class="kpi-sub">${sub}</div></div>`;
  return `<section class="kpis">
    ${k("bolt", "今日事件数", stats.events_today, `库中共 ${stats.events} 个已打分事件`)}
    ${k("target", `≥${state.threshold} 分卡片数`, `<span class="grad-text">${above}</span>`, `已推送情报卡 ${stats.cards} 张`)}
    ${k("layers", "信源数", `${enabled.length}<span class="muted" style="font-size:16px"> / ${mine.length}</span>`, `原始条目 ${stats.items} 条`)}
    ${k("clock", "上次运行", stats.last_run_at ? relTime(stats.last_run_at) : "从未", stats.last_run_at ? `北京时间 ${fmtBJ(stats.last_run_at)}` : "点击右上角「立即扫描」")}
  </section>`;
}

// 自建板块顶栏：关键词（AI 补充的带标记，可删）、上次搜索时间、这次新增几条。
// 常驻板块对普通用户是只读的（can_edit 为 false）：看得到关键词和上次搜索时间，没有删词、刷新、编辑。
function boardBar(b) {
  const edit = b.can_edit !== false;
  const auto = new Set(b.auto_keywords || []);
  const kw = (k, lang) => `<span class="kw${auto.has(k) ? " kw-auto" : ""}" title="${auto.has(k) ? `关键词太少时由 AI 补充的同义词${edit ? "，点 × 删除" : ""}` : ""}">${esc(k)}${
    auto.has(k) ? `<i>AI</i>${edit ? `<button type="button" class="kw-x" data-kw="${esc(k)}" data-lang="${lang}" aria-label="删除关键词 ${esc(k)}">×</button>` : ""}` : ""}</span>`;
  const kws = [...(b.keywords_zh || []).map((k) => kw(k, "zh")), ...(b.keywords_en || []).map((k) => kw(k, "en"))];
  const status = b.running ? "搜索中…" : b.last_run_at
    ? `上次搜索 <b>${relTime(b.last_run_at)}</b>（北京时间 ${fmtBJ(b.last_run_at)}）${b.last_new != null ? ` · 新增 <b>${b.last_new}</b> 条` : ""}`
    : b.pinned ? "等待首次搜索（下一轮扫描时开始）" : "首次搜索中…";
  return `<div class="board-bar"><div class="kw-list">${kws.join("")}</div>
    <div class="board-status" title="${esc(b.last_status || "")}">${status}</div>
    ${edit ? '<div class="board-acts"><button class="btn sm" type="button" id="bd-run">立即刷新</button><button class="btn sm ghost" type="button" id="bd-edit">编辑板块</button></div>' : ""}</div>`;
}

function filterBar(events) {
  const sources = [...new Set(events.flatMap((e) => e.items.map((i) => i.source)))].sort();
  const fill = state.threshold;
  return `<section class="glass filters">
    <div class="filter-row">
      <span class="filter-label">分数阈值</span>
      <div class="slider-wrap">
        <input type="range" id="f-th" min="0" max="100" step="1" value="${state.threshold}" style="--fill:${fill}%" ${state.showAll ? "disabled" : ""}>
        <span class="slider-val" id="f-th-val">${state.showAll ? "全部" : "≥" + state.threshold}</span>
      </div>
      <label class="toggle"><input type="checkbox" id="f-all" ${state.showAll ? "checked" : ""}><span class="sw"></span>显示全部</label>
    </div>
    <div class="filter-row">
      <span class="filter-label">${BOARDS[board].chipLabel}</span>
      ${BOARDS[board].chips.map((b) => `<button type="button" class="chip ${b.cls} ${state.barriers.has(b.key) ? "on" : ""}" data-b="${b.key}" title="${esc(BARRIER_HINT[b.key] || "")}">${esc(BARRIER_LABEL[b.key] || b.key)}</button>`).join("")}
    </div>
    ${board === "tech" ? `<div class="filter-row">
      <span class="filter-label">内容类型</span>
      ${KINDS.map(([k, label]) => `<button type="button" class="chip ${state.kind === k ? "on" : ""}" data-kind="${k}">${label}</button>`).join("")}
    </div>` : ""}
    <div class="filter-row">
      <span class="filter-label">排序</span>
      ${[...SORTS, ...(hasFit(events) ? [FIT_SORT] : [])].map(([k, label]) => `<button type="button" class="chip ${state.sort === k ? "on" : ""}" data-sort="${k}" title="${esc(SORT_HINT[k] || "")}">${label}</button>`).join("")}
    </div>
    <div class="filter-row">
      <span class="filter-label">信源</span>
      <select class="input" id="f-src"><option value="">全部信源</option>
        ${sources.map((s) => `<option value="${esc(s)}" ${state.source === s ? "selected" : ""}>${esc(SOURCE_ZH[s] || s)}</option>`).join("")}
      </select>
      <div class="search">${icon("search")}<input class="input" id="f-q" type="search" placeholder="搜索标题、仓库、关键词…" value="${esc(state.q)}"></div>
    </div>
  </section>`;
}

function topReasons(ev) {
  const rs = ev.reasons.filter((r) => !r.startsWith("信息差：首发距今"));
  return (rs.length >= 2 ? rs : ev.reasons).slice(0, 2);
}

// 同一厂商、都在国内用不了、最近活跃时间相差 3 天内的话题卡（GPT-6.3 Astra / Codex / Skydive…）叠成一组：
// 当前排序里最靠前的做主卡（默认按热度，即衰减后的展示分），其余收在「同类 N 条」里。各自的事件和分数不变，只是不再连着占好几格。
const FOLD_MS = 3 * 86400e3;
function foldGroups(list) {
  const out = [], leads = [];
  for (const e of list) {
    const t = Date.parse(e.last_seen || e.first_seen);
    const g = e.fold && leads.find((x) => x.ev.fold === e.fold && Math.abs(x.t - t) <= FOLD_MS);
    if (g) { g.kids.push(e); continue; }
    const entry = { ev: e, t, kids: [] };
    if (e.fold) leads.push(entry);
    out.push(entry);
  }
  return out;
}

// 按热度（含「适合我优先」，它在热度列表上再排）：圆环 = 热度分，和列表顺序一致，不会出现「低分排在高分上面」。
const showsHeat = () => serverSort(state.sort) === "hot";
const ring = (ev) => (showsHeat() ? scoreRing(ev.display_score ?? ev.score, "", "热度", heatTitle(ev)) : scoreRing(ev.score));

function scoreNote(ev) {
  const judged = ev.llm?.opportunity_score;
  const parts = [];
  if (showsHeat()) parts.push(`原分 <b>${Math.round(ev.score)}</b>`);
  if (judged !== undefined && judged !== null) parts.push(`研判 <b>${Math.round(judged)}</b>`);
  return parts.length ? `<span class="score-note" title="${esc(showsHeat() ? heatTitle(ev) : `原分 ${ev.score}`)}">${parts.join(" · ")}</span>` : "";
}

function card(ev, fold = null) {
  const below = ev.score < state.threshold;  // 显示全部时低于阈值的灰显
  const kids = fold?.kids || [];
  const toggle = kids.length ? `<button type="button" class="fold-toggle" data-fold="${esc(ev.id)}" data-label="${esc(ev.fold)} 同类 ${kids.length} 条" aria-expanded="false"
    title="${esc(kids.map((k) => k.llm?.headline_zh || k.title_zh || k.title).join("\n"))}">${esc(ev.fold)} 同类 ${kids.length} 条</button>` : "";
  return `<a class="glass ev ${below ? "below" : ""}${fold?.child ? " fold-child" : ""}" href="#/event/${encodeURIComponent(ev.id)}"${
    fold?.child ? ` data-fold-of="${esc(fold.child)}" hidden` : ""}>
    <div class="ev-top">${ring(ev)}
      <div style="min-width:0;flex:1">
        <h3 class="ev-title" title="${esc(ev.title)}">${esc(ev.llm?.headline_zh || ev.title_zh || ev.title)}${
          ev.score >= state.candScore && ev.score < state.minScore ? '<span class="cand-badge">候选</span>' : ""}</h3>
        ${(() => { const sub = ev.llm?.what_zh || ev.llm?.one_liner_zh || ev.gist_zh; return sub ? `<div class="ev-gist">${esc(sub)}</div>` : ""; })()}
        <div class="ev-meta">${barrierChip(ev.barrier_type)}${board === "tech" ? stageChip(ev.stage) + fitBadge(ev.fit) : ""}${scoreNote(ev)}
          <span>首发 <b style="color:var(--text-2);font-weight:550">${esc(SOURCE_ZH[ev.first_source] || ev.first_source)}</b> · <span title="北京时间 ${fmtBJ(ev.first_seen, true)}">${relTime(ev.first_seen)}</span></span>
        </div>
      </div>
    </div>
    <ul class="ev-reasons">${topReasons(ev).map((r) => `<li title="${esc(r)}">${esc(r)}</li>`).join("")}</ul>
    <div class="ev-foot">${miniTimeline(ev)}
      <span style="display:flex;gap:8px;align-items:center">${sourceIcons(ev.items)}<span class="muted" style="font-size:12px">${ev.items.length} 条</span></span>
    </div>${toggle}
  </a>`;
}

function applyFilters(events) {
  const q = state.q.trim().toLowerCase();
  return events.filter((e) => (state.showAll || e.score >= state.threshold)
    && (!state.barriers.size || state.barriers.has(e.barrier_type))
    && (!state.kind || board !== "tech" || (state.kind === "topic") === isTopic(e))
    && (!state.source || e.items.some((i) => i.source === state.source))
    && (!q || (e.title + " " + (e.llm?.headline_zh || "") + " " + (e.title_zh || "") + " " + (e.gist_zh || "") + " " + e.items.map((i) => i.title).join(" ")).toLowerCase().includes(q)));
}

/** Server order (hot / score / new) is kept as is. 「适合我优先」: fit score first, then the event score;
 * events without a fit keep their order at the end. */
function applySort(list) {
  if (state.sort !== "fit" || !hasFit(cache.events)) return list;
  const fit = (e) => (typeof e.fit?.score === "number" ? e.fit.score : -1);
  return [...list].sort((a, b) => fit(b) - fit(a) || b.score - a.score);
}

// 问问 AI 看到的板块前 30 条 = 用户屏幕上的顺序和阈值（「适合我优先」是按人算的，AI 那边按热度）。
function shareChatContext() {
  setChatContext({ kind: "board", board, sort: serverSort(state.sort), min_score: state.showAll ? 0 : state.threshold },
    `${BOARDS[board]?.label || "板块"}情报流`);
}

function renderList(root) {
  shareChatContext();
  const { events, stats } = cache;
  const list = applySort(applyFilters(events));
  $("#kpis-slot", root).innerHTML = kpis(stats, events);
  const folded = list.length - foldGroups(list).length;
  const meta = `显示 ${list.length} / 共 ${events.length} 个事件${folded ? `（${folded} 条同厂商话题已叠起）` : ""}${state.showAll ? "" : ` · 阈值 ≥ ${state.threshold}`}`;
  let body;
  if (!events.length) {
    body = emptyState(`${BOARDS[board].label}板块还没有事件`, BOARDS[board].empty, "radar");
  } else if (!list.length && !state.showAll && events.some((e) => e.score < state.threshold)) {
    const best = Math.max(...events.map((e) => e.score));
    body = emptyState("还没有超过阈值的信号 — 降低阈值看看候选",
      `当前最高分 ${best.toFixed(1)}，阈值 ${state.threshold}。高价值信号本来就稀少，宁缺毋滥。`, "target",
      '<button class="btn" type="button" id="show-all">显示全部候选</button>');
  } else if (!list.length) {
    body = emptyState("没有匹配的事件", "换个关键词，或清空门槛类型 / 信源筛选。", "search");
  } else {
    const groups = foldGroups(list);
    body = `<div class="grid">${groups.map((g) => card(g.ev, g) + g.kids.map((k) => card(k, { child: g.ev.id })).join("")).join("")}</div>`;
  }
  const note = BOARDS[board].note ? `<div class="board-note">${esc(BOARDS[board].note)}</div>` : "";
  $("#list-slot", root).innerHTML = `${note}<div class="result-meta">${meta}</div>${body}`;
  $("#show-all", root)?.addEventListener("click", () => {
    state.showAll = true; mountFilters(root);
    if (serverSort(state.sort) === "new") reload(root); else renderList(root);
  });
  $$(".fold-toggle", root).forEach((b) => b.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation();  // the toggle sits inside the lead card's link
    const open = b.getAttribute("aria-expanded") !== "true";
    b.setAttribute("aria-expanded", String(open));
    $$(`[data-fold-of="${CSS.escape(b.dataset.fold)}"]`, root).forEach((c) => { c.hidden = !open; });
    b.textContent = open ? "收起同类" : `${b.dataset.label}`;
  }));
}

function mountFilters(root) {
  $("#filters-slot", root).innerHTML = filterBar(cache.events);
  const th = $("#f-th", root);
  th.addEventListener("input", () => {
    state.threshold = +th.value;
    th.style.setProperty("--fill", `${th.value}%`);
    $("#f-th-val", root).textContent = "≥" + th.value;
    if (serverSort(state.sort) === "new") reloadSoon(root); else renderList(root);  // 按最新 filters on the server
  });
  $("#f-all", root).addEventListener("change", (e) => {
    state.showAll = e.target.checked; mountFilters(root);
    if (serverSort(state.sort) === "new") reload(root); else renderList(root);
  });
  $$("[data-b]", root).forEach((b) => b.addEventListener("click", () => {
    const k = b.dataset.b;
    state.barriers.has(k) ? state.barriers.delete(k) : state.barriers.add(k);
    b.classList.toggle("on");
    renderList(root);
  }));
  $$("[data-kind]", root).forEach((b) => b.addEventListener("click", () => {
    state.kind = b.dataset.kind;
    $$("[data-kind]", root).forEach((x) => x.classList.toggle("on", x === b));
    renderList(root);
  }));
  $$("[data-sort]", root).forEach((b) => b.addEventListener("click", () => {
    const before = queryKey();
    state.sort = b.dataset.sort;
    $$("[data-sort]", root).forEach((x) => x.classList.toggle("on", x === b));
    // limit 1000 is cut after the server sorts, so another order needs another fetch (tech has >10k events)
    if (queryKey() === before) renderList(root); else reload(root);
  }));
  $("#f-src", root).addEventListener("change", (e) => { state.source = e.target.value; renderList(root); });
  $("#f-q", root).addEventListener("input", debounce((e) => { state.q = e.target.value; renderList(root); }, 200));
}

/** Refetch the list for the current sort / threshold; stale responses (another click, another board) are dropped. */
async function reload(root) {
  const seq = ++sortSeq, b0 = board;
  $("#list-slot", root).innerHTML = skeletons();
  try {
    const ev = await fetchEvents(state.sort);
    if (seq !== sortSeq || board !== b0) return;
    cache = { ...cache, events: ev.events };
    renderList(root);
  } catch (err) {
    if (seq === sortSeq) $("#list-slot", root).innerHTML = errorState(err);
  }
}
const reloadSoon = debounce((root) => reload(root), 300);  // slider drags fire many input events

export async function renderFeed(root, b = "tech") {
  board = BOARDS[b] ? b : "tech";
  state = boardState(board);
  sortSeq++;  // a sort refetch still in flight for the previous view must not land here
  root.innerHTML = `<div class="view"><div id="mast-slot"></div><div id="kpis-slot"></div><div id="filters-slot"></div>
    <div id="list-slot">${skeletons()}</div></div>`;
  try {
    // 按最新 needs the threshold for the request; on a board's first visit it only comes with stats
    const needStats = state.threshold === null && serverSort(state.sort) === "new";
    let [stats, ev] = await Promise.all([api.stats({ board }), needStats ? null : fetchEvents(state.sort)]);
    if (state.threshold === null) {
      const base = Math.round(stats.candidate_score ?? stats.min_score ?? 60);
      state.threshold = board === "tech" ? base : Math.min(base, 40);  // market boards: show more by default
      // 自建板块条目少、分数普遍不高：默认全部显示（按分数排），阈值只用来把低分的灰显
      if (BOARDS[board]?.custom) state.showAll = true;
    }
    if (needStats) ev = await fetchEvents(state.sort);
    state.minScore = stats.min_score ?? 60;
    state.candScore = stats.candidate_score ?? state.minScore;
    cache = { stats, events: ev.events };
    const cust0 = BOARDS[board]?.custom;
    const st0 = cust0 ? { ...stats, last_run_at: cust0.last_run_at } : stats;
    $("#mast-slot", root).innerHTML = heroHTML(board, st0, ev.events, boardSources(stats)) + (cust0 ? boardBar(cust0) : "");
    mountHero(root, board, st0, ev.events);
    const cust = BOARDS[board]?.custom;
    if (cust && cust.can_edit !== false) {
      $("#bd-edit", root).onclick = () => openBoardModal(cust);
      root.querySelectorAll(".kw-x").forEach((x) => { x.onclick = async () => {
        const lang = x.dataset.lang === "zh" ? "keywords_zh" : "keywords_en";
        x.disabled = true;
        try {
          await api.boardUpdate(cust.id, { [lang]: (cust[lang] || []).filter((k) => k !== x.dataset.kw) });
          await loadMe(); dispatchEvent(new Event("fs-boards-changed"));
        } catch (err) { toast("删除失败", err.message, "err"); x.disabled = false; }
      }; });
      $("#bd-run", root).onclick = async (e) => {
        e.target.disabled = true;
        try { await api.boardRun(cust.id); toast("已开始采集", "1–3 分钟后刷新页面查看", "info"); }
        catch (err) { toast("无法刷新", err.message, "err"); e.target.disabled = false; }
      };
    }
    if (cust && (cust.running || !cust.last_run_at)) setTimeout(async () => { await loadMe(); if (location.hash.includes(`/b/${cust.id}`)) dispatchEvent(new Event("fs-boards-changed")); }, 20000);
    mountFilters(root);
    renderList(root);
  } catch (err) {
    root.innerHTML = errorState(err);
  }
}
