// Shared UI for the launch features (本周精选 / 我的项目 / 详情 / 情报流): stage + fit labels, the brief,
// review lines, and the 「生成简报」/「加入我的项目」 buttons. Every API field is treated as untrusted text.
import { api } from "./api.js";
import { toast } from "./components.js";
import { icon } from "./icons.js";
import { esc, fmtBJ, fmtNum, relTime, safeUrl } from "./util.js";

const own = (map, k) => (typeof k === "string" && Object.prototype.hasOwnProperty.call(map, k) ? map[k] : undefined);
const text = (v) => (v === null || v === undefined ? "" : String(v).trim());
const list = (v) => (Array.isArray(v) ? v.filter((x) => x !== null && x !== undefined) : []);
export const isNum = (v) => typeof v === "number" && Number.isFinite(v);
/** A timestamp the date helpers can format (they print NaN for anything else). */
export const isDate = (v) => (typeof v === "string" || typeof v === "number") && v !== "" && !Number.isNaN(new Date(v).getTime());

// ---------- stage / verdict ----------
const STAGE_CLS = { early: "stage-early", selling: "stage-selling", crowded: "stage-crowded", unknown: "stage-unknown" };
const STAGE_ZH = { early: "刚冒头", selling: "已有人在做", crowded: "已经拥挤", unknown: "未判断" };
const VERDICT_CLS = { 窗口还开着: "stage-early", 已有人跟进: "stage-selling", 已经拥挤: "stage-crowded" };

/** 国内进展到哪一步了: 刚冒头 / 已有人在做 / 已经拥挤 / 未判断. */
export function stageChip(stage) {
  if (!stage || typeof stage !== "object") return "";
  const cls = own(STAGE_CLS, stage.key) || "stage-unknown";
  const label = text(stage.label) || own(STAGE_ZH, stage.key) || STAGE_ZH.unknown;
  return `<span class="chip ${cls}" title="${esc(text(stage.why))}">${esc(label)}</span>`;
}

export function verdictChip(verdict) {
  const v = text(verdict);
  return v ? `<span class="chip plain ${own(VERDICT_CLS, v) || "stage-unknown"}">${esc(v)}</span>` : "";
}

// ---------- fit ----------
const FIT_CLS = { 很适合你: "fit-hi", 可以试试: "fit-mid", 不太适合: "fit-lo" };
export const FIT_HINT = '<a class="link" href="#/projects">填一下你会什么，就能看到适不适合你</a>';
export const FIT_NEEDS_BRIEF = "生成简报后，就能看到这条适不适合你。";

export function fitBadge(fit) {
  if (!fit || typeof fit !== "object") return "";
  const cls = own(FIT_CLS, text(fit.label))
    || (isNum(fit.score) ? (fit.score >= 80 ? "fit-hi" : fit.score >= 55 ? "fit-mid" : "fit-lo") : "fit-mid");
  return `<span class="fit-badge ${cls}" title="按你填的技能、时间和启动资金算出来的，满分 100">${esc(text(fit.label) || "匹配度")}${
    isNum(fit.score) ? `<b>${Math.round(fit.score)}</b>` : ""}</span>`;
}

export function fitReasons(fit) {
  const rs = list(fit?.reasons).filter((r) => text(r.text));
  if (!rs.length) return '<p class="muted ln-fine">没有更细的原因说明。</p>';
  return `<ul class="fit-list">${rs.map((r) => `<li class="${r.ok ? "ok" : "no"}" title="${r.ok ? "这一项符合" : "这一项不符合"}">${
    icon(r.ok ? "check" : "x")}<span>${esc(text(r.text))}</span></li>`).join("")}</ul>`;
}

let profileSeen = false;  // this UI can create or edit a profile but never delete one
export const markProfile = () => { profileSeen = true; };
/** true / false, or null when the profile endpoint cannot be reached. */
export async function hasProfile() {
  if (profileSeen) return true;
  try {
    const r = await api.launchProfile();
    profileSeen = !!(r && r.profile);
    return profileSeen;
  } catch {
    return null;
  }
}

// ---------- brief ----------
const DIFFICULTY = { 1: "容易上手", 2: "需要一点经验", 3: "上手比较难" };

function evidenceList(evidence, dropped) {
  const items = list(evidence).filter((e) => text(e.quote));
  // Quotes that could not be found word for word in the source posts are not shown, only counted.
  const note = isNum(dropped) && dropped > 0
    ? `<p class="muted bf-dropped">另有 ${esc(dropped)} 条摘录没能在原文里逐字对上，没有展示。</p>` : "";
  if (!items.length) return note ? `<p>没有能逐字核对的原文摘录。</p>${note}` : "";
  return `<div class="bf-evis">${items.map((e) => {
    const missing = e.verified === false;
    return `<figure class="bf-evi ${missing ? "unverified" : ""}">
      <blockquote>${esc(text(e.quote))}</blockquote>
      <figcaption>${text(e.source) ? `<span>来源：${esc(text(e.source))}</span>` : ""}${
        missing ? `<span class="bf-warn" title="这句摘录在抓到的原文里对不上，可能是 AI 改写或记错了，别当证据用">${icon("alert")}未在原文中找到</span>` : ""}${
        text(e.note_zh) ? `<span class="bf-note">${esc(text(e.note_zh))}</span>` : ""}</figcaption>
    </figure>`;
  }).join("")}</div>${note}`;
}

// Price paragraph + where the numbers came from (Serper / Tavily look-up before the brief was written).
function priceBlock(brief) {
  const body = text(brief.price_zh) ? `<p>${esc(text(brief.price_zh))}</p>` : "";
  if (!body) return "";
  const warn = brief.price_checked === false
    ? `<p><span class="bf-warn" title="价位里有数字在原文和检索结果里都找不到，可能是 AI 算错或记错了">${icon("alert")}有价格数字对不上原文，别直接用</span></p>` : "";
  const look = brief.lookup && typeof brief.lookup === "object" ? brief.lookup : null;
  const srcs = look ? list(look.sources).filter((s) => s && text(s.url)) : [];
  const qs = look ? list(look.queries).map(text).filter(Boolean) : [];
  const more = srcs.length ? `<details class="bf-srcs"><summary>写简报前搜了 ${esc(qs.map((q) => `「${q}」`).join(""))}，看了 ${srcs.length} 个网页</summary>
    <ul>${srcs.map((s) => `<li><a class="link" href="${esc(safeUrl(s.url))}" target="_blank" rel="noopener">${esc(text(s.title) || text(s.site))}</a>${
      text(s.site) ? ` <span class="muted">${esc(text(s.site))}</span>` : ""}</li>`).join("")}</ul></details>` : "";
  return body + warn + more;
}

// ---------- 下一步 / money and time ----------
// None of the numbers below is a total written by the model. It was shown the judgement's 「下一步」 and gave hours
// per entry and a list of things to pay for; the server keeps its own copy of that list, adds up, and works out days
// from the user's own weekly hours. Whatever was not found in the material is marked 估计.
const EST = '<span class="bf-est" title="材料里找不到这个数，是 AI 自己估的，没有核对过">估计</span>';
const PROFILE_LINK = '<a class="link" href="#/projects">去「我的项目」填一下</a>';
const posNum = (v) => (isNum(v) && v > 0 ? v : 0);

/** The copy of 「下一步」 a brief was costed against (entries with hours and money), or null: no brief, or one
 *  written before v3 — those estimated a list of their own that is no longer shown. */
function briefSteps(brief) {
  if (!brief || typeof brief !== "object" || brief.steps_basis !== "judgement") return null;
  const steps = list(brief.first_steps).filter((x) => typeof x === "object" && text(x.step_zh));
  return steps.length ? steps : null;
}

// What was estimated for one entry. Plain judgement steps (strings) carry nothing and get no tags.
function stepTags(st) {
  if (!Object.prototype.hasOwnProperty.call(st, "hours")) return "";
  const hours = posNum(st.hours)
    ? `<em class="bf-hours" title="这一条的工时是 AI 估的">约 ${esc(fmtNum(st.hours))} 小时</em>`
    : '<em class="bf-hours">没估工时</em>';
  const cost = posNum(st.cost_cny);
  const est = posNum(st.cost_estimated_cny);
  const open = posNum(st.cost_unpriced);
  const money = cost
    ? `<em class="bf-hours">${open ? "至少 " : ""}${esc(fmtNum(cost))} 元${est >= cost ? "（估计）" : est ? "（部分是估计）" : ""}</em>`
    : open ? '<em class="bf-hours">要花钱，没写金额</em>' : "";
  return hours + money;
}

function stepList(steps) {
  const items = list(steps).map((x) => (typeof x === "string" ? { step_zh: x } : x)).filter((x) => typeof x === "object" && text(x.step_zh));
  if (!items.length) return "";
  return `<ol class="steps bf-steps">${items.map((st) => `<li><span class="bf-step">${esc(text(st.step_zh))}${stepTags(st)}</span></li>`).join("")}</ol>`;
}

/** 「下一步」 as ONE list: the brief's own copy with the hours and money estimated for each entry when it has one,
 *  otherwise `fallback` (the judgement's steps, plain strings). "" when there is neither. */
export function nextStepList(brief, fallback) {
  const mine = briefSteps(brief);
  if (!mine) return stepList(fallback);
  return `${stepList(mine)}<p class="bf-fine">每条后面的工时是 AI 估的；钱是这一条要买的东西加起来的，明细在「要花多少钱和时间」里。${
    brief.steps_stale === true ? "研判后来更新过「下一步」，这里是写这份简报时的那一版，工时和钱都是按这一版算的。" : ""}</p>`;
}

function numTile(value, label, note, cls = "") {
  return `<div class="bf-num ${cls}"><div class="bf-num-v">${value}</div><div class="bf-num-l">${label}</div>${
    note ? `<div class="bf-num-d">${note}</div>` : ""}</div>`;
}

const bigNum = (n, unit, pre = "") => `${pre ? `<i>${pre}</i>` : ""}${esc(fmtNum(n))}<small>${unit}</small>`;
// The entries of 「下一步」 are usually alternatives, so every total says what it is a total of.
const allOf = (n) => (n > 1 ? `${esc(n)} 条都做完` : n === 1 ? "做完这一条" : "到第一次试水");

function moneyTile(b, n) {
  const basis = text(b.budget_basis);
  const label = basis === "model_estimate" ? "启动要花的钱" : `${allOf(n)}要花的钱`;
  const total = isNum(b.budget_cny) && b.budget_cny >= 0 ? b.budget_cny : null;
  const unpriced = posNum(b.cost_items_unpriced);
  if (total === null || (basis !== "items" && basis !== "model_estimate")) {
    return numTile("算不出来", label, unpriced ? "AI 列了要花钱的东西，但没写金额。" : "AI 没有列出要花钱的明细。", "bf-num-money na");
  }
  if (basis === "model_estimate") {  // v1 / v2 briefs: one number the model wrote, nothing behind it
    return numTile(bigNum(total, "元", "约") + EST, label, "这是 AI 直接给的总数，没有明细，没有核对过，也不是按「下一步」算的。", "bf-num-money");
  }
  if (total === 0) return numTile(bigNum(0, "元"), label, "AI 没有列出必须花钱的东西，按 0 元算。", "bf-num-money");
  const src = posNum(b.budget_sourced_cny);
  const est = posNum(b.budget_estimated_cny);
  const split = !est ? '<span class="bf-src">全部有出处</span>'
    : !src ? '<span class="bf-est">全部是估计</span>'
      : `<span class="bf-src">有出处 ${esc(fmtNum(src))} 元</span><span class="bf-est">估计 ${esc(fmtNum(est))} 元</span>`;
  const note = `<span class="bf-split">${split}</span>下面每一项加起来的${unpriced ? `；另有 ${esc(unpriced)} 项没写金额，没算进去` : ""}。`;
  return numTile(bigNum(total, "元", unpriced ? "至少" : est ? "约" : ""), label, note, "bf-num-money");
}

function timeTiles(b, n) {
  const t = b.time && typeof b.time === "object" ? b.time : {};
  const basis = text(t.basis);
  const hours = posNum(t.hours);
  const missing = posNum(t.steps_without_hours);
  const pre = missing ? "至少" : "约";
  const light = t.lightest && typeof t.lightest === "object" ? t.lightest : {};
  const lightN = n > 1 ? posNum(light.n) : 0;  // with one entry there is nothing to single out
  const hoursTile = hours
    ? numTile(bigNum(hours, "小时", pre) + EST, `${allOf(n)}要干`,
      `「下一步」每一条的工时加起来的${missing ? `，有 ${esc(missing)} 条没估工时，没算进去` : ""}。${
        lightN && posNum(light.hours) ? `工时最少的是第 ${esc(lightN)} 条，约 ${esc(fmtNum(light.hours))} 小时。` : ""}`)
    : numTile("算不出来", "要干多少小时", basis === "old_brief"
      ? "这份旧简报的工时是按另一套步骤估的，和「下一步」对不上，不再显示。" : "AI 没有给「下一步」估工时。", "na");
  const days = posNum(t.days);
  const weekly = posNum(t.hours_per_week);
  if (basis === "profile" && days && weekly) {
    return hoursTile + numTile(bigNum(days, "天", pre), `${allOf(n)}，按你每周 ${esc(fmtNum(weekly))} 小时算`,
      `${lightN && posNum(light.days) ? `只做工时最少的第 ${esc(lightN)} 条，约 ${esc(fmtNum(light.days))} 天。` : ""}只算你自己动手的时间，不包括等别人回复、审核、发货的时间。`);
  }
  const why = !hours ? "没有工时，没法算。"
    : basis === "no_weekly_hours" ? `你填的每周能投入时间是 0 小时。${PROFILE_LINK}，就能按你的时间算。`
      : basis === "no_profile" ? `还不知道你每周能投入几小时。${PROFILE_LINK}，就能按你的时间算。`
        : "暂时算不出来。";
  return hoursTile + numTile("估不出来", "要几天", why, "na");
}

function costList(b, n) {
  const rows = list(b.cost_items).filter((c) => typeof c === "object" && text(c.item_zh));
  if (!rows.length) return "";
  const usd = rows.some((c) => c.currency === "USD" && isNum(c.amount_cny));
  return `<ul class="bf-costs">${rows.map((c) => {
    const which = n > 1 ? `<i>${posNum(c.step) ? `第 ${esc(c.step)} 条` : "没说是哪一条"}</i>` : "";
    const name = `<span class="bf-cost-n">${which}${esc(text(c.item_zh))}</span>`;
    if (!isNum(c.amount_cny)) return `<li>${name}<span class="bf-cost-a na">没写金额</span></li>`;
    const orig = c.currency === "USD" && isNum(c.amount) ? `<small>${esc(fmtNum(c.amount))} 美元，折合</small>` : "";
    const url = safeUrl(c.source_url);
    const site = text(c.source) || "原始材料";
    const from = c.sourced === true
      ? `<span class="bf-src" title="这个金额在原始材料或检索结果里能逐字找到">出自 ${
        url !== "#" ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(site)}</a>` : esc(site)}</span>`
      : EST;
    return `<li>${name}<span class="bf-cost-a">${orig}${esc(fmtNum(c.amount_cny))} 元</span><span class="bf-cost-s">${from}</span></li>`;
  }).join("")}</ul>${usd && isNum(b.usd_cny) ? `<p class="bf-fine">美元按 1 美元 = ${esc(b.usd_cny)} 元折算，是固定的换算比例，不是实时汇率。</p>` : ""}`;
}

function numBlocks(b) {
  const t = b.time && typeof b.time === "object" ? b.time : {};
  if (!isNum(b.budget_cny) && !list(b.cost_items).length && !posNum(t.hours)) return "";
  const n = posNum(t.steps);
  return `<div class="bf-nums">${moneyTile(b, n)}${timeTiles(b, n)}</div>${
    n > 1 ? '<p class="bf-fine bf-fine-top">「下一步」的几条多半是并列的做法，不一定都要做：上面是全做完的合计，只做一条就看那一条后面标的工时和钱。</p>' : ""}${costList(b, n)}`;
}

// The cost sentence is the model's own words: any amount in it that is not one of the listed items is a guess.
function costNote(b) {
  const body = text(b.cost_zh) ? `<p>${esc(text(b.cost_zh))}</p>` : "";
  if (!body) return "";
  return body + (b.cost_zh_checked === false ? `<p class="bf-fine">${EST}上面这句话里的金额是 AI 自己写的，没有核对过。</p>` : "");
}

/** The whole brief as sections. `compact` = single column (detail page side panel).
 *  `steps` = the judgement's 「下一步」 (strings), for pages that have no 下一步 panel of their own; left out (null),
 *  the brief shows no list at all. A v3 brief carries its own copy of that list with hours and shows it instead
 *  (see nextStepList); the first_steps of older briefs are never shown. */
export function renderBrief(brief, { compact = false, steps = null } = {}) {
  if (!brief || typeof brief !== "object") return "";
  const p = (k) => (text(brief[k]) ? `<p>${esc(text(brief[k]))}</p>` : "");
  const sec = (title, body, cls = "") => (body ? `<section class="bf-sec ${cls}"><h4>${title}</h4>${body}</section>` : "");
  const skills = list(brief.skill_labels).map(text).filter(Boolean);
  const diff = isNum(brief.difficulty) ? own(DIFFICULTY, String(brief.difficulty)) || `难度 ${brief.difficulty}` : "";
  const need = skills.length || diff
    ? `<div class="bf-need">${skills.length ? `<span>要会：</span>${skills.map((s) => `<span class="chip plain">${esc(s)}</span>`).join("")}` : ""}${
      diff ? `<span>上手难度：${esc(diff)}</span>` : ""}</div>` : "";
  const body = [
    sec("这是什么", p("summary_zh"), "wide lead"),
    sec("谁在赚钱", p("who_earns_zh"), "wide"),
    sec("证据", evidenceList(brief.evidence, brief.evidence_dropped), "wide"),
    sec("国内现在什么情况", p("cn_status_zh")),
    sec("价位", priceBlock(brief)),
    sec("下一步", steps === null ? "" : nextStepList(brief, steps), "wide"),
    sec("要花多少钱和时间", numBlocks(brief) + costNote(brief), "wide"),
    sec("窗口还有多久", p("window_zh")),
    sec("什么时候该放弃", p("quit_if_zh")),
    sec("适合谁", p("fit_zh") + need),
    sec("风险", p("risk_zh")),
  ].join("");
  const when = isDate(brief.created_at)
    ? ` <span title="北京时间 ${esc(fmtBJ(brief.created_at, true))}">写于${esc(relTime(brief.created_at))}</span>` : "";
  return `<div class="brief ${compact ? "compact" : ""}">${body || '<p class="muted">这份简报是空的。</p>'}
    <p class="bf-meta">这份简报是 AI 读完原始材料后写的。标了「估计」的金额和每一步的工时都是 AI 估的，动手前自己再核实一遍。${when}${
      text(brief.model) ? ` · 模型 ${esc(text(brief.model))}` : ""}</p></div>`;
}

export function blockedNote(reason, title = "") {
  return `<div class="alert ln-blocked">${icon("alert")}<div>${title ? `<b>${esc(title)}</b>` : ""}${
    esc(text(reason) || "这条线索涉及合规风险，不提供执行方案。")}</div></div>`;
}

/** What goes where the brief should be: the brief, the reason it is withheld, or a 「生成简报」 button. */
export function briefBlock(lead, opts = {}) {
  if (!lead || typeof lead !== "object") return "";
  if (lead.brief_status === "blocked") return blockedNote(lead.blocked_reason, "这条线索不提供简报");
  if (lead.brief) return renderBrief(lead.brief, opts);
  const id = lead.event?.id;
  return `<div class="bf-empty"><p class="muted">这条线索还没有简报。点一下，AI 会读完原始材料，写出它是什么、谁在赚钱、价位、要花多少钱和时间。</p>
    ${id ? `<button class="btn btn-primary" type="button" data-brief-gen="${esc(id)}"><span class="spinner" aria-hidden="true"></span><span class="btn-label">生成简报</span></button>` : ""}</div>`;
}

// ---------- projects ----------
export function projectButton(eventId, project) {
  if (project) return `<a class="btn ln-in" href="#/projects" title="去「我的项目」里看">${icon("check")}已在我的项目里</a>`;
  if (!eventId) return "";
  return `<button class="btn ln-btn" type="button" data-proj-add="${esc(eventId)}"><span class="spinner" aria-hidden="true"></span><span class="btn-label">加入我的项目</span></button>`;
}

// ---------- reviews (回头看) ----------
export const REVIEW_NOTE = "回看查的是 V2EX 帖子数和全网中文网页（博查，近 30 天前 ~50 条结果里真正提到的篇数），不代表全部。";
export const dayLabel = (r) => (isNum(r?.day) ? `第 ${esc(r.day)} 天` : "到期");

/** 当时 X 帖 → 现在 Y 帖, each with the stage it was read as. */
export function thenNow(r) {
  const side = (s, when) => `<span class="tn-side"><span class="tn-when">${when}</span><b>${
    isNum(s?.v2ex_total) ? `${esc(s.v2ex_total)} 帖` : "没查过"}${isNum(s?.web_hits) ? ` · 网页 ${esc(s.web_hits)} 篇` : ""}</b>${text(s?.stage) ? `<i>${esc(text(s.stage))}</i>` : ""}</span>`;
  return `<span class="tn">${side(r?.then, "当时")}<span class="tn-arrow" aria-hidden="true">→</span>${side(r?.now, "现在")}</span>`;
}

export function reviewList(reviews) {
  return `<ul class="rv-list">${list(reviews).map((r) => {
    const ex = [...list(r.examples), ...list(r.web_examples)].filter((x) => text(x.title));
    return `<li class="rv">
      <div class="rv-head"><b>${dayLabel(r)}回看</b>${verdictChip(r.verdict)}${
        isDate(r.ts) ? `<span class="muted" title="北京时间 ${esc(fmtBJ(r.ts, true))}">${esc(relTime(r.ts))}</span>` : ""}</div>
      <div>${thenNow(r)}</div>
      ${text(r.term) ? `<div class="rv-term muted">在 V2EX 搜的是「${esc(text(r.term))}」${text(r.web_term) ? `，全网网页搜的是「${esc(text(r.web_term))}」` : ""}</div>` : ""}
      ${ex.length ? `<div class="rv-ex">${ex.map((x) => `<a class="link" href="${esc(safeUrl(x.url))}" target="_blank" rel="noopener">${esc(text(x.title))}</a>`).join("")}</div>` : ""}
    </li>`;
  }).join("")}</ul>`;
}

// ---------- actions ----------
export function setBtnBusy(btn, on, label) {
  btn.classList.toggle("loading", on);
  btn.disabled = on;
  const el = btn.querySelector(".btn-label");
  if (el && label !== undefined) el.textContent = label;
}

/**
 * One delegated click handler per view container for 「生成简报」 and 「加入我的项目」.
 * onBrief(id, brief) renders the new brief in place; onProject(id, project) is told about the new project.
 */
export function bindLaunchActions(container, { onBrief, onProject } = {}) {
  container.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-brief-gen], [data-proj-add]");
    if (!btn || !container.contains(btn) || btn.disabled) return;
    e.preventDefault();
    if (btn.hasAttribute("data-brief-gen")) {
      const id = btn.dataset.briefGen;
      setBtnBusy(btn, true, "正在写简报，大约要等 5–20 秒…");
      let r = null;
      try {
        r = await api.launchBrief(id);
        if (!r || !r.brief) throw new Error("服务没有返回简报内容");
      } catch (err) {
        toast("简报没写出来", err.message || String(err), "err", 7000);
        if (btn.isConnected) setBtnBusy(btn, false, "再试一次");
        return;
      }
      if (onBrief) await onBrief(id, r.brief);
      return;
    }
    const id = btn.dataset.projAdd;
    setBtnBusy(btn, true, "正在加入…");
    try {
      const p = await api.projectAdd(id);
      toast("已加入我的项目", "可以去「我的项目」里记进度和笔记。", "ok");
      if (btn.isConnected) btn.outerHTML = projectButton(id, p || {});
      if (onProject) onProject(id, p);
    } catch (err) {
      toast("没加上", err.message || String(err), "err", 6000);
      if (btn.isConnected) setBtnBusy(btn, false, "加入我的项目");
    }
  });
}

/** Copy to clipboard; falls back to a hidden textarea where the async API is unavailable (plain http). */
export async function copyText(str) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(str);
      return true;
    }
  } catch { /* fall through to the legacy path */ }
  const ta = document.createElement("textarea");
  ta.value = str;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}
