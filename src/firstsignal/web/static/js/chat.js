// 问问 AI — side panel chat about the intel on screen (backend: /api/chat, DeepSeek Harness).
import { icon } from "./icons.js";
import { $, esc } from "./util.js";

const LS_TOKEN = "fs-chat-token";
const LS_THINK = "fs-show-thinking";
const SS_STATE = "fs-chat-state";
const st = {
  open: false, models: [], enabled: false, reason: "", model: null, convId: null, msgs: [], busy: false,
  ctx: null, ctxLabel: "", share: true, verified: false,
  showThinking: localStorage.getItem(LS_THINK) !== "0",
  needsToken: true, quota: null, logged: false,
};
const THINK_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18h6M10 21h4M12 3a6 6 0 00-3.6 10.8c.6.5 1 1.2 1 2V16h5.2v-.2c0-.8.4-1.5 1-2A6 6 0 0012 3z"/></svg>`;
let root;

// ---------- tiny safe markdown ----------
function inline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
}
export function md(src) {
  const out = [];
  const blocks = esc(src || "").replace(/\r/g, "").split(/```/);
  blocks.forEach((b, i) => {
    if (i % 2) { out.push(`<pre><code>${b.replace(/^\w*\n/, "")}</code></pre>`); return; }
    let list = null;
    const flush = () => { if (list) { out.push(`<${list.t}>${list.items.map((x) => `<li>${inline(x)}</li>`).join("")}</${list.t}>`); list = null; } };
    let para = [];
    const flushP = () => { if (para.length) { out.push(`<p>${inline(para.join("<br>"))}</p>`); para = []; } };
    const lines = b.split("\n");
    for (let li = 0; li < lines.length; li++) {
      const line = lines[li];
      // GFM table: header row, then a |---| separator row
      if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|?\s*:?-{2,}/.test(lines[li + 1] || "")) {
        flushP(); flush();
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
        const head = cells(line); li += 1;
        const rows = [];
        while (li + 1 < lines.length && /^\s*\|.*\|\s*$/.test(lines[li + 1])) rows.push(cells(lines[++li]));
        out.push(`<div class="tbl-wrap"><table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead>
          <tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
        continue;
      }
      const ul = line.match(/^\s*[-*•]\s+(.*)/), ol = line.match(/^\s*\d+[.)、]\s+(.*)/), h = line.match(/^#{1,4}\s+(.*)/),
        q = line.match(/^&gt;\s?(.*)/);
      if (ul || ol) {
        flushP();
        const t = ul ? "ul" : "ol";
        if (!list || list.t !== t) { flush(); list = { t, items: [] }; }
        list.items.push((ul || ol)[1]);
      } else if (h) { flushP(); flush(); out.push(`<h4>${inline(h[1])}</h4>`); }
      else if (q) { flushP(); flush(); out.push(`<blockquote>${inline(q[1])}</blockquote>`); }
      else if (!line.trim()) { flushP(); flush(); }
      else { flush(); para.push(line); }
    }
    flushP(); flush();
  });
  return out.join("");
}

// ---------- state ----------
const save = () => sessionStorage.setItem(SS_STATE, JSON.stringify({
  model: st.model, convId: st.convId, share: st.share,
  msgs: st.msgs.slice(-40).map((m) => ({ ...m, live: false, reasoning: (m.reasoning || "").slice(-6000) })),
}));
function load() {
  try { Object.assign(st, JSON.parse(sessionStorage.getItem(SS_STATE) || "{}")); } catch { /* ignore */ }
}
const token = () => localStorage.getItem(LS_TOKEN) || "";

/** Called by the router whenever the visible page changes. */
export function setChatContext(ctx, label) {
  st.ctx = ctx; st.ctxLabel = label || "";
  if (root) { renderCtx(); if (!st.msgs.length) renderBody(); }
}

function suggestions() {
  if (st.ctx?.kind === "event") {
    return st.ctx.board && st.ctx.board !== "tech"
      ? ["这条事件说清楚：发生了什么、影响谁", "接下来要盯哪几个可验证的节点？", "这条信息有哪些不确定性？"]
      : ["这个机会在国内值不值得做？直接给结论", "门槛差多久会被抹平？风险在哪", "给我一个 7 天内的最小验证计划"];
  }
  if (st.ctx?.kind === "follow") return ["他最近说了什么？按重要程度讲给我听", "这些发言可能影响哪些行业和公司？", "和上周相比，他的态度有什么变化？"];
  if (st.ctx?.board === "stocks") return ["今天哪几条公告最值得关注？为什么", "把今天的事件按类型归纳一下", "哪些是公告叠加股价异动的？"];
  if (st.ctx?.board === "crypto") return ["今天有哪些新上币和安全事件？", "哪些资金异动值得警惕？", "把今天的加密事件按风险排序"];
  return ["今天最值得做的 3 个机会是什么？", "按门槛类型帮我归纳今天的情报", "哪些收入数字是自述未核实的？"];
}

// ---------- render ----------
function shell() {
  root = document.createElement("aside");
  root.className = "ai-panel";
  root.setAttribute("aria-label", "问问 AI");
  root.innerHTML = `
    <div class="ai-head">
      <div class="t">${icon("sparkles")}问问 AI</div><div class="sp"></div>
      <select class="ai-model" id="ai-model" title="切换模型"></select>
      <button class="ai-icon think-toggle" id="ai-think" title="显示/隐藏思考过程">${THINK_ICON}</button>
      <button class="ai-icon" id="ai-new" title="新对话">${icon("scan")}</button>
      <button class="ai-icon" id="ai-close" title="关闭">${icon("x")}</button>
    </div>
    <div class="ai-body" id="ai-body"></div>
    <div class="ai-foot">
      <div class="ai-ctx" id="ai-ctx"></div>
      <form class="ai-input" id="ai-form">
        <textarea id="ai-text" rows="1" placeholder="针对情报继续追问…  Enter 发送 · Shift+Enter 换行"></textarea>
        <button class="ai-send" id="ai-send" type="submit" title="发送"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
      </form>
    </div>`;
  document.body.appendChild(root);
  $("#ai-close", root).onclick = () => toggle(false);
  $("#ai-new", root).onclick = resetConv;
  const tt = $("#ai-think", root);
  const syncThink = () => { tt.classList.toggle("off", !st.showThinking); tt.title = st.showThinking ? "隐藏思考过程" : "显示思考过程"; };
  syncThink();
  tt.onclick = () => {
    st.showThinking = !st.showThinking; localStorage.setItem(LS_THINK, st.showThinking ? "1" : "0"); syncThink();
    root.classList.toggle("hide-thinking", !st.showThinking);
  };
  root.classList.toggle("hide-thinking", !st.showThinking);
  $("#ai-model", root).onchange = (e) => { st.model = e.target.value; save(); };
  $("#ai-body", root).addEventListener("click", (e) => {
    const h = e.target.closest("[data-think]");
    if (!h) return;
    const el = h.closest(".msg"); const m = st.msgs[+el.dataset.i];
    if (!m) return;
    const live = m.live && !m.content;
    m.thinkOpen = !(m.thinkOpen ?? live);
    h.parentElement.classList.toggle("open", m.thinkOpen);
    save();
  });
  const ta = $("#ai-text", root);
  ta.addEventListener("input", () => { ta.style.height = "auto"; ta.style.height = `${Math.min(160, ta.scrollHeight)}px`; });
  ta.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(ta.value); } });
  $("#ai-form", root).onsubmit = (e) => { e.preventDefault(); send(ta.value); };
}

function renderModels() {
  const sel = $("#ai-model", root);
  sel.innerHTML = st.models.map((m) => `<option value="${esc(m.id)}" title="${esc(m.note || "")}" ${m.id === st.model ? "selected" : ""}>${esc(m.label)}</option>`).join("");
  if (!st.models.some((m) => m.id === st.model)) st.model = st.models[0]?.id || null;
  sel.style.display = st.models.length ? "" : "none";
}

function renderCtx() {
  const el = $("#ai-ctx", root);
  if (!st.ctxLabel) { el.style.display = "none"; return; }
  el.style.display = "";
  el.classList.toggle("off", !st.share);
  el.innerHTML = `<i class="dot-live"></i><span>${st.share ? "正在分享" : "未分享"}「${esc(st.ctxLabel)}」</span>
    <button type="button" id="ai-share">${st.share ? "停止分享" : "分享"}</button>`;
  $("#ai-share", el).onclick = () => { st.share = !st.share; save(); renderCtx(); };
}

function gateHTML() {
  return `<div class="ai-gate"><p>对话会消耗模型额度，需要先输入对话口令（服务器 .env 里的 FS_CHAT_TOKEN）。</p>
    <div class="row"><input class="input" id="ai-token" type="password" placeholder="对话口令" autocomplete="off">
    <button class="btn btn-primary" id="ai-token-ok" type="button">确认</button></div><div class="err" id="ai-token-err"></div></div>`;
}

function thinkHTML(m) {
  const live = m.live && !m.content;
  if (!live && !m.reasoning) return "";
  const open = m.thinkOpen ?? live;
  const t = live ? `${((Date.now() - m.t0) / 1000).toFixed(1)}s` : (m.thoughtFor ? `${esc(m.thoughtFor)}s` : "");
  return `<div class="think ${live ? "live" : "done"} ${open ? "open" : ""} ${m.reasoning ? "" : "empty"}">
    <button class="think-head" type="button" data-think>
      <svg class="chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 6l6 6-6 6"/></svg>
      <span class="think-label">${live ? "思考中" : "已思考"}</span><span class="think-time">${t}</span>
    </button>
    <div class="think-body"><div class="think-text">${esc(m.reasoning || "")}</div></div></div>`;
}

function msgHTML(m, i) {
  if (m.role === "user") return `<div class="msg user"><div class="bubble">${esc(m.content)}</div></div>`;
  const label = st.models.find((x) => x.id === m.model)?.label || m.model || "AI";
  const meta = m.live ? "" : (m.elapsed ? ` · ${esc(m.elapsed)}s` : "");
  return `<div class="msg ai ${m.error ? "err" : ""} ${m.live ? "streaming" : ""}" data-i="${i}">
    <div class="who"><b>●</b>${esc(label)}<span class="meta">${meta}</span></div>
    ${thinkHTML(m)}
    <div class="md">${m.error ? esc(m.content) : md(m.content || "")}</div></div>`;
}

function renderBody() {
  const body = $("#ai-body", root);
  if (!st.enabled) {
    body.innerHTML = `<div class="ai-hello"><div class="orb"></div><h3>对话暂不可用</h3><div class="ai-note">${esc(st.reason || "服务器未启用对话")}</div></div>`;
    return;
  }
  if (st.needsToken && !st.verified && !token()) { body.innerHTML = `<div class="ai-hello"><div class="orb"></div><h3>嗨，<br><span>先对个暗号</span></h3>${gateHTML()}</div>`; bindGate(); return; }
  if (!st.msgs.length) {
    body.innerHTML = `<div class="ai-hello"><div class="orb"></div><h3>嗨，<br><span>我们进入正题吧</span></h3>
      <div class="ai-sugs">${suggestions().map((s, i) => `<button class="ai-sug" style="--d:${120 + i * 90}ms" data-q="${esc(s)}">${icon("sparkles")}${esc(s)}</button>`).join("")}</div>
      ${st.quota ? `<div class="ai-note">今日已问 ${esc(st.quota.used)} / ${esc(st.quota.daily)} 次（北京时间 0 点重置）</div>` : ""}
      <div class="ai-note">回答由 AI 基于雷达情报生成，可能出错；收入数字多为作者自述，股票与加密内容不构成投资建议。</div></div>`;
    body.querySelectorAll(".ai-sug").forEach((b) => (b.onclick = () => send(b.dataset.q)));
    return;
  }
  body.innerHTML = st.msgs.map(msgHTML).join("");
  body.querySelectorAll(".think-text").forEach((el) => { el.scrollTop = el.scrollHeight; });
  body.scrollTop = body.scrollHeight;
}

function bindGate() {
  const ok = async () => {
    const v = $("#ai-token", root).value.trim();
    if (!v) return;
    const r = await fetch("/api/chat/verify", { method: "POST", headers: { "X-Chat-Token": v } });
    if (r.ok) { localStorage.setItem(LS_TOKEN, v); st.verified = true; renderBody(); $("#ai-text", root).focus(); }
    else $("#ai-token-err", root).textContent = r.status === 401 ? "口令不对" : `验证失败（${r.status}）`;
  };
  $("#ai-token-ok", root).onclick = ok;
  $("#ai-token", root).onkeydown = (e) => { if (e.key === "Enter") ok(); };
}

// ---------- streaming render ----------
let raf = 0;
function paint(i) {
  if (raf) return;
  raf = requestAnimationFrame(() => {
    raf = 0;
    const m = st.msgs[i];
    const el = $(`#ai-body .msg[data-i="${i}"]`, root);
    if (!m || !el) return;
    const body = $("#ai-body", root);
    const atBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 80;
    const th = el.querySelector(".think");
    const html = thinkHTML(m);
    if (!html) th?.remove();
    else if (!th) el.querySelector(".who").insertAdjacentHTML("afterend", html);
    else {
      const live = m.live && !m.content;
      th.className = `think ${live ? "live" : "done"} ${(m.thinkOpen ?? live) ? "open" : ""} ${m.reasoning ? "" : "empty"}`;
      th.querySelector(".think-label").textContent = live ? "思考中" : "已思考";
      th.querySelector(".think-time").textContent = live ? `${((Date.now() - m.t0) / 1000).toFixed(1)}s` : (m.thoughtFor ? `${m.thoughtFor}s` : "");
      const tx = th.querySelector(".think-text");
      if (tx.textContent.length !== (m.reasoning || "").length) { tx.textContent = m.reasoning || ""; tx.scrollTop = tx.scrollHeight; }
    }
    el.querySelector(".md").innerHTML = m.error ? esc(m.content) : md(m.content || "");
    el.classList.toggle("streaming", !!m.live);
    el.classList.toggle("err", !!m.error);
    el.querySelector(".meta").textContent = m.live ? "" : (m.elapsed ? ` · ${m.elapsed}s` : "");
    if (atBottom) body.scrollTop = body.scrollHeight;
  });
}

// ---------- send ----------
async function send(text) {
  text = (text || "").trim();
  if (!text || st.busy || !st.enabled) return;
  if (st.needsToken && !token()) { renderBody(); return; }
  const ta = $("#ai-text", root);
  ta.value = ""; ta.style.height = "auto";
  st.msgs.push({ role: "user", content: text });
  const i = st.msgs.push({ role: "assistant", content: "", reasoning: "", model: st.model, live: true, t0: Date.now() }) - 1;
  const m = st.msgs[i];
  st.busy = true; $("#ai-send", root).disabled = true;
  renderBody(); save();
  const ticker = setInterval(() => paint(i), 200);  // keeps the "思考中 Ns" clock moving
  try {
    const resp = await fetch("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json", ...(token() ? { "X-Chat-Token": token() } : {}) },
      body: JSON.stringify({ message: text, model: st.model, conversation_id: st.convId, context: st.share ? st.ctx : null }),
    });
    if (resp.status === 401) {
      if (st.needsToken) { localStorage.removeItem(LS_TOKEN); st.verified = false; throw new Error("口令失效，请重新输入"); }
      throw new Error("登录已过期，请刷新页面重新登录");
    }
    if (!resp.ok) { const j = await resp.json().catch(() => ({})); throw new Error(j.detail || `请求失败（${resp.status}）`); }
    const reader = resp.body.getReader(); const dec = new TextDecoder(); let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let k;
      while ((k = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, k); buf = buf.slice(k + 2);
        const ev = (block.match(/^event: (.*)$/m) || [])[1];
        let data = {};
        try { data = JSON.parse((block.match(/^data: (.*)$/m) || [, "{}"])[1]); } catch { /* keep going */ }
        if (ev === "start") { st.convId = data.conversation_id; m.model = data.model; }
        else if (ev === "reasoning") m.reasoning += data.d || "";
        else if (ev === "text") {
          if (!m.content) m.thoughtFor = +((Date.now() - m.t0) / 1000).toFixed(1);
          m.content += data.d || "";
        } else if (ev === "final") {
          m.elapsed = data.elapsed; if (data.thought_for) m.thoughtFor = data.thought_for;
          if (st.quota) st.quota.used += 1;
        }
        else if (ev === "error") { m.error = true; m.content = data.error || "出错了"; }
        paint(i);
      }
    }
    if (!m.content) { m.error = true; m.content = "没有收到回复"; }
  } catch (e) {
    m.error = true; m.content = e.message || String(e);
  }
  clearInterval(ticker);
  m.live = false;
  if (!m.elapsed) m.elapsed = +((Date.now() - m.t0) / 1000).toFixed(1);
  st.busy = false; $("#ai-send", root).disabled = false;
  paint(i); save();
}

async function resetConv() {
  if (st.convId) fetch("/api/chat/reset", { method: "POST", headers: { "Content-Type": "application/json", ...(token() ? { "X-Chat-Token": token() } : {}) }, body: JSON.stringify({ conversation_id: st.convId }) });
  st.convId = null; st.msgs = []; save(); renderBody();
}

export function toggle(force) {
  st.open = force ?? !st.open;
  document.body.classList.toggle("ai-open", st.open);
  document.getElementById("ai-btn")?.setAttribute("aria-expanded", String(st.open));
  if (st.open) setTimeout(() => $("#ai-text", root)?.focus(), 350);
}

export async function initChat() {
  load();
  shell();
  document.getElementById("ai-btn")?.addEventListener("click", () => toggle());
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "j") { e.preventDefault(); toggle(); }
    if (e.key === "Escape" && st.open) toggle(false);
  });
  try {
    const info = await (await fetch("/api/chat/models")).json();
    st.enabled = !!info.enabled; st.models = info.models || []; st.reason = info.reason || "";
    st.needsToken = info.needs_token !== false; st.quota = info.quota || null;
  } catch { st.enabled = false; st.reason = "无法连接服务器"; }
  st.verified = !st.needsToken || !!token();
  renderModels(); renderCtx(); renderBody();
}
