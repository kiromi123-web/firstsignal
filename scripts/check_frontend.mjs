// Frontend sanity check: parse + link every ES module reachable from main.js (catches duplicate/missing imports).
// Usage: node --experimental-vm-modules scripts/check_frontend.mjs src/firstsignal/web/static/js
import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import vm from "node:vm";
const cache = new Map();
const ctx = vm.createContext({});
function load(path) {
  if (!cache.has(path)) cache.set(path, new vm.SourceTextModule(readFileSync(path, "utf8"), { identifier: path, context: ctx }));
  return cache.get(path);
}
const root = load(resolve(process.argv[2], "main.js"));
try {
  await root.link((spec, ref) => load(resolve(dirname(ref.identifier), spec)));
  console.log(`linked ${cache.size} modules OK`);
} catch (e) { console.log("LINK ERROR:", e.message); process.exit(1); }
