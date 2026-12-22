// Formatting + small DOM helpers (no dependencies).
export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/** External link/src guard: the URL itself if it is an absolute http(s) URL, else "#". Still esc() it into attributes. */
export function safeUrl(u) {
  const s = String(u ?? "").trim();
  try {
    const { protocol } = new URL(s);
    return protocol === "http:" || protocol === "https:" ? s : "#";
  } catch {
    return "#";
  }
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

export const BARRIERS = [
  { key: "访问门槛", cls: "chip-access" },
  { key: "操作门槛", cls: "chip-operation" },
  { key: "支付门槛", cls: "chip-payment" },
  { key: "政策变化", cls: "chip-policy" },
  { key: "复刻差", cls: "chip-copy" },
  { key: "无", cls: "chip-none" },
];
// Internal barrier types → words a normal user understands (data keys stay the same).
export const BARRIER_LABEL = { 访问门槛: "地区/账号受限", 支付门槛: "只收海外付款", 操作门槛: "上手需要技术",
  政策变化: "平台规则变了", 复刻差: "国内还没人做", 无: "暂无明显缺口" };
export const BARRIER_HINT = {
  访问门槛: "海外已上线，但国内用户注册或使用受限（地区、海外手机号、邀请码、等候名单）",
  支付门槛: "能用，但付款只支持海外信用卡等方式",
  操作门槛: "要自己部署、写代码、租 GPU 或看英文文档，普通人上手难",
  政策变化: "平台条款、价格或开放范围发生了变化",
  复刻差: "海外已有人靠它赚钱，国内能用但还没有中文版或同类产品",
  无: "没发现明显的国内缺口" };
const RISKY = new Set(["破产重整", "财报重述", "监管处罚", "退市风险", "安全事件", "下架", "减持", "诉讼仲裁", "监管"]);
const HOT = new Set(["上币", "业绩预告", "并购重组", "内幕消息", "停复牌", "股价异动", "资金异动", "控制权变更", "宏观政策"]);
export const barrierCls = (t) => {
  const b = BARRIERS.find((x) => x.key === t);
  if (b) return b.cls;
  return RISKY.has(t) ? "chip-policy" : HOT.has(t) ? "chip-access" : t ? "chip-operation" : "chip-none";
};

const cats = (ks) => ks.map((key) => ({ key, cls: barrierCls(key) }));
export const BOARDS = {
  tech: { label: "科技应用", route: "#/", chipLabel: "门槛类型", chips: BARRIERS,
    empty: "点击右上角「立即扫描」抓取 Hacker News、GitHub、X 等科技信源。" },
  cn: { label: "国内热点", route: "#/cn", chipLabel: "话题类型",
    chips: cats(["科技数码", "财经商业", "消费购物", "政策监管", "游戏动漫", "娱乐文化", "体育健康", "社会民生"]),
    empty: "百度热搜、抖音、头条、B 站、澎湃、华尔街见闻，下一次扫描后出现。",
    note: "只收各平台公开热榜，不抓取用户内容。AI 判断的是「能否借势合规变现」，不是新闻重要性。" },
  stocks: { label: "股票", route: "#/stocks", chipLabel: "事件类型",
    chips: cats(["业绩预告", "业绩财报", "并购重组", "停复牌", "监管处罚", "重大合同", "内幕消息", "退市风险",
      "增发配售", "增持回购", "减持", "高管变动", "股价异动", "宏观政策", "IPO"]),
    empty: "美股 SEC 8-K、Nasdaq 停牌、港交所披露易、巨潮 A 股公告，下一次扫描后出现。",
    note: "只做公开信息整理与事件解读，不构成任何投资建议。" },
  crypto: { label: "加密货币", route: "#/crypto", chipLabel: "事件类型",
    chips: cats(["上币", "下架", "安全事件", "监管", "资金异动", "热度异动", "行业新闻"]),
    empty: "交易所上币（Coinbase / OKX / Upbit / 币安）、安全事件、TVL 异动，下一次扫描后出现。",
    note: "仅为公开新闻与链上事件整理，不提供交易服务、价格或任何投资建议。国内禁止虚拟货币相关业务活动，请遵守当地法律。" },
};

export const LAYER_ZH = { fact: "事实", primary: "一手", money: "收入", hype: "扩散", diffusion: "扩散", discussion: "讨论", zh: "中文圈" };
export const SOURCE_ZH = {
  hackernews: "Hacker News", github: "GitHub", github_trending: "GitHub Trending", policy_watch: "政策页监控",
  reddit: "Reddit", x: "X / Twitter", rss: "RSS",
  huggingface: "Hugging Face", producthunt: "Product Hunt", v2ex: "V2EX", linuxdo: "linux.do",
  appstore: "App Store 榜单", metaads: "Meta 广告库",
  sec_edgar: "SEC EDGAR", nasdaq_halts: "Nasdaq 停牌", hkex_news: "港交所披露易", cninfo: "巨潮资讯",
  market_news: "官方新闻稿", price_moves: "股价异动", brave_search: "Brave 搜索", reddit_arctic: "Reddit", reddit_apify: "Reddit（Apify）", trustmrr: "TrustMRR", polygon_movers: "美股全市场异动", exchange_listings: "交易所上币", binance_ann: "币安公告",
  coingecko_trending: "CoinGecko 热搜", polymarket: "Polymarket 预测市场",
  baidu_hot: "百度热搜", bilibili_hot: "B站热门", douyin_hot: "抖音热榜", toutiao_hot: "头条热榜", juejin_hot: "掘金",
  wallstcn_live: "华尔街见闻", thepaper_hot: "澎湃新闻", cn_tech_news: "国内科技媒体", google_news: "Google News",
  gdelt: "GDELT", lobsters: "Lobsters", devto: "DEV", techmeme: "Techmeme", arxiv: "arXiv", telegram: "Telegram", youtube: "YouTube", defillama: "DeFiLlama", crypto_news: "加密媒体",
};
export const COMP_ZH = {
  llm: "LLM 研判", rule: "规则分（只微调 ±6）", freshness: "早（信息差）", evidence: "证据强度", velocity: "增速",
  barrier: "门槛", demand: "需求", risk: "合规风险", spread: "扩散广度",
  category: "事件重要性", authority: "信源权威", confirm: "多源印证", heat: "热度/规模",
};
export const COMP_MAX = { freshness: 25, evidence: 20, velocity: 15, barrier: 20, demand: 10, risk: 10, spread: 10, llm: 100, rule: 100,
  category: 35, authority: 20, confirm: 15, heat: 15 };
export const PEN_ZH = { late_signal: "晚期信号", no_gap_signal: "无门槛/收入/需求信号", routine: "例行/软文", unjudged: "待 LLM 研判", zh_saturated: "中文圈已饱和", halt_cap: "停牌封顶", move_cap: "异动封顶" };
export const METRIC_ZH = {
  points: "HN 分", num_comments: "评论", stars: "Star", forks: "Fork", score: "赞",
  stars_week: "一周涨星", stars_today: "今日涨星", stars_per_day: "涨星/天", stars_per_day_avg: "历史均值/天", stars_per_day_24h: "近 24h 涨星/天",
  likes: "赞", retweets: "转发", lines_changed: "变更行", language: "语言",
  downloads: "下载", trendingScore: "热度", votes: "票数", comments: "评论", replies: "回复",
  ticker: "代码", change_pct: "涨跌 %", price: "现价", form: "表格", halt_code: "停牌代码", exchange: "交易所", amount_usd: "损失 $",
  tvl: "TVL $", change_1d: "24h TVL %", change_24h: "24h 涨跌 %", mcap_rank: "市值排名",
  subreddit: "版块", num_comments: "评论",
  node: "节点", posts_count: "帖子", like_count: "赞", views: "浏览", rank: "排名", rank_change: "排名变化",
};

export const scoreCls = (s) => (s >= 80 ? "hi" : s >= 60 ? "mid" : "lo");

const toDate = (v) => (v instanceof Date ? v : new Date(v));

// Server-clock calibration: a user's PC clock can be minutes off, which turned "上次运行" into "8 分钟后".
// api.js feeds every response's Date header here; all relative times use now() instead of Date.now().
let clockOffset = 0;
export function noteServerDate(header, clientNow = Date.now()) {
  const t = header ? Date.parse(header) : NaN;
  if (Number.isFinite(t)) clockOffset = t - clientNow;
  return clockOffset;
}
export const now = () => Date.now() + clockOffset;

/** "N 分钟前". Past timestamps never read as "…后" (clock skew → "刚刚"); pass { future: true } for scheduled times. */
export function relTime(v, { future = false } = {}) {
  if (!v) return "—";
  const t = toDate(v).getTime();
  if (!Number.isFinite(t)) return "—";
  const diff = (now() - t) / 1000;
  const fut = diff < 0;
  if (fut && !future) return "刚刚";
  const s = Math.abs(diff);
  let out;
  if (s < 60) return fut ? "马上" : "刚刚";
  if (s < 3600) out = `${Math.floor(s / 60)} 分钟`;
  else if (s < 86400) out = `${Math.floor(s / 3600)} 小时`;
  else if (s < 86400 * 30) out = `${Math.floor(s / 86400)} 天`;
  else if (s < 86400 * 365) out = `${Math.floor(s / 86400 / 30)} 个月`;
  else out = `${Math.floor(s / 86400 / 365)} 年`;
  return fut ? `${out}后` : `${out}前`;
}

const pad = (n) => String(n).padStart(2, "0");
function parts(v, offsetH) {
  const d = new Date(toDate(v).getTime() + offsetH * 3600e3);
  return { y: d.getUTCFullYear(), m: pad(d.getUTCMonth() + 1), d: pad(d.getUTCDate()), h: pad(d.getUTCHours()), mi: pad(d.getUTCMinutes()) };
}
export function fmtBJ(v, withYear = false) {
  if (!v) return "—";
  const p = parts(v, 8);
  return `${withYear ? p.y + "-" : ""}${p.m}-${p.d} ${p.h}:${p.mi}`;
}
export function fmtUTC(v) {
  if (!v) return "—";
  const p = parts(v, 0);
  return `${p.y}-${p.m}-${p.d} ${p.h}:${p.mi} UTC`;
}
export const fmtDateBJ = (v) => { const p = parts(v, 8); return `${p.y}-${p.m}-${p.d}`; };

export function fmtDelta(ms) {
  const h = ms / 3600e3;
  if (h < 1) return `+${Math.max(1, Math.round(ms / 60e3))} 分钟`;
  if (h < 48) return `+${h.toFixed(h < 10 ? 1 : 0)} 小时`;
  return `+${(h / 24).toFixed(1)} 天`;
}

export const fmtNum = (n) => (typeof n === "number" ? n.toLocaleString("zh-CN") : esc(n));

export const hasCJK = (s) => /[\u3400-\u9fff]/.test(s || "");

/** Diffusion stages: 事实 → 一手 → 扩散 → 中文. Returns [{key,label,ts|null}] in fixed order. */
export function stages(ev) {
  const L = ev.layer_first_seen || {};
  const pick = (...ks) => ks.map((k) => L[k]).filter(Boolean).sort()[0] || null;
  const zh = (ev.items || []).filter((it) => hasCJK(it.title) || it.metrics?.has_zh_readme).map((it) => it.published_at).sort()[0] || null;
  return [
    { key: "fact", label: "事实", ts: pick("fact") },
    { key: "primary", label: "一手", ts: pick("primary", "money") },
    { key: "hype", label: "扩散", ts: pick("hype", "discussion") },
    { key: "zh", label: "中文", ts: zh },
  ];
}

export function debounce(fn, ms = 250) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

export function h(html) {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

/** /api/events params for the feed. The server cuts to `limit` after sorting, so for 按最新 the threshold must be
 * applied on the server first: otherwise the 1000 newest events (≈2 days on 科技) leave only a handful ≥50.
 * 按热度 / 按分数 keep loading everything (min_score 0) and the slider filters locally, as before.
 * 「适合我优先」 is sorted in the browser on top of the 按热度 list. */
export function feedQuery({ board, sort, threshold, showAll }) {
  const s = sort === "fit" ? "hot" : sort || "hot";
  const min = s === "new" && !showAll && typeof threshold === "number" ? threshold : 0;
  return { board, min_score: min, limit: 1000, sort: s };
}
