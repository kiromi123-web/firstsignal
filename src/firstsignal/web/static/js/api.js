// JSON API client.
import { noteServerDate } from "./util.js";

async function req(path, opts = {}) {
  const init = { ...opts, headers: { Accept: "application/json", ...(opts.headers || {}) } };
  if (opts.json !== undefined) { init.body = JSON.stringify(opts.json); init.headers["Content-Type"] = "application/json"; delete init.json; }
  const res = await fetch(path, init);
  noteServerDate(res.headers.get("Date"));
  let body = null;
  try { body = await res.json(); } catch { /* non-JSON */ }
  if (!res.ok) {
    const err = new Error((body && body.detail) || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return body;
}

const qs = (params) => {
  const u = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") u.set(k, v); });
  const s = u.toString();
  return s ? `?${s}` : "";
};

export const api = {
  stats: (params = {}) => req(`/api/stats${qs(params)}`),
  events: (params = {}) => req(`/api/events${qs(params)}`),
  event: (id) => req(`/api/events/${encodeURIComponent(id)}`),
  cards: () => req("/api/cards"),
  policy: () => req("/api/policy"),
  sources: () => req("/api/sources"),
  run: () => req("/api/run", { method: "POST" }),
  runStatus: (id) => req(`/api/runs/${encodeURIComponent(id)}`),
  me: () => req("/api/auth/me"),
  adminBoardPin: (id) => req(`/api/admin/boards/${id}/pin`, { method: "POST" }),
  adminBoardUnpin: (id) => req(`/api/admin/boards/${id}/unpin`, { method: "POST" }),
  sourceUpdate: (name, b) => req(`/api/admin/sources/${encodeURIComponent(name)}`, { method: "PATCH", json: b }),
  sourceSetKey: (name, cred, value) => req(`/api/admin/sources/${encodeURIComponent(name)}/credentials/${encodeURIComponent(cred)}`, { method: "PUT", json: { value } }),
  sourceDeleteKey: (name, cred) => req(`/api/admin/sources/${encodeURIComponent(name)}/credentials/${encodeURIComponent(cred)}`, { method: "DELETE" }),
  boardSuggest: (name, description) => req("/api/boards/suggest", { method: "POST", json: { name, description } }),
  boardCreate: (b) => req("/api/boards", { method: "POST", json: b }),
  boardUpdate: (id, b) => req(`/api/boards/${id}`, { method: "PATCH", json: b }),
  boardDelete: (id) => req(`/api/boards/${id}`, { method: "DELETE" }),
  boardRun: (id) => req(`/api/boards/${id}/run`, { method: "POST" }),
  follows: () => req("/api/follows"),
  followAdd: (target, platform) => req("/api/follows", { method: "POST", json: { target, platform } }),
  followRemove: (id) => req(`/api/follows/${id}`, { method: "DELETE" }),
  followRefresh: (id) => req(`/api/follows/${id}/refresh`, { method: "POST" }),
  followPosts: (params = {}) => req(`/api/follows/posts${qs(params)}`),
  launchProfile: () => req("/api/launch/profile"),
  launchSaveProfile: (b) => req("/api/launch/profile", { method: "PUT", json: b }),
  launchPicks: (params = {}) => req(`/api/launch/picks${qs(params)}`),
  launchLead: (id) => req(`/api/launch/leads/${encodeURIComponent(id)}`),
  launchBrief: (id) => req(`/api/launch/leads/${encodeURIComponent(id)}/brief`, { method: "POST" }),
  launchTool: (id, kind) => req(`/api/launch/leads/${encodeURIComponent(id)}/tools`, { method: "POST", json: { kind } }),
  launchTrack: (params = {}) => req(`/api/launch/track${qs(params)}`),
  projects: () => req("/api/projects"),
  projectAdd: (event_id) => req("/api/projects", { method: "POST", json: { event_id } }),
  projectUpdate: (id, b) => req(`/api/projects/${encodeURIComponent(id)}`, { method: "PATCH", json: b }),
  projectRemove: (id) => req(`/api/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),
};
