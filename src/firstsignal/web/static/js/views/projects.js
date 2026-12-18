// 我的项目: what the user can do (skills / hours / money) and the leads they saved, with status, notes and income.
import { api } from "../api.js";
import { emptyState, errorState, skeletons, toast } from "../components.js";
import { icon } from "../icons.js";
import { $, $$, esc, fmtBJ, fmtNum, relTime } from "../util.js";
import { dayLabel, isDate, isNum, markProfile, setBtnBusy, stageChip, thenNow, verdictChip } from "../launchUi.js";

const WON = "won";
const onPage = () => location.hash.startsWith("#/projects");
const st = { projects: [], statuses: [] };

const head = () => `<header class="ln-head">
  <div class="eyebrow">我的项目</div>
  <h1><span class="text-sheen">想做的、在做的，都记在这里</span></h1>
  <p>把看中的线索收进来，记下进度、笔记和收入。线索满 3 天、7 天、30 天时会自动回看一次，看看国内有没有人跟上。</p></header>`;

// ---------- 我的情况 ----------
const numVal = (v) => (isNum(v) ? esc(v) : "");

function profilePanel(res) {
  if (res.status !== "fulfilled" || !res.value || typeof res.value !== "object") {
    const why = res.status === "rejected" ? (res.reason?.message || String(res.reason)) : "服务没有返回内容";
    return `<section class="glass panel pf"><h2>${icon("target")}我的情况</h2>
      <p class="muted">没读到你填过的情况：${esc(why)}。刷新页面再试一次。</p></section>`;
  }
  const d = res.value;
  const p = d.profile && typeof d.profile === "object" ? d.profile : {};
  const have = new Set(Array.isArray(p.skills) ? p.skills.map(String) : []);
  const opts = (Array.isArray(d.skill_options) ? d.skill_options : []).filter((o) => o && o.id !== null && o.id !== undefined);
  return `<section class="glass panel pf">
    <h2>${icon("target")}我的情况<span class="aside" id="pf-when">${isDate(p.updated_at) ? `上次保存：${esc(relTime(p.updated_at))}` : d.profile ? "" : "还没填过"}</span></h2>
    <p class="pf-why muted">这些只用来给线索排序、算每条线索适不适合你。</p>
    <form class="pf-form" id="pf-form" autocomplete="off">
      <fieldset class="pf-field pf-skills"><legend>你会什么（可以多选）</legend>
        <div class="pf-chips">${opts.map((o) => `<label class="pf-skill"><input type="checkbox" name="skills" value="${esc(o.id)}" ${
          have.has(String(o.id)) ? "checked" : ""}><span>${esc(o.label || o.id)}</span></label>`).join("") || '<span class="muted">暂时没有可选的技能。</span>'}</div>
      </fieldset>
      <label class="pf-field"><span>每周能投入几小时</span>
        <span class="pf-num"><input class="input" type="number" name="hours" min="0" max="168" step="1" inputmode="numeric" placeholder="比如 10" value="${numVal(p.hours_per_week)}"><em>小时</em></span></label>
      <label class="pf-field"><span>能拿出多少启动资金</span>
        <span class="pf-num"><input class="input" type="number" name="budget" min="0" step="1" inputmode="numeric" placeholder="比如 2000" value="${numVal(p.budget_cny)}"><em>元</em></span></label>
      <div class="pf-acts"><button class="btn btn-primary" type="submit" id="pf-save"><span class="spinner" aria-hidden="true"></span><span class="btn-label">保存</span></button></div>
    </form></section>`;
}

/** "" → null (not filled in); otherwise a number ≥ 0, or NaN when it is not one. */
function readNum(input) {
  const s = String(input?.value ?? "").trim();
  if (!s) return null;
  const n = Number(s);
  return Number.isFinite(n) && n >= 0 ? n : NaN;
}

function bindProfile(view) {
  const form = $("#pf-form", view);
  if (!form) return;
  const hoursEl = $('[name="hours"]', form), budgetEl = $('[name="budget"]', form);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const hours = readNum(hoursEl), budget = readNum(budgetEl);
    if (hours === null || budget === null || Number.isNaN(hours) || Number.isNaN(budget)) {
      toast("还有没填好的", "每周几小时、启动资金都要填一个不小于 0 的数字，没有就填 0。", "err");
      return;
    }
    const btn = $("#pf-save", form);
    setBtnBusy(btn, true, "保存中…");
    try {
      const r = await api.launchSaveProfile({
        skills: $$('input[name="skills"]:checked', form).map((i) => i.value), hours_per_week: hours, budget_cny: budget,
      });
      markProfile();
      const p = r && r.profile && typeof r.profile === "object" ? r.profile : null;
      if (p && view.isConnected) {  // show what was actually stored (the server may round or cap)
        if (isNum(p.hours_per_week)) hoursEl.value = p.hours_per_week;
        if (isNum(p.budget_cny)) budgetEl.value = p.budget_cny;
        if (Array.isArray(p.skills)) {
          const saved = new Set(p.skills.map(String));
          $$('input[name="skills"]', form).forEach((i) => { i.checked = saved.has(i.value); });
        }
      }
      const when = $("#pf-when", view);
      if (when) when.textContent = "刚刚保存";
      toast("已保存", "之后线索的排序和适不适合你，都按这份情况来算。", "ok");
    } catch (err) {
      toast("没保存上", err.message || String(err), "err", 6000);
    } finally {
      if (btn.isConnected) setBtnBusy(btn, false, "保存");
    }
  };
}

// ---------- 项目 ----------
const fmtScore = (v) => `${esc(+v.toFixed(1))} 分`;

function scoreLine(p) {
  const then = isNum(p.score_then) ? `<b>${fmtScore(p.score_then)}</b>` : "没记下";
  const now = isNum(p.score_now) ? `<b>${fmtScore(p.score_now)}</b>` : "没有分数了";
  return `<span>收藏时 ${then} <span class="tn-arrow" aria-hidden="true">→</span> 现在 ${now}</span>`;
}

function reviewLine(p) {
  const r = p.latest_review;
  if (!r || typeof r !== "object") return '<div class="pj-rv muted">还没到回看的日子。</div>';
  return `<div class="pj-rv"><span>${dayLabel(r)}回看：</span>${thenNow(r)}${verdictChip(r.verdict)}</div>`;
}

function projectCard(p) {
  const title = p.title || "（没有标题）";
  const gone = p.event_exists === false || p.event_id === null || p.event_id === undefined;
  const name = gone
    ? `${esc(title)}<span class="pj-gone">原线索已不在库里</span>`
    : `<a href="${esc(`#/event/${encodeURIComponent(p.event_id)}`)}">${esc(title)}</a>`;
  const known = st.statuses.some((s) => s.id === p.status);
  const opts = known || !p.status ? st.statuses : [...st.statuses, { id: p.status, label: p.status }];
  return `<article class="glass panel pj" data-pid="${esc(p.id)}" data-status="${esc(p.status || "")}">
    <div class="pj-top">
      <h3 class="pj-title">${name}</h3>
      <div class="pj-ctl">
        <select class="input sm" data-status-pick aria-label="项目状态">${opts.map((o) => `<option value="${esc(o.id)}" ${
          o.id === p.status ? "selected" : ""}>${esc(o.label || o.id)}</option>`).join("")}</select>
        <button class="btn sm ghost danger" type="button" data-del>删除</button>
      </div>
    </div>
    <div class="pj-meta">${stageChip(p.stage)}${scoreLine(p)}${
      isDate(p.created_at) ? `<span class="muted" title="北京时间 ${esc(fmtBJ(p.created_at, true))}">${esc(relTime(p.created_at))}加入</span>` : ""}</div>
    ${reviewLine(p)}
    <label class="pj-income" ${p.status === WON ? "" : "hidden"}><span>已经赚到</span>
      <input class="input sm" type="number" min="0" step="1" inputmode="numeric" data-income placeholder="还没填" value="${numVal(p.income_cny)}"><span>元</span></label>
    <textarea class="input pj-note" data-note rows="3" aria-label="笔记" placeholder="记点什么：进度、想法、踩过的坑。点到别处就会自动保存。">
${esc(p.note || "")}</textarea>
    <div class="pj-saved" aria-live="polite"></div>
  </article>`;
}

const emptyProjects = () => emptyState("还没有项目",
  '去<a class="link" href="#/picks">本周精选</a>或<a class="link" href="#/">情报流</a>里看看，遇到想做的线索，点进去再点「加入我的项目」，它就会出现在这里。', "inbox");

function summary(view) {
  const el = $("#pj-sum", view);
  if (!el) return;
  const n = st.projects.length;
  if (!n) { el.textContent = ""; return; }
  const parts = [`共 ${n} 个`];
  for (const s of st.statuses) {
    const c = st.projects.filter((p) => p.status === s.id).length;
    if (c) parts.push(`${s.label || s.id} ${c}`);
  }
  const won = st.projects.filter((p) => p.status === WON && isNum(p.income_cny));
  if (won.length) parts.push(`已记收入 ${fmtNum(won.reduce((a, p) => a + p.income_cny, 0))} 元`);
  el.textContent = parts.join(" · ");
}

function flash(card, msg) {
  const el = $(".pj-saved", card);
  if (!el) return;
  el.textContent = msg;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.textContent = ""; }, 2600);
}

function bindProjects(view) {
  const box = $("#pj-list", view);
  if (!box) return;
  const pick = (el) => {
    const card = el.closest(".pj");
    const p = card && st.projects.find((x) => String(x.id) === card.dataset.pid);
    return p ? { card, p } : null;
  };

  box.addEventListener("change", async (e) => {
    const t = e.target;
    const hit = pick(t);
    if (!hit) return;
    const { card, p } = hit;
    if (t.matches("[data-status-pick]")) {
      const prev = p.status;
      t.disabled = true;
      try {
        const np = await api.projectUpdate(p.id, { status: t.value });
        p.status = (np && np.status) || t.value;
        if (np && "updated_at" in np) p.updated_at = np.updated_at;
        card.dataset.status = p.status;
        const income = $(".pj-income", card);
        if (income) income.hidden = p.status !== WON;
        summary(view);
        flash(card, p.status === WON ? "状态已保存，可以在上面记一下收入" : "状态已保存");
      } catch (err) {
        t.value = prev || "";
        toast("状态没改成", err.message || String(err), "err", 6000);
      } finally {
        t.disabled = false;
      }
    } else if (t.matches("[data-income]")) {
      const val = readNum(t);
      if (Number.isNaN(val)) {
        toast("收入没保存", "要填一个不小于 0 的数字，或者留空。", "err");
        t.value = isNum(p.income_cny) ? p.income_cny : "";
        return;
      }
      try {
        const np = await api.projectUpdate(p.id, { income_cny: val });
        p.income_cny = np && "income_cny" in np ? np.income_cny : val;
        if (document.activeElement !== t) t.value = isNum(p.income_cny) ? p.income_cny : "";
        summary(view);
        flash(card, "收入已保存");
      } catch (err) {
        toast("收入没保存上", err.message || String(err), "err", 6000);
      }
    }
  });

  box.addEventListener("focusout", async (e) => {
    const t = e.target;
    if (!t.matches || !t.matches("[data-note]")) return;
    const hit = pick(t);
    if (!hit) return;
    const { card, p } = hit;
    const note = t.value;
    if (note === String(p.note || "").replace(/\r\n?/g, "\n")) return;  // textarea values always use \n
    try {
      const np = await api.projectUpdate(p.id, { note });
      const stored = np && typeof np.note === "string" ? np.note : note;
      p.note = note;  // what is in the box now counts as sent; only a further edit saves again
      if (stored.length < note.length && note.startsWith(stored)) {  // the server keeps only so much
        toast("笔记太长，没有存全", `只保存了前 ${stored.length} 个字，后面的请删短一些再保存。`, "err", 7000);
      } else {
        flash(card, "笔记已保存");
      }
    } catch (err) {
      toast("笔记没保存上", `${err.message || String(err)}。内容还在输入框里，再点一下别处会重试。`, "err", 7000);
    }
  });

  box.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-del]");
    if (!btn || btn.disabled) return;
    const hit = pick(btn);
    if (!hit) return;
    const { card, p } = hit;
    if (!confirm(`把「${p.title || "这个项目"}」从我的项目里删掉？笔记和收入记录会一起删掉。`)) return;
    btn.disabled = true;
    try {
      await api.projectRemove(p.id);
      st.projects = st.projects.filter((x) => x !== p);
      card.remove();
      if (!st.projects.length) box.innerHTML = emptyProjects();
      summary(view);
      toast("已删除", "", "ok");
    } catch (err) {
      btn.disabled = false;
      toast("没删掉", err.message || String(err), "err", 6000);
    }
  });
}

export async function renderProjects(root) {
  root.innerHTML = `<div class="view launch">${head()}${skeletons(2)}</div>`;
  const [profR, projR] = await Promise.allSettled([api.launchProfile(), api.projects()]);
  if (!onPage()) return;

  const ok = projR.status === "fulfilled" && projR.value && typeof projR.value === "object";
  st.projects = ok && Array.isArray(projR.value.projects)
    ? projR.value.projects.filter((p) => p && p.id !== null && p.id !== undefined) : [];
  st.statuses = ok && Array.isArray(projR.value.statuses)
    ? projR.value.statuses.filter((s) => s && s.id !== null && s.id !== undefined) : [];
  if (profR.status === "fulfilled" && profR.value && profR.value.profile) markProfile();

  let listHtml;
  if (projR.status === "rejected") listHtml = errorState(projR.reason);
  else if (!st.projects.length) listHtml = emptyProjects();
  else listHtml = st.projects.map(projectCard).join("");

  root.innerHTML = `<div class="view launch">${head()}${profilePanel(profR)}
    <section class="pj-sec">
      <div class="pj-bar"><h2 class="ln-h2">项目</h2><span class="muted" id="pj-sum"></span></div>
      <div class="pj-list" id="pj-list">${listHtml}</div>
    </section></div>`;
  const view = $(".view", root);
  summary(view);
  bindProfile(view);
  bindProjects(view);
}
