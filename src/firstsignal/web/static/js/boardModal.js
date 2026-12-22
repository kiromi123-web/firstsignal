// 新建 / 编辑自建板块 modal.
import { api } from "./api.js";
import { toast } from "./components.js";
import { $, esc } from "./util.js";
import { getMe, loadMe } from "./session.js";

const list = (s) => String(s || "").split(/[,，;；\n]+/).map((x) => x.trim()).filter(Boolean);

export function openBoardModal(existing = null) {
  const me = getMe();
  const searchers = me?.searchers || {};
  const b = existing || { name: "", description: "", keywords_en: [], keywords_zh: [], sources: Object.keys(searchers).filter((k) => searchers[k].default) };
  const wrap = document.createElement("div");
  wrap.className = "modal-wrap";
  wrap.innerHTML = `<form class="modal" role="dialog" aria-label="${existing ? "编辑板块" : "新建板块"}">
    <div class="modal-head"><h3>${existing ? (existing.pinned ? "编辑常驻板块" : "编辑板块") : "新建自建板块"}</h3><button type="button" class="ai-icon" data-close>✕</button></div>
    <p class="muted">告诉雷达你想追踪什么行业或主题。系统每 ${esc(me?.custom_interval_hours || 6)} 小时自动去 Google News、Brave、HN、GitHub、V2EX 等信源搜索，并在雷达已抓取的全部内容里匹配，AI 再逐条判断价值。关键词少于 3 个时 AI 会补充同义词，可以在板块页删掉。</p>
    <label>板块名称<input class="input" name="name" maxlength="30" required value="${esc(b.name)}" placeholder="例如：宠物经济、跨境支付、AI 硬件"></label>
    <label>说明（越具体越准）<textarea class="input" name="description" rows="2" maxlength="500" placeholder="例如：关注宠物用品出海、宠物 AI 硬件的新品、融资和监管">${esc(b.description || "")}</textarea></label>
    <div class="kw-head"><span>搜索关键词</span><button type="button" class="btn sm" id="kw-ai">✦ AI 生成关键词</button></div>
    <div class="kw-grid">
      <label>中文<textarea class="input" name="keywords_zh" rows="3" placeholder="逗号或换行分隔，最多 8 个">${esc(b.keywords_zh.join("，"))}</textarea></label>
      <label>English<textarea class="input" name="keywords_en" rows="3" placeholder="comma separated, up to 8">${esc(b.keywords_en.join(", "))}</textarea></label>
    </div>
    <div class="src-pick">${Object.entries(searchers).map(([k, s]) => `<label class="ck"><input type="checkbox" name="src" value="${esc(k)}" ${b.sources.includes(k) ? "checked" : ""}>${esc(s.label)}</label>`).join("")}</div>
    <div class="err" id="bm-err"></div>
    <div class="modal-foot">
      ${existing ? '<button type="button" class="btn ghost danger" id="bm-del">删除板块</button>' : `<span class="muted sm">最多可建 ${esc(me?.custom_limit ?? "-")} 个</span>`}
      <span style="flex:1"></span><button type="button" class="btn" data-close>取消</button>
      <button class="btn btn-primary" type="submit">${existing ? "保存" : "创建并开始采集"}</button></div></form>`;
  document.body.appendChild(wrap);
  requestAnimationFrame(() => wrap.classList.add("in"));
  const form = $("form", wrap);
  const close = () => { wrap.classList.remove("in"); setTimeout(() => wrap.remove(), 250); };
  wrap.addEventListener("click", (e) => { if (e.target === wrap || e.target.closest("[data-close]")) close(); });
  $("#kw-ai", wrap).onclick = async (e) => {
    const name = form.name.value.trim();
    if (!name) { $("#bm-err", wrap).textContent = "先填板块名称"; return; }
    e.target.disabled = true; e.target.textContent = "生成中…";
    try {
      const r = await api.boardSuggest(name, form.description.value);
      form.keywords_zh.value = r.keywords_zh.join("，"); form.keywords_en.value = r.keywords_en.join(", ");
    } catch (err) { $("#bm-err", wrap).textContent = err.message; }
    e.target.disabled = false; e.target.textContent = "✦ AI 生成关键词";
  };
  if (existing) $("#bm-del", wrap).onclick = async () => {
    if (!confirm(`删除「${existing.name}」及其全部情报？${existing.pinned ? "这是常驻板块，删除后所有用户都看不到它。" : ""}`)) return;
    try { await api.boardDelete(existing.id); close(); await loadMe(); location.hash = "#/"; dispatchEvent(new Event("fs-boards-changed")); }
    catch (err) { toast("删除失败", err.message, "err"); }
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const body = { name: form.name.value, description: form.description.value, keywords_zh: list(form.keywords_zh.value),
      keywords_en: list(form.keywords_en.value), sources: [...form.querySelectorAll("[name=src]:checked")].map((x) => x.value) };
    const btn = form.querySelector("[type=submit]"); btn.disabled = true;
    try {
      const r = existing ? await api.boardUpdate(existing.id, body) : await api.boardCreate(body);
      close(); await loadMe(); dispatchEvent(new Event("fs-boards-changed"));
      location.hash = `#/b/${r.id}`;
      toast(existing ? "已保存" : "板块已创建", existing ? "" : "首次采集需要 1–3 分钟，完成后自动显示", "ok");
    } catch (err) { $("#bm-err", wrap).textContent = err.message; btn.disabled = false; }
  };
  setTimeout(() => form.name.focus(), 50);
}
