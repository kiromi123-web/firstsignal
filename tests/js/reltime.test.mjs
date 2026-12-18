// node --test tests/js/reltime.test.mjs  (pure-JS; util.js has no imports)
import test from "node:test";
import assert from "node:assert/strict";
import { noteServerDate, now, relTime } from "../../src/firstsignal/web/static/js/util.js";

const MIN = 60e3;
const reset = () => noteServerDate(new Date().toUTCString());

test("client clock 12 min slow: last run 5 min ago (server time) reads 5 分钟前, not 8 分钟后", () => {
  const serverNow = Math.floor(Date.now() / 1000) * 1000; // Date header has 1 s resolution
  const clientNow = serverNow - 12 * MIN;            // user's PC is 12 minutes behind
  noteServerDate(new Date(serverNow).toUTCString(), clientNow);
  // simulate the browser: Date.now() returns client time
  const realNow = Date.now;
  Date.now = () => clientNow;
  try {
    const lastRun = new Date(serverNow - 5 * MIN).toISOString();
    assert.equal(relTime(lastRun), "5 分钟前");
    assert.ok(Math.abs(now() - serverNow) < 1000);
  } finally { Date.now = realNow; reset(); }
});

test("past timestamps never show 后 even when they look future (skew uncalibrated)", () => {
  reset();
  const ahead = new Date(Date.now() + 8 * MIN).toISOString();
  assert.equal(relTime(ahead), "刚刚");
  assert.equal(relTime(new Date(Date.now() + 3 * 86400e3)), "刚刚");
});

test("explicit future times still read 后", () => {
  reset();
  assert.equal(relTime(new Date(Date.now() + 8 * MIN + 5e3), { future: true }), "8 分钟后");
  assert.equal(relTime(new Date(Date.now() + 2 * 3600e3 + 5e3), { future: true }), "2 小时后");
  assert.equal(relTime(new Date(Date.now() + 10e3), { future: true }), "马上");
});

test("ordinary past formatting unchanged", () => {
  reset();
  assert.equal(relTime(new Date(Date.now() - 30e3)), "刚刚");
  assert.equal(relTime(new Date(Date.now() - 3 * 3600e3 - 5e3)), "3 小时前");
  assert.equal(relTime(new Date(Date.now() - 2 * 86400e3 - 5e3)), "2 天前");
  assert.equal(relTime(null), "—");
  assert.equal(relTime("not a date"), "—");
});

test("missing/garbage Date header keeps previous offset", () => {
  noteServerDate(new Date(Date.now() + 5 * MIN).toUTCString());
  const before = now() - Date.now();
  noteServerDate(null);
  noteServerDate("garbage");
  assert.ok(Math.abs(now() - Date.now() - before) < 50);
  reset();
});
