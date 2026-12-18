// 博主跟踪: follow accounts on X / Truth Social / Telegram channels / YouTube; every new post translated + analysed.
import { api } from "../api.js";
import { emptyState, errorState, skeletons, toast } from "../components.js";
import { $, $$, esc, fmtBJ, fmtNum, relTime, safeUrl } from "../util.js";
import { setChatContext } from "../chat.js";

const PLAT_ICON = {
  x: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M17.8 3h3.1l-6.8 7.7L22 21h-6.2l-4.9-6.4L5.3 21H2.2l7.2-8.3L1.8 3h6.4l4.4 5.8zm-1.1 16.2h1.7L7.4 4.7H5.6z"/></svg>',
  truth: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M3 4h12v3.5h-4.2V20H7.2V7.5H3zm13.5 12.3h4.5V20h-4.5z"/></svg>',
  telegram: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M21.9 4.3 18.7 19.5c-.2 1-.9 1.3-1.8.8l-4.9-3.6-2.4 2.3c-.3.3-.5.5-1 .5l.3-5 9.1-8.2c.4-.4-.1-.6-.6-.2L6.2 13.2l-4.8-1.5c-1-.3-1-1 .2-1.5L20.6 3c.9-.3 1.6.2 1.3 1.3z"/></svg>',
  youtube: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M23 7.2a3 3 0 0 0-2.1-2.1C19 4.6 12 4.6 12 4.6s-7 0-8.9.5A3 3 0 0 0 1 7.2 31 31 0 0 0 .5 12 31 31 0 0 0 1 16.8a3 3 0 0 0 2.1 2.1c1.9.5 8.9.5 8.9.5s7 0 8.9-.5a3 3 0 0 0 2.1-2.1 31 31 0 0 0 .5-4.8 31 31 0 0 0-.5-4.8zM9.7 15.1V8.9l5.8 3.1z"/></svg>',
};
const PLAT_HINT = { x: "x.com/用户名", truth: "truthsocial.com/@用户名", telegram: "t.me/频道名（仅公开频道）", youtube: "youtube.com/@频道" };
const EXAMPLES = [
  ["Trump · Truth Social", "https://truthsocial.com/@realDonaldTrump"],
  ["Trump · X", "https://x.com/realDonaldTrump"],
  ["Elon Musk · X", "https://x.com/elonmusk"],
  ["Durov · Telegram", "https://t.me/durov"],
];

const st = { account: null, minImp: 0, data: null, posts: [], timer: null };

function avatar(a, size = 40) {
  const name = a.display_name || a.handle || "?";
// initial letter underneath; the photo (if it loads) covers it — some CDNs block hotlinking
  const src = safeUrl(a.avatar);
  return `<span class="fw-av fw-av-txt" style="width:${size}px;height:${size}px">${esc(name[0])}${src !== "#"
    ? `<img src="${esc(src)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : ""}</span>`;
}
const platBadge = (p, label) => `<span class="fw-plat fw-plat-${esc(p)}" title="${esc(label || p)}">${PLAT_ICON[p] || ""}</span>`;
const impCls = (n) => (n >= 70 ? "hi" : n >= 40 ? "mid" : "lo");

function accountItem(a) {
  const on = st.account === a.id;
  const status = a.running ? "更新中…" : a.last_status?.startsWith("失败") ? a.last_status
    : a.last_post_at ? `最新 ${relTime(a.last_post_at)}` : a.last_fetch_at ? `${relTime(a.last_fetch_at)}检查过 · 暂无新帖` : "等待首次抓取";
  return `<li class="fw-acc ${on ? "on" : ""}" data-id="${esc(a.id)}">
    <button type="button" class="fw-acc-main" data-pick="${esc(a.id)}">
      <span class="fw-av-wrap">${avatar(a)}${platBadge(a.platform, a.platform_label)}</span>
      <span class="fw-acc-txt"><b>${esc(a.display_name || a.handle)}</b>
        <span>@${esc(a.handle.replace(/^@/, ""))}${a.followers ? ` · ${fmtFollowers(a.followers)} 粉丝` : ""}</span>
        <span class="${a.last_status?.startsWith("失败") ? "fw-err" : ""}">${esc(status)}</span></span>
    </button>
    <span class="fw-acc-acts">
      <button type="button" class="fw-icon" data-refresh="${esc(a.id)}" title="立即更新" aria-label="立即更新"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/></svg></button>
      <a class="fw-icon" href="${esc(safeUrl(a.url))}" target="_blank" rel="noopener" title="打开主页" aria-label="打开主页"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg></a>
      <button type="button" class="fw-icon" data-remove="${esc(a.id)}" title="取消跟踪" aria-label="取消跟踪"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
    </span></li>`;
}
const fmtFollowers = (n) => (n >= 1e8 ? `${(n / 1e8).toFixed(1)} 亿` : n >= 1e4 ? `${(n / 1e4).toFixed(n >= 1e6 ? 0 : 1)} 万` : fmtNum(n));

function postCard(p) {
  const x = p.analysis;
  const imp = x?.importance;
  const m = p.metrics || {};
  const stats = [["views", "浏览"], ["likes", "赞"], ["reposts", "转发"], ["replies", "回复"]]
    .filter(([k]) => m[k]).map(([k, l]) => `<span>${l} ${fmtFollowers(m[k])}</span>`).join("");
  const thumb = (p.media || []).find((md) => safeUrl(md.url) !== "#");
  return `<article class="glass fw-post ${imp >= 70 ? "hot" : ""}">
    <header class="fw-post-head">${avatar(p, 34)}
      <div class="fw-post-who"><b>${esc(p.display_name || p.handle)}</b>
        <span>${platBadge(p.platform, p.platform_label)} ${esc(p.platform_label)} · <time title="北京时间 ${fmtBJ(p.published_at, true)}">${relTime(p.published_at)}</time>${p.kind === "repost" ? " · 转发" : ""}${p.kind === "video" ? " · 新视频" : ""}</span></div>
      ${typeof imp === "number" ? `<span class="fw-imp ${impCls(imp)}" title="AI 评估的重要程度（0–100）">${imp}</span>` : '<span class="fw-imp pending" title="AI 分析中">…</span>'}
    </header>
    ${x ? `<p class="fw-sum">${esc(x.summary_zh)}</p>` : `<p class="fw-sum muted">AI 分析中，稍后刷新</p>`}
    ${x?.why_zh ? `<p class="fw-why"><span>为什么值得注意</span>${esc(x.why_zh)}</p>` : ""}
    ${x?.affected?.length || x?.category ? `<div class="fw-tags">${x.category ? `<span class="chip chip-policy">${esc(x.category)}</span>` : ""}${(x.affected || [])
      .map((a) => `<span class="chip chip-access" title="${esc(a.type)}">${esc(a.name)}${a.ticker ? ` <b>${esc(a.ticker)}</b>` : ""}</span>`).join("")}</div>` : ""}
    <details class="fw-orig"><summary>原文</summary>${thumb ? `<img src="${esc(safeUrl(thumb.url))}" alt="" loading="lazy" referrerpolicy="no-referrer">` : ""}<p>${esc(p.text).replace(/\n/g, "<br>")}</p></details>
    <footer class="fw-post-foot"><span class="fw-stats">${stats}</span><a class="link" href="${esc(safeUrl(p.url))}" target="_blank" rel="noopener">查看原帖 ↗</a></footer>
  </article>`;
}

function shell(d) {
  const lim = d.limits;
  const nx = d.accounts.filter((a) => a.platform === "x").length;
  return `<div class="view fw">
    <header class="fw-head">
      <div class="eyebrow">博主跟踪</div>
      <h1><span class="text-sheen">盯住关键人物的每一条发言，</span><span class="text-sheen-accent">第一时间看懂它意味着什么。</span></h1>
      <p class="muted">粘贴主页链接即可：X、Truth Social、Telegram 公开频道、YouTube 频道。新帖自动翻译成中文，并分析会影响哪些行业和公司。</p>
      <form class="fw-add glass" id="fw-add" autocomplete="off">
        <select class="input" id="fw-plat" aria-label="平台"><option value="">自动识别</option>
          ${Object.entries(d.platforms).map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)}</option>`).join("")}</select>
        <input class="input" id="fw-target" placeholder="粘贴主页链接，或 @用户名" aria-label="主页链接或用户名" required>
        <button class="btn btn-primary" type="submit" id="fw-go">开始跟踪</button>
      </form>
      <div class="fw-hint"><span>已跟踪 ${d.accounts.length} / ${lim.follows}${lim.follows_x ? ` · 其中 X ${nx} / ${lim.follows_x}` : " · 不含 X 账号"}</span>
        <span>示例：${EXAMPLES.map(([l, u]) => `<button type="button" class="fw-ex" data-ex="${esc(u)}">${esc(l)}</button>`).join("")}</span></div>
    </header>
    <div class="fw-grid">
      <aside class="fw-side"><div class="fw-side-head"><b>我跟踪的账号</b><button type="button" class="fw-all ${st.account ? "" : "on"}" data-pick="">全部</button></div>
        ${d.accounts.length ? `<ul class="fw-accs">${d.accounts.map(accountItem).join("")}</ul>`
          : `<p class="muted fw-none">还没有跟踪任何账号。<br>从上面贴一个链接开始，比如特朗普的 Truth Social。</p>`}
        <p class="fw-note">更新频率：Truth Social 约 10 分钟、Telegram 15 分钟、X 30 分钟、YouTube 1 小时。<br>Telegram 群组和私密频道没有公开网页，无法跟踪。</p>
      </aside>
      <section class="fw-main">
        <div class="fw-bar"><span id="fw-count" class="muted"></span>
          <label class="toggle"><input type="checkbox" id="fw-imp" ${st.minImp ? "checked" : ""}><span class="sw"></span>只看重要（≥50）</label></div>
        <div id="fw-posts">${skeletons(3)}</div>
      </section>
    </div></div>`;
}

function syncChat() {
  const a = st.data?.accounts.find((x) => x.id === st.account);
  setChatContext({ kind: "follow", account: st.account || "" }, a ? `${a.display_name || a.handle} 的最新帖子` : "我跟踪的账号 · 最新帖子");
}

async function loadPosts(root) {
  syncChat();
  const box = $("#fw-posts", root);
  try {
    const r = await api.followPosts({ account: st.account || "", min_importance: st.minImp || "", limit: 80 });
    st.posts = r.posts;
    const acc = st.data.accounts.find((a) => a.id === st.account);
    $("#fw-count", root).textContent = `${acc ? (acc.display_name || acc.handle) + " · " : ""}${r.posts.length} 条`;
    box.innerHTML = r.posts.length ? r.posts.map(postCard).join("")
      : emptyState(st.data.accounts.length ? "暂时没有新帖" : "从跟踪第一个账号开始",
        st.data.accounts.length ? (st.minImp ? "关掉「只看重要」试试，或等下一轮更新。" : "刚添加的账号需要 1 分钟左右完成首次抓取和 AI 分析。") : "", "radar");
  } catch (err) {
    box.innerHTML = errorState(err);
  }
}

export async function renderFollow(root) {
  clearTimeout(st.timer);
  root.innerHTML = `<div class="view">${skeletons(3)}</div>`;
  let d;
  try {
    d = await api.follows();
  } catch (err) {
    root.innerHTML = errorState(err);
    return;
  }
  st.data = d;
  if (st.account && !d.accounts.some((a) => a.id === st.account)) st.account = null;
  root.innerHTML = shell(d);
  syncChat();
  bind(root);
  await loadPosts(root);
  // while any account is mid-fetch, refresh quietly
  if (d.accounts.some((a) => a.running || !a.last_fetch_at)) {
    st.timer = setTimeout(() => { if (location.hash.startsWith("#/follow")) renderFollow(root); }, 15000);
  }
}

function bind(root) {
  const form = $("#fw-add", root);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const target = $("#fw-target", root).value.trim();
    if (!target) return;
    const btn = $("#fw-go", root);
    btn.disabled = true; btn.textContent = "查找中…";
    try {
      const a = await api.followAdd(target, $("#fw-plat", root).value);
      toast(`已开始跟踪 ${a.display_name || a.handle}`, "首次抓取和 AI 分析大约需要 1 分钟", "ok");
      st.account = a.id;
      await renderFollow(root);
    } catch (err) {
      toast("没加上", err.message, "err", 6000);
      btn.disabled = false; btn.textContent = "开始跟踪";
    }
  };
  $("#fw-plat", root).onchange = (e) => { $("#fw-target", root).placeholder = PLAT_HINT[e.target.value] || "粘贴主页链接，或 @用户名"; };
  $$("[data-ex]", root).forEach((b) => { b.onclick = () => { $("#fw-target", root).value = b.dataset.ex; $("#fw-plat", root).value = ""; $("#fw-target", root).focus(); }; });
  $$("[data-pick]", root).forEach((b) => {
    b.onclick = () => {
      st.account = b.dataset.pick ? +b.dataset.pick : null;
      $$(".fw-acc", root).forEach((li) => li.classList.toggle("on", +li.dataset.id === st.account));
      $(".fw-all", root).classList.toggle("on", !st.account);
      loadPosts(root);
    };
  });
  $$("[data-refresh]", root).forEach((b) => {
    b.onclick = async () => {
      try { await api.followRefresh(b.dataset.refresh); toast("正在更新", "", "info"); setTimeout(() => renderFollow(root), 8000); }
      catch (err) { toast("暂时不能更新", err.message, "err"); }
    };
  });
  $$("[data-remove]", root).forEach((b) => {
    b.onclick = async () => {
      const a = st.data.accounts.find((x) => x.id === +b.dataset.remove);
      if (!confirm(`取消跟踪 ${a?.display_name || a?.handle}？`)) return;
      try { await api.followRemove(b.dataset.remove); if (st.account === +b.dataset.remove) st.account = null; renderFollow(root); }
      catch (err) { toast("操作失败", err.message, "err"); }
    };
  });
  $("#fw-imp", root).onchange = (e) => { st.minImp = e.target.checked ? 50 : 0; loadPosts(root); };
}
