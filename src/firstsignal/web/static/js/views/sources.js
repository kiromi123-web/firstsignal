// 信源: status table, 启用/停用 switch and key setup (admin only).
import { api } from "../api.js";
import { emptyState, errorState, skeletons, sourceIcon, toast } from "../components.js";
import { icon } from "../icons.js";
import { $, $$, LAYER_ZH, SOURCE_ZH, esc, fmtBJ, fmtNum, relTime } from "../util.js";

const keys = (ks, opt = false) => ks.map((k) => `<span class="env-key ${opt ? "opt" : ""}">${esc(k)}</span>`).join(" ");
const label = (s) => SOURCE_ZH[s.name] || s.name;
const creds = (s) => s.credentials || [];

function status(s) {
  if (!s.enabled) return ["st-off", s.in_yaml || s.enabled_override === false ? "已停用" : "未启用"];
  if (s.missing_env.length) return ["st-err", "缺少密钥，已跳过"];
  if (s.skipped_reason) return ["st-warn", "上次跳过"];
  if (!s.last_fetch) return ["st-warn", "尚未抓取"];
  return ["st-ok", "正常"];
}

function note(s) {
  const parts = [];
  const settable = new Set(creds(s).map((c) => c.name));
  const optional = s.optional_missing_env.filter((k) => settable.has(k));
  const envOnly = s.optional_missing_env.filter((k) => !settable.has(k));
  if (s.missing_env.length) parts.push(`<div>缺少密钥 ${keys(s.missing_env)}${s.enabled ? "，扫描时会跳过" : ""}</div>`);
  else if (creds(s).some((c) => c.configured)) parts.push('<div class="st-ok">密钥已配置</div>');
  if (optional.length) parts.push(`<div class="muted">可选密钥 ${keys(optional, true)} 还没配置，配置后限额更高</div>`);
  if (envOnly.length) parts.push(`<div class="muted">可选：在服务器的 .env 设置 ${keys(envOnly, true)}</div>`);
  if (s.skipped_reason) parts.push(`<div style="color:var(--amber)">上次扫描：${esc(s.skipped_reason)}</div>`);
  if (!s.registered) parts.push('<div class="muted">配置文件里写了这个名字，但系统里没有这个信源</div>');
  else if (!s.in_yaml) parts.push(`<div class="muted">${s.enabled ? "已在这里启用（配置文件 firstsignal.yaml 里没有写）" : "配置文件里没有写，可以直接在这里启用"}</div>`);
  else if (s.enabled_override != null && s.enabled_override !== s.yaml_enabled) parts.push('<div class="muted">这里的开关优先于配置文件 firstsignal.yaml</div>');
  return parts.join("") || '<span class="muted">—</span>';
}

function actions(s) {
  if (!s.registered) return "";
  const onOff = `<button class="btn sm ${s.enabled ? "ghost" : ""}" type="button" data-toggle="${esc(s.name)}">${s.enabled ? "停用" : "启用"}</button>`;
  const key = creds(s).length ? ` <button class="btn sm ghost" type="button" data-keys="${esc(s.name)}">配置密钥</button>` : "";
  return onOff + key;
}

function row(s) {
  const [cls, text] = status(s);
  const last = s.last_fetch
    ? `<span title="北京时间 ${fmtBJ(s.last_fetch, true)}">${relTime(s.last_fetch)}</span>` : '<span class="muted">从未</span>';
  const runItems = s.last_run_items != null ? `<div class="muted" style="font-size:12px">上次运行 +${fmtNum(s.last_run_items)}</div>` : "";
  return `<tr>
    <td><div style="display:flex;gap:10px;align-items:center">${sourceIcon(s.name)}
      <div><div style="font-weight:600">${esc(label(s))}</div>
      <div class="muted" style="font-size:12px">${esc(s.description || s.name)}</div></div></div></td>
    <td><span class="chip plain">${esc(LAYER_ZH[s.layer] || s.layer)}</span></td>
    <td><span class="status ${cls}">${text}</span></td>
    <td>${last}</td>
    <td style="font-variant-numeric:tabular-nums">${fmtNum(s.item_count)}${runItems}</td>
    <td style="font-size:12.5px">${note(s)}</td>
    <td style="white-space:nowrap">${actions(s)}</td>
  </tr>`;
}

function draw(root, sources) {
  const missing = sources.filter((s) => s.enabled && s.missing_env.length);
  const hint = sources.find((s) => s.env_hint)?.env_hint;
  const alert = missing.length
    ? `<div class="alert err" style="margin-bottom:14px">${icon("key")}<div>
        <b>${missing.length} 个已启用的信源缺少密钥，扫描时会被跳过：</b>
        ${missing.map((s) => `<div style="margin-top:4px">${esc(label(s))} — 缺少 ${keys(s.missing_env)}</div>`).join("")}
        ${hint ? `<div class="muted" style="margin-top:6px;font-size:12px">${esc(hint)}</div>` : ""}</div></div>` : "";
  const enabled = sources.filter((s) => s.enabled).length;
  const head = `<div class="page-head"><h1>信源</h1>
    <p>只用官方 API 与公开页面。已启用 <b>${enabled}</b> / ${sources.length} 个信源；分层：事实 → 一手 → 扩散 → 中文圈。
      可以在这里启用、停用信源，需要密钥的点「配置密钥」，改动在下次扫描时生效。</p></div>`;
  const body = sources.length
    ? `<div class="glass table-wrap"><table class="tbl">
        <thead><tr><th>信源</th><th>分层</th><th>状态</th><th>上次抓取</th><th>条目数</th><th>说明</th><th>操作</th></tr></thead>
        <tbody>${sources.map(row).join("")}</tbody></table></div>`
    : emptyState("没有信源", "在 firstsignal.yaml 的 sources 中添加信源。", "db");
  root.innerHTML = `<div class="view" data-sources-view>${head}${alert}${body}</div>`;
  const find = (name) => sources.find((s) => s.name === name);
  $$("[data-toggle]", root).forEach((b) => (b.onclick = () => toggle(root, find(b.dataset.toggle), b)));
  $$("[data-keys]", root).forEach((b) => (b.onclick = () => openKeys(root, find(b.dataset.keys))));
}

/** Re-fetch after a change and redraw (only if this page is still showing). Returns the list, or null on failure. */
async function reload(root) {
  try {
    const sources = (await api.sources()).sources || [];
    if ($("[data-sources-view]", root)) draw(root, sources);
    return sources;
  } catch (err) {
    toast("已保存，但列表刷新失败", err.message || String(err), "err");
    return null;
  }
}

async function toggle(root, s, btn) {
  const on = !s.enabled;
  btn.disabled = true;
  try {
    await api.sourceUpdate(s.name, { enabled: on });
  } catch (err) {
    btn.disabled = false;
    toast("操作失败", err.message || String(err), "err");
    return;
  }
  const fresh = (await reload(root))?.find((x) => x.name === s.name);
  if (on && fresh?.missing_env.length) toast("已启用，但还缺少密钥", `${label(s)} 在配好密钥前会被跳过，点「配置密钥」填写。`, "info", 6000);
  else toast(on ? "已启用" : "已停用", `${label(s)} · 下次扫描生效`, "ok");
}

function credForm(c) {
  const state = c.source === "env" ? '<span class="st-ok">已配置</span> <span class="muted">· 来自服务器环境变量</span>'
    : c.source === "db" ? '<span class="st-ok">已配置</span> <span class="muted">· 保存在后台</span>'
    : c.required ? '<span style="color:var(--red)">未配置</span>' : '<span class="muted">未配置（可选）</span>';
  const shadowed = c.source === "env"
    ? `<p class="muted">服务器环境变量优先${c.stored ? "，后台保存的这一份目前不生效" : "，在这里保存的暂时不会生效"}。</p>` : "";
  return `<form data-cred="${esc(c.name)}" style="display:grid;gap:8px">
    <label><span>${keys([c.name], !c.required)} ${state}</span>
      <input class="input" type="password" autocomplete="off" spellcheck="false" maxlength="4096"
        placeholder="${c.configured ? "填入新的密钥可以替换" : "粘贴密钥"}"></label>
    ${shadowed}
    <div class="modal-foot"><button class="btn btn-primary sm" type="submit">保存</button>
      ${c.stored ? '<button class="btn sm ghost danger" type="button" data-remove>移除</button>' : ""}</div></form>`;
}

function openKeys(root, source) {
  const wrap = document.createElement("div");
  wrap.className = "modal-wrap";
  document.body.appendChild(wrap);
  const close = () => { wrap.classList.remove("in"); setTimeout(() => wrap.remove(), 250); };
  wrap.addEventListener("click", (e) => { if (e.target === wrap || e.target.closest("[data-close]")) close(); });

  const paint = (s) => {
    wrap.innerHTML = `<div class="modal" role="dialog" aria-label="配置密钥">
      <div class="modal-head"><h3>配置密钥 · ${esc(label(s))}</h3><button type="button" class="ai-icon" data-close aria-label="关闭">✕</button></div>
      <p class="muted">密钥只保存在服务器上，保存后不会再显示出来，下次扫描时生效。</p>
      ${creds(s).map(credForm).join("")}
      <div class="err" id="sk-err"></div>
      <div class="modal-foot"><span style="flex:1"></span><button type="button" class="btn" data-close>关闭</button></div></div>`;
    const fail = (msg) => { $("#sk-err", wrap).textContent = msg; };
    const done = async (title, cred) => {
      toast(title, `${label(s)} · ${cred}`, "ok");
      const fresh = (await reload(root))?.find((x) => x.name === s.name);
      if (fresh) paint(fresh);
    };
    $$("form[data-cred]", wrap).forEach((form) => {
      const cred = form.dataset.cred;
      const input = $("input", form);
      form.onsubmit = async (e) => {
        e.preventDefault();
        const value = input.value.trim();
        if (!value) { fail("先填入密钥"); return; }
        const btn = $("[type=submit]", form);
        btn.disabled = true;
        try {
          await api.sourceSetKey(s.name, cred, value);
        } catch (err) {
          btn.disabled = false;
          fail(err.message || String(err));
          return;
        }
        input.value = "";
        await done("密钥已保存", cred);
      };
      const remove = $("[data-remove]", form);
      if (remove) remove.onclick = async () => {
        if (!confirm(`移除后台保存的 ${cred}？`)) return;
        remove.disabled = true;
        try {
          await api.sourceDeleteKey(s.name, cred);
        } catch (err) {
          remove.disabled = false;
          fail(err.message || String(err));
          return;
        }
        await done("密钥已移除", cred);
      };
    });
  };

  paint(source);
  requestAnimationFrame(() => wrap.classList.add("in"));
}

export async function renderSources(root) {
  root.innerHTML = `<div class="view" data-sources-view>${skeletons(2)}</div>`;
  let sources;
  try {
    sources = (await api.sources()).sources || [];
  } catch (err) {
    root.innerHTML = errorState(err);
    return;
  }
  draw(root, sources);
}
