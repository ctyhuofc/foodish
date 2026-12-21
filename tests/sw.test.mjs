// The service worker (site/sw.js): which pages a notification may open, and what is kept for offline use.
// Runs sw.js with a pretend browser (self, caches, clients, fetch); nothing goes over the network.
// Run: node --test tests/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const SW = readFileSync(new URL("../site/sw.js", import.meta.url), "utf8");
const ORIGIN = "https://www.foodish.ca";

// online: false = no connection at all. status: what the host answers (a number, or a function of the address);
// it used to be always 200, so an error answer from the host was never tried.
function load({ online = true, status = 200 } = {}) {
  const handlers = {}, store = new Map(), opened = [], shown = [];
  const cache = { async put(k, res) { store.set(typeof k === "string" ? k : k.url, res); }, async addAll() {} };
  const self = {
    addEventListener: (type, fn) => { handlers[type] = fn; },
    registration: { showNotification: async (title, opts) => { shown.push([title, opts]); } },
    clients: {
      wins: [],
      async matchAll() { return this.wins; },
      async openWindow(u) { opened.push(u); },
      async claim() {},
    },
  };
  const ctx = {
    self, URL, Promise,
    location: new URL(ORIGIN + "/sw.js"),
    Request: class { constructor(r, init) { Object.assign(this, r, init); } },
    caches: {
      async open() { return cache; },
      async match(k) { return store.get(typeof k === "string" ? k : k.url); },
      async keys() { return []; },
    },
    fetch: async (req) => {
      if (!online) throw new TypeError("offline");
      const code = typeof status === "function" ? status(req.url) : status;
      return { ok: code >= 200 && code < 300, status: code, url: req.url, clone() { return { copy: req.url }; } };
    },
  };
  vm.runInNewContext(SW, ctx);
  return { handlers, store, opened, shown, self };
}
async function push(sw, payload) {
  let done;
  const data = payload === undefined ? null : { json: () => JSON.parse(payload), text: () => payload };
  sw.handlers.push({ data, waitUntil: (p) => { done = p; } });
  await done;
}
// Fire a fetch event and wait for its answer (and for the cache write that follows it).
async function get(sw, url, mode = "no-cors") {
  let answer;
  sw.handlers.fetch({ request: { method: "GET", url, mode }, respondWith: (p) => { answer = p; } });
  const res = await answer;
  await new Promise((r) => setTimeout(r, 0));
  return res;
}
async function tap(sw, data) {
  let done;
  sw.handlers.notificationclick({ notification: { close() {}, data }, waitUntil: (p) => { done = p; } });
  await done;
}

test("a notification opens only this site's pages", async () => {
  const cases = [
    [{ url: "./" }, ORIGIN + "/"],
    [{ url: "/?city=vancouver" }, ORIGIN + "/?city=vancouver"],
    [{ url: ORIGIN + "/?view=map" }, ORIGIN + "/?view=map"],
    [{ url: "https://evil.example/phish" }, ORIGIN + "/"],
    [{ url: "//evil.example/x" }, ORIGIN + "/"],
    [{ url: "javascript:alert(1)" }, ORIGIN + "/"],
    [{ url: "http://www.foodish.ca/" }, ORIGIN + "/"],   // not https: another origin
    [{}, ORIGIN + "/"],
    [null, ORIGIN + "/"],
  ];
  for (const [data, want] of cases) {
    const sw = load();
    await tap(sw, data);
    assert.deepEqual(sw.opened, [want], JSON.stringify(data));
  }
});

test("an open Foodish window is reused, with the same check", async () => {
  const sw = load(), went = [];
  sw.self.clients.wins = [{ focus: async () => {}, navigate: (u) => went.push(u) }];
  await tap(sw, { url: "https://evil.example/" });
  assert.deepEqual(went, [ORIGIN + "/"]);
  assert.deepEqual(sw.opened, []);
});

test("a search in the address is not kept: pages are cached under their plain address", async () => {
  const sw = load();
  await get(sw, ORIGIN + "/?q=tacos&city=vancouver", "navigate");
  await get(sw, ORIGIN + "/app.js");
  await get(sw, "https://raw.githubusercontent.com/x/foodish/main/data/deals.json", "cors");
  await get(sw, "https://tile.openstreetmap.org/1/2/3.png");
  assert.deepEqual([...sw.store.keys()].sort(), [ORIGIN + "/", ORIGIN + "/app.js", "https://raw.githubusercontent.com/x/foodish/main/data/deals.json"].sort());
  for (const k of sw.store.keys()) assert.ok(!k.includes("tacos"), k);
});

test("offline, a link with a search still opens the app", async () => {
  const sw = load({ online: false });
  sw.store.set(ORIGIN + "/", { cached: "app" });
  assert.deepEqual(await get(sw, ORIGIN + "/?q=wings", "navigate"), { cached: "app" });
  assert.deepEqual(await get(sw, ORIGIN + "/", "navigate"), { cached: "app" });
});

const DEALS = "https://raw.githubusercontent.com/x/foodish/main/data/deals.json";
test("when the host is in trouble (429, 500, 503), the saved copy is used", async () => {
  for (const code of [429, 500, 502, 503]) {
    const sw = load({ status: code });
    sw.store.set(DEALS, { saved: "deals" });
    sw.store.set(ORIGIN + "/", { saved: "app" });
    sw.store.set(ORIGIN + "/app.js", { saved: "app.js" });
    assert.deepEqual(await get(sw, DEALS, "cors"), { saved: "deals" }, `deals, ${code}`);
    assert.deepEqual(await get(sw, ORIGIN + "/?city=toronto", "navigate"), { saved: "app" }, `page, ${code}`);
    assert.deepEqual(await get(sw, ORIGIN + "/app.js"), { saved: "app.js" }, `script, ${code}`);
    assert.deepEqual(sw.store.get(DEALS), { saved: "deals" }, "the error never replaces the saved copy");
  }
});

test("with no saved copy, the host's error is passed on as it is", async () => {
  const sw = load({ status: 503 });
  const res = await get(sw, DEALS, "cors");
  assert.equal(res.status, 503);
  assert.equal(sw.store.size, 0);
});

test("other answers are not replaced by a saved copy: a missing file, a map tile from another site", async () => {
  const sw = load({ status: (url) => (url.includes("tile") ? 0 : 404) });  // 0 = a no-cors answer the page can't read
  sw.store.set(DEALS, { saved: "deals" });
  assert.equal((await get(sw, DEALS, "cors")).status, 404);
  assert.equal((await get(sw, "https://tile.openstreetmap.org/1/2/3.png")).status, 0);
});

test("a good answer is used and saved, even if an older copy exists", async () => {
  const sw = load();
  sw.store.set(DEALS, { saved: "old" });
  assert.equal((await get(sw, DEALS, "cors")).status, 200);
  assert.deepEqual(sw.store.get(DEALS), { copy: DEALS });
});

test("a push message is always shown, whatever it carries", async () => {
  const cases = [
    ['{"title":"3 deals near you today","body":"Wing night + 2 more","tag":"daily-2026-12-21"}', "3 deals near you today", "Wing night + 2 more"],
    ["null", "Deals near you today", "Open Foodish to see what's on."],   // this one used to throw, and nothing was shown
    ["42", "Deals near you today", "Open Foodish to see what's on."],
    ['"hi"', "Deals near you today", "Open Foodish to see what's on."],
    ["not json", "Foodish", "not json"],
    [undefined, "Deals near you today", "Open Foodish to see what's on."],
  ];
  for (const [payload, title, body] of cases) {
    const sw = load();
    await push(sw, payload);
    assert.equal(sw.shown.length, 1, String(payload));
    assert.equal(sw.shown[0][0], title, String(payload));
    assert.equal(sw.shown[0][1].body, body, String(payload));
  }
});

test("everything the page and its notifications need is kept for offline use", async () => {
  const { existsSync } = await import("node:fs");
  const shell = JSON.parse(/const SHELL = (\[.*?\]);/.exec(SW)[1]);
  for (const f of shell) if (f !== "./") assert.ok(existsSync(new URL("../site/" + f, import.meta.url)), f);
  assert.ok(shell.includes("icon-192.png"), "the notification icon");
});

test("SHELL lists the start page, and CACHE has a version", () => {
  assert.match(SW, /const CACHE = "foodish-v\d+";/);
  assert.match(SW, /const SHELL = \["\.\/",/);
});
