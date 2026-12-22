// Current user / entitlements, shared by the router, nav, chat and views.
import { api } from "./api.js";
import { BOARDS } from "./util.js";

let me = null;

const CUSTOM_CHIPS = ["机会", "风险", "竞品", "政策", "技术", "市场", "融资", "其他"];

export const getMe = () => me;
export const isAdmin = () => !!me?.is_admin;

/** Fetch /api/auth/me. Returns null when login is required. */
export async function loadMe() {
  try {
    me = await api.me();
  } catch (err) {
    if (err.status === 401) { me = null; return null; }
    throw err;
  }
  for (const k of Object.keys(BOARDS)) if (k.startsWith("u:")) delete BOARDS[k];
  // 常驻板块（管理员设的，所有用户都有）和自己的自建板块走同一套情报流页面；can_edit 为 false 的只能看。
  for (const b of [...(me.pinned_boards || []), ...(me.custom_boards || [])]) {
    // 用命令行建的常驻板块要等下一轮扫描才开始采集，不是「进行中」
    const queued = b.pinned && !b.running && !b.last_run_at;
    BOARDS[b.board] = {
      label: b.name, route: `#/b/${b.id}`, chipLabel: "情报类型", custom: b,
      chips: CUSTOM_CHIPS.map((key) => ({ key, cls: key === "风险" ? "chip-policy" : key === "机会" ? "chip-copy" : "chip-access" })),
      empty: queued ? "等待首次采集，下一轮扫描后出现。"
        : b.running || !b.last_run_at ? "首次采集进行中，通常 1–3 分钟，稍后刷新。"
        : b.can_edit === false ? "这个板块暂时没有匹配的情报。" : "这个板块暂时没有匹配的情报，可以调整关键词后再刷新。",
      note: `${b.description || (b.pinned ? "常驻板块" : "自建板块")} · 每 ${me.custom_interval_hours || 6} 小时自动搜索一次${
        b.last_run_at ? "" : queued ? " · 等待首次采集" : " · 首次采集中…"}`,
    };
  }
  return me;
}

export function boardAllowed(board) {
  if (!me) return false;
  return board.startsWith("u:") ? !!BOARDS[board] : (me.boards || []).some((b) => b.id === board);
}
