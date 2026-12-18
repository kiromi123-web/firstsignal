// Entry point: session gate, dynamic nav, hash router, scan button, footer meta.
import { api } from "./api.js";
import { emptyState, toast } from "./components.js";
import { hydrateIcons } from "./icons.js";
import { $, $$, BOARDS, esc, fmtBJ, relTime } from "./util.js";
import { renderFeed } from "./views/feed.js";
import { renderDetail } from "./views/detail.js";
import { renderPolicy } from "./views/policy.js";
import { renderSources } from "./views/sources.js";
import { renderFollow } from "./views/follow.js";
import { renderPicks } from "./views/picks.js";
import { renderProjects } from "./views/projects.js";
import { initChat, setChatContext } from "./chat.js";
import { countUp, mountTicker, reveal } from "./motion.js";
import { boardAllowed, getMe, isAdmin, loadMe } from "./session.js";
import { openBoardModal } from "./boardModal.js";

const app = $("#app");
const btn = $("#run-btn");
const POLL_MS = 1500;
const BASE_TITLE = document.title;
const ROUTE_OF = { tech: "#/", cn: "#/cn", stocks: "#/stocks", crypto: "#/crypto" };
let renderSeq = 0;

function parseRoute() {
  const path = (location.hash || "#/").replace(/^#/, "") || "/";
  const m = path.match(/^\/event\/([^/?]+)/);
  if (m) return { name: "detail", nav: sessionStorage.getItem("fs-board") || "tech", id: decodeURIComponent(m[1]) };
  const b = path.match(/^\/b\/(\d+)/);
  if (b) return { name: "feed", nav: `u:${b[1]}`, board: `u:${b[1]}` };
  if (path.startsWith("/policy")) return { name: "policy", nav: "policy" };
  if (path.startsWith("/follow")) return { name: "follow", nav: "follow" };
  if (path.startsWith("/picks")) return { name: "picks", nav: "picks" };
  if (path.startsWith("/projects")) return { name: "projects", nav: "projects" };
  if (path.startsWith("/sources")) return { name: "sources", nav: "sources" };
  for (const k of ["stocks", "cn", "crypto"]) if (path.startsWith(`/${k}`)) return { name: "feed", nav: k, board: k };
  if (path === "/" || path === "") return { name: "feed", nav: "tech", board: "tech" };
  return { name: "notfound", nav: "" };
}

function buildNav() {
  const me = getMe();
  const builtin = (me.boards || []).map((b) => `<a href="${esc(ROUTE_OF[b.id])}" data-route="${esc(b.id)}">${esc(b.label)}</a>`);
  const locked = (me.locked_boards || []).map((b) => `<a class="locked" href="${esc(ROUTE_OF[b.id])}" data-route="${esc(b.id)}" title="未启用">${esc(b.label)}</a>`);
  const custom = (me.custom_boards || []).map((b) => `<a class="custom" href="#/b/${encodeURIComponent(b.id)}" data-route="${esc(b.board)}" title="${esc(b.description || "")}">${esc(b.name)}</a>`);
  const launch = [`<a href="#/picks" data-route="picks">本周精选</a>`, `<a href="#/projects" data-route="projects">我的项目</a>`];
  // 政策页监控是运维视图（快照、原始差异、解读结论），只给管理员；用户在情报流里看到的是读懂之后的变更。
  const tools = [`<a href="#/follow" data-route="follow">博主跟踪</a>`, ...(isAdmin() ? [`<a href="#/policy" data-route="policy">政策页监控</a>`, `<a href="#/sources" data-route="sources">信源</a>`] : [])];
  $("#nav").innerHTML = [...builtin, ...locked, '<span class="nav-sep"></span>', ...custom,
    `<button type="button" class="nav-add" id="nav-add" title="新建自建板块">＋ 新建板块</button>`, '<span class="nav-sep"></span>', ...launch,
    '<span class="nav-sep"></span>', ...tools].join("");
  $("#nav-add").onclick = () => openBoardModal();
  btn.style.display = isAdmin() ? "" : "none";
  $("#acct").innerHTML = "";  // single-user edition: no account menu
}

function lockedView(board) {
  const label = (getMe().locked_boards || []).find((b) => b.id === board)?.label || "这个板块";
  return `<div class="view">${emptyState(`「${esc(label)}」未启用`, "这个板块在当前部署里没有启用。", "shield")}</div>`;
}

async function render() {
  const seq = ++renderSeq;
  const route = parseRoute();
  $$("#nav [data-route]").forEach((a) => {
    const on = a.dataset.route === route.nav || (route.nav === "admin" && false);
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  window.scrollTo({ top: 0 });
  document.title = BASE_TITLE;
  // 顶部弹幕条跟着当前板块走；详情页和工具页沿用最近看过的板块
  const tb = route.name === "feed" ? route.board : sessionStorage.getItem("fs-board") || "tech";
  if (boardAllowed(tb)) mountTicker(api, tb, BOARDS[tb]?.label || "");
  try {
    if (route.name === "feed") {
      if (!boardAllowed(route.board)) { app.innerHTML = lockedView(route.board); setChatContext(null, ""); return; }
      sessionStorage.setItem("fs-board", route.board);
      setChatContext({ kind: "board", board: route.board }, `${BOARDS[route.board]?.label || "板块"}情报流`);
      await renderFeed(app, route.board);
    } else if (route.name === "detail") {
      await renderDetail(app, route.id);  // sets its own chat context
    } else {
      setChatContext(null, "");
      if (route.name === "policy" && isAdmin()) await renderPolicy(app);
      else if (route.name === "follow") await renderFollow(app);
      else if (route.name === "picks") await renderPicks(app);
      else if (route.name === "projects") await renderProjects(app);
      else if (route.name === "sources" && isAdmin()) await renderSources(app);
      else app.innerHTML = emptyState("页面不存在", '<a class="link" href="#/">返回情报流</a>', "alert");
    }
  } finally {
    if (seq === renderSeq) { hydrateIcons(app); reveal(app); countUp(app, ".kpi-value, .hc-stat"); }
  }
}

async function refreshFooter() {
  try {
    const s = await api.stats();
    const last = s.last_run_at ? `上次运行 ${relTime(s.last_run_at)}（北京时间 ${fmtBJ(s.last_run_at)}）` : "尚未运行";
    $("#footer-meta").textContent = `${s.events} 个事件 · ${s.items} 条原始条目 · ${last}`;
    return s;
  } catch {
    $("#footer-meta").textContent = "";
    return null;
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function setBusy(on) {
  btn.classList.toggle("loading", on);
  btn.disabled = on;
  $(".btn-label", btn).textContent = on ? "扫描中…" : "立即扫描";
}

async function pollRun(id) {
  setBusy(true);
  try {
    for (;;) {
      await sleep(POLL_MS);
      let rec;
      try { rec = await api.runStatus(id); } catch (err) {
        if (err.status === 404) throw err;
        continue; // transient network error: keep polling
      }
      if (rec.status === "running") continue;
      if (rec.status === "failed") {
        toast("扫描失败", rec.error || "未知错误", "err", 8000);
      } else {
        const st = rec.stats || {};
        const items = Object.values(st.items || {}).reduce((a, b) => a + (b || 0), 0);
        const mk = Object.values(st.boards || {}).reduce((a, b) => a + (b.above_min || 0), 0);
        toast("扫描完成", `抓取 ${items} 条 · 科技 ${st.above_min ?? 0} / 其他板块 ${mk} 个超过阈值`, "ok");
      }
      return;
    }
  } catch (err) {
    toast("无法获取运行状态", err.message || String(err), "err");
  } finally {
    setBusy(false);
    await refreshFooter();
    await render();
  }
}

async function startRun() {
  if (btn.disabled) return;
  setBusy(true);
  try {
    const r = await api.run();
    toast(r.started ? "扫描已开始" : "已有扫描在进行", r.started ? "抓取信源并打分，通常需要几分钟。" : "等待当前运行结束…", "info");
    await pollRun(r.run_id);
  } catch (err) {
    setBusy(false);
    toast("无法启动扫描", err.message || String(err), "err");
  }
}

async function init() {
  hydrateIcons(document);
  let me;
  try { me = await loadMe(); } catch (err) {
    app.innerHTML = emptyState("服务不可达", esc(err.message || ""), "alert"); return;
  }
  if (!me) { app.innerHTML = emptyState("服务不可达", "", "alert"); return; }
  buildNav();
  hydrateIcons(document);
  initChat().then(() => hydrateIcons(document));
  $("#theme-btn")?.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("fs-theme", next);
    document.querySelector('meta[name="theme-color"]').content = next === "dark" ? "#030402" : "#f5f6f8";
  });
  btn.addEventListener("click", startRun);
  window.addEventListener("hashchange", render);
  addEventListener("fs-boards-changed", () => { buildNav(); render(); });
  render();
  if (isAdmin()) {
    const s = await refreshFooter();
    if (s && s.running_run_id) pollRun(s.running_run_id); // resume a run started elsewhere
    setInterval(refreshFooter, 60e3);
  }
}

init();
