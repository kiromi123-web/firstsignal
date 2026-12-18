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
  for (const b of me.custom_boards || []) {
    BOARDS[b.board] = {
      label: b.name, route: `#/b/${b.id}`, chipLabel: "情报类型", custom: b,
      chips: CUSTOM_CHIPS.map((key) => ({ key, cls: key === "风险" ? "chip-policy" : key === "机会" ? "chip-copy" : "chip-access" })),
      empty: b.running || !b.last_run_at ? "首次采集进行中，通常 1–3 分钟，稍后刷新。" : "这个板块暂时没有匹配的情报，可以调整关键词后再刷新。",
      note: `${b.description || "自建板块"} · 每 ${me.custom_interval_hours || 6} 小时自动搜索一次${b.last_run_at ? "" : " · 首次采集中…"}`,
    };
  }
  return me;
}

export function boardAllowed(board) {
  if (!me) return false;
  return board.startsWith("u:") ? !!BOARDS[board] : (me.boards || []).some((b) => b.id === board);
}
