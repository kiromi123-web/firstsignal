// node --test tests/js/feedquery.test.mjs  (pure-JS; util.js has no imports)
import test from "node:test";
import assert from "node:assert/strict";
import { feedQuery } from "../../src/firstsignal/web/static/js/util.js";

test("按最新 sends the threshold, so the server filters before the 1000 cut", () => {
  assert.deepEqual(feedQuery({ board: "tech", sort: "new", threshold: 50, showAll: false }),
    { board: "tech", min_score: 50, limit: 1000, sort: "new" });
});

test("按最新 + 显示全部, or no threshold yet: everything", () => {
  assert.equal(feedQuery({ board: "tech", sort: "new", threshold: 50, showAll: true }).min_score, 0);
  assert.equal(feedQuery({ board: "tech", sort: "new", threshold: null, showAll: false }).min_score, 0);
});

test("按热度 / 按分数 / 适合我优先 unchanged: min_score 0, slider filters in the browser", () => {
  for (const sort of ["hot", "score", "", undefined]) {
    const q = feedQuery({ board: "stocks", sort, threshold: 40, showAll: false });
    assert.equal(q.min_score, 0);
    assert.equal(q.limit, 1000);
  }
  assert.equal(feedQuery({ board: "tech", sort: "fit", threshold: 50, showAll: false }).sort, "hot");
  assert.equal(feedQuery({ board: "tech", sort: undefined, threshold: 50, showAll: false }).sort, "hot");
});
