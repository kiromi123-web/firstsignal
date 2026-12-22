// Motion: staggered scroll reveal, number count-up, headline ticker. All respect prefers-reduced-motion.
import { esc } from "./util.js";

const reduced = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
let io;

/** Fade/clip cards in as they enter the viewport, staggered by column position. */
export function reveal(root, selector = ".ev, .kpis, .masthead, .panel, .hero, .filters") {
  const els = [...root.querySelectorAll(selector)];
  if (reduced() || !("IntersectionObserver" in window)) return;
  io?.disconnect();
  io = new IntersectionObserver((entries) => {
    for (const e of entries) if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); }
  }, { rootMargin: "0px 0px -6% 0px", threshold: 0.06 });
  let row = 0;
  els.forEach((el, i) => {
    el.classList.add("reveal");
    const top = el.getBoundingClientRect().top;
    row = top < innerHeight ? i : row;
    el.style.setProperty("--d", `${Math.min(8, i % 6) * 70}ms`);
    io.observe(el);
  });
}

/** Count numbers up (e.g. KPI values) from 0 with an ease-out curve. */
export function countUp(root, selector = ".kpi-value") {
  if (reduced()) return;
  root.querySelectorAll(selector).forEach((el) => {
    const target = el.querySelector(".grad-text") || el;
    const m = target.textContent.trim().match(/^(\d+)(.*)$/);
    if (!m || target.children.length) return;
    const to = +m[1], suffix = m[2], t0 = performance.now(), dur = 1100;
    const tick = (t) => {
      const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 4);
      target.textContent = `${Math.round(to * e)}${suffix}`;
      if (p < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
}

/** Top-of-page marquee of the hottest headlines on the board the user is looking at.
 * Follows the selected board (科技 / 国内 / 股票 / 加密 / 自建 u:<id>); called on every route change and
 * only reloads when the board changes. With nothing above 55 it steps the bar down (40, then 25) and
 * hides when even that leaves fewer than 3 headlines. Across all boards stocks always outscored the rest,
 * so a board-blind ticker was a stock ticker. Order = the feed's default 按热度 (server-side time decay); the
 * 55/40/25 floor still applies to the stored score. */
const TICKER_STEPS = [55, 40, 25];
const TICKER_MIN = 3;
let tickerBoard = null, tickerSeq = 0;

export async function mountTicker(api, board = "tech", label = "") {
  const host = document.getElementById("ticker");
  if (!host || board === tickerBoard) return;
  tickerBoard = board;
  const seq = ++tickerSeq;
  try {
    const r = await api.events({ board, min_score: TICKER_STEPS[TICKER_STEPS.length - 1], limit: 60, sort: "hot" });
    if (seq !== tickerSeq) return;  // the user switched boards while this was loading
    const ranked = r.events;  // already in 按热度 order
    const floor = TICKER_STEPS.find((t) => ranked.filter((e) => e.score >= t).length >= TICKER_MIN);
    const items = floor === undefined ? [] : ranked.filter((e) => e.score >= floor).slice(0, 18);
    if (!items.length) { host.hidden = true; host.innerHTML = ""; return; }
    // in 按热度 order, so the number is the heat (decayed score), not the stored score
    const html = items.map((e) => `<a href="#/event/${encodeURIComponent(e.id)}" title="原分 ${Math.round(e.score)}"><b>${Math.round(e.display_score ?? e.score)}</b>${
      esc(e.llm?.headline_zh || e.title_zh || e.title)}<i>${esc(label)}</i></a>`).join("");
    host.hidden = false;
    host.dataset.board = board;
    host.innerHTML = `<div class="ticker-track" style="--ticker-dur:${Math.max(40, items.length * 7)}s">${html}${html}</div>`;
  } catch {
    if (seq === tickerSeq) { host.hidden = true; host.innerHTML = ""; tickerBoard = null; }
  }
}
