// 政策监控: watched official pages, last check, baseline/changed status, line diffs.
import { api } from "../api.js";
import { emptyState, errorState, skeletons } from "../components.js";
import { icon } from "../icons.js";
import { $$, esc, fmtBJ, fmtNum, relTime, safeUrl } from "../util.js";

const STATUS = {
  baseline: ["st-ok", "基线已建立"],
  pending: ["st-off", "尚未抓取"],
};

// 页面文本变了不等于规则变了：以解读结论为准（read = 最新一次变动的结论，null = 还没读）。
function statusOf(p) {
  if (p.last_check_status === "error") return ["st-err", "抓取失败"];
  if (p.status !== "changed") return STATUS[p.status] || ["st-off", esc(p.status)];
  if (!p.read) return ["st-off", "有变动 · 待解读"];
  return p.read.substantive ? ["st-warn", "规则有变"] : ["st-ok", "仅页面噪音"];
}

const READERS = { llm: "模型解读", keywords: "关键词判断", rule: "规则判断" };

function verdictBody(p) {
  const r = p.read;
  const past = (p.changes || []).filter((c) => !r || c.ts !== r.ts);
  const one = (c) => `<div class="pol-read"><b>${esc(c.title_zh || "页面变更")}</b>
    <span class="muted">${esc(c.kind || "")} · 北京时间 ${fmtBJ(c.ts)}${c.confidence ? ` · 把握${esc(c.confidence)}` : ""}</span>
    <div>${esc(c.what_zh || "")}</div>${c.impact_zh ? `<div class="muted">对国内使用者：${esc(c.impact_zh)}</div>` : ""}</div>`;
  let now = "";
  if (r && r.substantive) now = one(r);
  else if (r) now = `<div class="pol-read"><span class="muted">最新一次变动 · ${READERS[r.reader] || esc(r.reader || "")}：</span>${esc(r.what_zh || "未发现规则变化")}${r.demoted ? `<span class="muted">（${esc(r.demoted)}）</span>` : ""}</div>`;
  const older = past.length ? `<div class="pol-read muted">此前的规则变更</div>${past.map(one).join("")}` : "";
  return now + older;
}

function diffBody(p) {
  if (p.status === "pending") return '<div class="note">还没有快照 — 点击右上角「立即扫描」抓取第一份基线。</div>';
  if (p.status === "baseline") return `<div class="note">已保存基线快照（${fmtNum(p.text_chars)} 字符）。下次页面内容变化时，这里会显示逐行差异。</div>`;
  if (!p.diff.length) return '<div class="note">最近两次快照只有空白或格式差异。</div>';
  const lines = p.diff.map((d) => {
    const cls = d[0] === "+" ? "add" : d[0] === "-" ? "del" : "";
    const sign = d[0] === "+" ? "+ " : d[0] === "-" ? "− " : "  ";
    return `<div class="${cls}">${sign}${esc(d.slice(1))}</div>`;
  });
  if (p.diff_truncated) lines.push('<div class="note">差异过长，已截断。</div>');
  return lines.join("");
}

function page(p, i) {
  const [cls, label] = statusOf(p);
  const adds = p.diff.filter((d) => d[0] === "+").length;
  const dels = p.diff.filter((d) => d[0] === "-").length;
  const counts = p.status === "changed"
    ? `<span style="color:var(--green)">+${adds}</span><span style="color:var(--red)">−${dels}</span>` : "";
  const checked = p.last_checked
    ? `<span title="北京时间 ${fmtBJ(p.last_checked, true)}">${icon("clock", 'style="width:13px;height:13px;vertical-align:-2px"')} ${relTime(p.last_checked)}检查</span>`
    : "<span>从未检查</span>";
  const err = p.error ? `<div class="alert err" style="margin:0 16px 12px">${icon("alert")}<div>${esc(p.error)}</div></div>` : "";
  const open = real(p) || i === 0;
  return `<article class="glass pol" data-open="${open ? 1 : 0}">
    <div class="pol-head" role="button" tabindex="0" aria-expanded="${open}">
      <div style="min-width:0"><div class="pol-name">${esc(p.name)}</div>
        <a class="pol-url link" href="${esc(safeUrl(p.url))}" target="_blank" rel="noopener">${esc(p.url)}</a></div>
      <div class="pol-right">${counts}<span>${esc(p.snapshots)} 份快照</span>${checked}<span class="status ${cls}">${label}</span></div>
    </div>
    ${err}<div class="pol-body" ${open ? "" : "hidden"}>${verdictBody(p)}<div class="diff">${diffBody(p)}</div></div>
  </article>`;
}

// 最新一次变动被判为规则变更，或近期有过规则变更
const real = (p) => !!(p.read && p.read.substantive) || (p.changes || []).length > 0;

export async function renderPolicy(root) {
  root.innerHTML = `<div class="view">${skeletons(3)}</div>`;
  let data;
  try {
    data = await api.policy();
  } catch (err) {
    root.innerHTML = errorState(err);
    return;
  }
  const pages = data.pages || [];
  const changed = pages.filter(real).length;
  const head = `<div class="page-head"><h1>政策页监控</h1>
    <p>运维视图：每轮抓一遍官方价格 / 地区 / 条款页面，文本有变动就交给模型读差异，判断是不是规则真的变了。判为规则变更的会进情报流，这里保留每次的结论和原始差异供核对。
    ${pages.length ? `共 ${pages.length} 个页面，<b>${changed}</b> 个近期有规则变更。` : ""}</p></div>`;
  const off = data.enabled ? ""
    : `<div class="alert" style="margin-bottom:14px">${icon("alert")}<div>信源 <span class="env-key opt">policy_watch</span> 未启用 —— 在 firstsignal.yaml 的 sources 中启用它后重启服务。</div></div>`;
  let body;
  if (!pages.length) {
    body = emptyState("没有配置监控页面", "在 firstsignal.yaml 中为 policy_watch 添加 <code>pages</code>（name + url），然后点击「立即扫描」。", "shield");
  } else if (pages.every((p) => p.status === "pending")) {
    body = emptyState("还没有抓取任何快照", "点击右上角「立即扫描」建立第一份基线，之后每次扫描都会比较变化。", "shield")
      + `<div class="policy-list" style="margin-top:14px">${pages.map(page).join("")}</div>`;
  } else {
    const sorted = [...pages].sort((a, b) => real(b) - real(a));
    body = `<div class="policy-list">${sorted.map(page).join("")}</div>`;
  }
  root.innerHTML = `<div class="view">${head}${off}${body}</div>`;
  $$(".pol-head", root).forEach((h) => {
    const toggle = () => {
      const d = h.parentElement.querySelector(".pol-body");
      d.hidden = !d.hidden;
      h.setAttribute("aria-expanded", String(!d.hidden));
    };
    h.addEventListener("click", (e) => { if (!e.target.closest("a")) toggle(); });
    h.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });
  });
}
