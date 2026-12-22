// Shared UI pieces rendered as HTML strings.
import { icon, srcIcon } from "./icons.js";
import { BARRIER_HINT, BARRIER_LABEL, SOURCE_ZH, barrierCls, esc, scoreCls, stages } from "./util.js";

/** `label`: a word under the number (「热度」 when the ring shows the decayed score); `title`: the tooltip. */
export function scoreRing(score, size = "", label = "", title = "") {
  const r = 22, c = 2 * Math.PI * r;
  const off = c * (1 - Math.max(0, Math.min(100, score)) / 100);
  return `<div class="ring ${size} score ${scoreCls(score)}${label ? " has-lbl" : ""}" title="${esc(title || `${score} 分`)}">
    <svg viewBox="0 0 54 54"><circle class="track" cx="27" cy="27" r="${r}" fill="none" stroke-width="4.5"/>
    <circle class="bar" cx="27" cy="27" r="${r}" fill="none" stroke-width="4.5" stroke-linecap="round"
      stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${off.toFixed(2)}"/></svg>
    <div class="num">${Math.round(score)}</div>${label ? `<div class="lbl">${esc(label)}</div>` : ""}</div>`;
}

/** 按热度 shows the decayed score; this says how it came from the stored one. */
export function heatTitle(ev) {
  const hot = ev.display_score ?? ev.score;
  const hours = ev.last_active ? Math.max(0, (Date.now() - new Date(ev.last_active).getTime()) / 3600e3) : null;
  const factor = ev.score > 0 ? hot / ev.score : 1;
  return `热度 ${Math.round(hot)} = 原分 ${Math.round(ev.score)} × ${factor.toFixed(2)}` +
    (hours === null ? "" : `（${Math.round(hours)} 小时没有新动静${ev.half_life_h ? `，每 ${Math.round(ev.half_life_h)} 小时减半` : ""}）`);
}

export const barrierChip = (t) => `<span class="chip ${barrierCls(t)}" title="${esc(BARRIER_HINT[t] || "")}">${esc(BARRIER_LABEL[t] || t || "无")}</span>`;

export const scoreBadge = (s) => `<span class="badge score ${scoreCls(s)}">${Math.round(s)} 分</span>`;

export const sourceIcon = (s) =>
  `<span class="src-ico ${esc(s)}" title="${esc(SOURCE_ZH[s] || s)}">${srcIcon(s)}</span>`;

export function sourceIcons(items) {
  const uniq = [...new Set((items || []).map((it) => it.source))];
  return `<span class="src-icons">${uniq.map(sourceIcon).join("")}</span>`;
}

/** Mini 扩散时间线: 事实 → 一手 → 扩散 → 中文. */
export function miniTimeline(ev) {
  const st = stages(ev);
  const firstTs = st.filter((s) => s.ts).map((s) => s.ts).sort()[0];
  const html = st.map((s, i) => {
    const cls = s.ts ? (s.ts === firstTs ? "dot first" : "dot on") : "dot";
    const line = i ? `<span class="dot-line ${s.ts ? "on" : ""}"></span>` : "";
    return `${line}<span class="${cls}" title="${s.label}${s.ts ? "" : "（尚未出现）"}"></span>`;
  }).join("");
  const labels = st.map((s) => `<span style="${s.ts ? "color:var(--text-2)" : ""}">${s.label}</span>`).join("");
  return `<div class="dots" title="扩散时间线">${html}<span class="dots-label">${labels}</span></div>`;
}

export function emptyState(title, body = "", ico = "radar", action = "") {
  return `<div class="glass empty"><div class="empty-ico">${icon(ico)}</div>
    <h3>${esc(title)}</h3>${body ? `<p>${body}</p>` : ""}${action}</div>`;
}

export function errorState(err) {
  return emptyState("加载失败", `${esc(err.message || err)} — 确认服务仍在运行后刷新页面。`, "alert");
}

export function skeletons(n = 6) {
  return `<div class="grid">${Array.from({ length: n }, () => '<div class="skeleton"></div>').join("")}</div>`;
}

export function toast(title, body = "", kind = "info", ms = 4200) {
  const box = document.getElementById("toasts");
  const ico = kind === "ok" ? "check" : kind === "err" ? "x" : "info";
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.innerHTML = `${icon(ico)}<div><div class="t-title">${esc(title)}</div>${body ? `<div class="t-body">${esc(body)}</div>` : ""}</div>`;
  box.appendChild(el);
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, ms);
}
