// The alerts service (worker/worker.js): which sign-ups it stores, the body size limit, and the routes that stay closed.
// Runs the worker's fetch() with a pretend Cloudflare storage; nothing goes over the network.
// Run: node --test tests/*.test.mjs
import { test, mock } from "node:test";
import assert from "node:assert/strict";
import worker from "../worker/worker.js";

// Pretend KV storage with Cloudflare's documented rules (Dec 2026), so a test fails where the real thing would:
//   * every call is counted, and one request may make at most 50 (the free plan's limit)
//   * list() gives at most `limit` names (1,000 at most) in order, and a cursor for the rest
//   * get() of several keys at once takes at most 100 and counts as one call
const FREE_PLAN_CALLS = 50;
function kv(meter) {
  const m = new Map();
  const call = (what) => {
    meter.calls += 1; meter[what] = (meter[what] || 0) + 1;
    if (meter.calls > FREE_PLAN_CALLS) throw new Error("Too many subrequests.");
    if (meter.broken) throw new Error("KV PUT failed: 429 Too Many Requests");
  };
  const as = (v, type) => (v == null ? null : type === "json" ? JSON.parse(v) : v);
  return {
    m,
    async put(k, v) { call("put"); m.set(k, v); },
    async get(k, type) {
      call("get");
      if (!Array.isArray(k)) return as(m.get(k), type);
      if (k.length > 100) throw new Error("too many keys in one read");
      return new Map(k.map((name) => [name, as(m.get(name), type)]));
    },
    async delete(k) { call("delete"); m.delete(k); },
    async list({ limit = 1000, cursor } = {}) {
      call("list");
      const names = [...m.keys()].sort(), from = cursor ? names.findIndex((n) => n > cursor) : 0;
      const page = from < 0 ? [] : names.slice(from, from + Math.min(limit, 1000));
      const more = from >= 0 && from + page.length < names.length;
      meter.gone?.forEach((n) => m.delete(n)); // items deleted between the list and the read
      return { keys: page.map((name) => ({ name })), list_complete: !more, ...(more ? { cursor: page.at(-1) } : {}) };
    },
  };
}
function fakeEnv(extra = {}) {
  const meter = { calls: 0 };
  return { SUBS: kv(meter), SUBMISSIONS: kv(meter), ADMIN_TOKEN: "test-admin-token", meter, ...extra };
}
// One request to the service; the storage-call count starts afresh, as it does on Cloudflare.
async function ask(env, req) {
  env.meter.calls = 0;
  return worker.fetch(req, env);
}

const API = "https://foodish-api.example.workers.dev";
const APP = "https://www.foodish.ca";
let senders = 0;
const newSender = () => `203.0.${Math.floor(++senders / 250)}.${senders % 250}`; // each test is its own visitor
// A request as the Foodish app in a browser sends it; `headers` can change or remove (null) any of them.
function post(path, body, headers = {}) {
  const h = { "content-type": "application/json", origin: APP, "cf-connecting-ip": newSender(), ...headers };
  for (const k of Object.keys(h)) if (h[k] == null) delete h[k];
  return new Request(API + path, { method: "POST", headers: h, body: typeof body === "string" ? body : JSON.stringify(body) });
}
const admin = (path) => new Request(API + path, { headers: { authorization: "Bearer test-admin-token" } });

const b64url = (bytes) => Buffer.from(bytes).toString("base64url");
// Made-up browser keys of the real shape: a fresh P-256 public key (65 bytes, starts with 4) and 16 random bytes.
async function fakeKeys() {
  const k = await crypto.subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
  const raw = new Uint8Array(await crypto.subtle.exportKey("raw", k.publicKey));
  return { p256dh: b64url(raw), auth: b64url(crypto.getRandomValues(new Uint8Array(16))) };
}
async function signUp(env, endpoint, keys, { headers = {}, ...more } = {}) {
  const res = await ask(env, post("/subscribe", { subscription: { endpoint, keys: keys || (await fakeKeys()) }, lat: 53.54, lng: -113.49, ...more }, headers));
  return { status: res.status, body: await res.json() };
}
// Put made-up sign-ups straight into storage (much faster than signing each one up).
function store(env, n, prefix = "k") {
  for (let i = 0; i < n; i++) {
    env.SUBS.m.set(`${prefix}${String(i).padStart(6, "0")}`, JSON.stringify({ subscription: { endpoint: `https://fcm.googleapis.com/fcm/send/${prefix}${i}` }, lat: 53.54, lng: -113.49 }));
  }
}

test("sign-ups from Chrome, Firefox, Edge and Safari are stored as sent", async () => {
  const endpoints = [
    "https://fcm.googleapis.com/fcm/send/dQw4w9WgXcQ:APA91bHPRgkF3JUikC4ENAHEeMrd41Zxv3hVZjC9KtT8OvPVGJ",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAAABmZ2x0ZXN0aW5nLW5vdC1hLXJlYWwtdG9rZW4",
    "https://wns2-par02p.notify.windows.com/w/?token=BQYAAABmYWtlLXRva2VuLWZvci10ZXN0cw%3d%3d",
    "https://web.push.apple.com/QGuQyavXutnMH3Oxe4kPZ8Ez6ZYB9vAWGfpL1ZsQ8mDd",
  ];
  const env = fakeEnv();
  for (const e of endpoints) {
    const keys = await fakeKeys();
    assert.deepEqual(await signUp(env, e, keys), { status: 200, body: { ok: true } }, e);
    const stored = [...env.SUBS.m.values()].map((v) => JSON.parse(v).subscription).find((s) => s.endpoint === e);
    assert.deepEqual(stored, { endpoint: e, keys });
  }
  assert.equal(env.SUBS.m.size, 4);
});

test("keys with padding or in plain base64 are accepted too", async () => {
  const k = await fakeKeys();
  const std = { p256dh: Buffer.from(k.p256dh, "base64url").toString("base64"), auth: Buffer.from(k.auth, "base64url").toString("base64") };
  const padded = { p256dh: k.p256dh + "=", auth: k.auth + "==" };
  for (const keys of [std, padded]) assert.equal((await signUp(fakeEnv(), "https://fcm.googleapis.com/fcm/send/abc", keys)).status, 200);
});

test("anything that isn't a real browser sign-up is refused and nothing is stored", async () => {
  const good = await fakeKeys();
  const offCurve = Buffer.from(good.p256dh, "base64url"); offCurve[40] ^= 1;
  const cases = [
    ["http://fcm.googleapis.com/fcm/send/abc", good],
    ["https://attacker.example/push", good],
    ["https://fcm.googleapis.com.evil.ca/fcm/send/abc", good],
    ["https://evilfcm.googleapis.com/fcm/send/abc", good],
    ["https://push.apple.com.evil.ca/x", good],
    ["https://user:pw@fcm.googleapis.com/fcm/send/abc", good],
    ["https://fcm.googleapis.com\\@evil.ca/fcm/send/abc", good],
    ["https://fcm.googleapis.com:8443/fcm/send/abc", good],
    ["https://10.0.0.1/push", good],
    ["https://fcm.googleapis.com/" + "a".repeat(1000), good],
    [42, good],
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: "AAAA", auth: good.auth }], // too short
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: good.p256dh + "AAAA", auth: good.auth }], // too long
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: good.p256dh, auth: b64url(new Uint8Array(17)) }],
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: "not base64 at all!!", auth: good.auth }],
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: b64url(offCurve), auth: good.auth }], // not a real key
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: good.p256dh }],
    ["https://fcm.googleapis.com/fcm/send/abc", { p256dh: 7, auth: good.auth }],
  ];
  for (const [endpoint, keys] of cases) {
    const env = fakeEnv();
    assert.deepEqual(await signUp(env, endpoint, keys), { status: 400, body: { error: "bad subscription" } }, String(endpoint));
    assert.equal(env.SUBS.m.size, 0);
  }
});

test("a body that says it's too big is refused before it's read", async () => {
  const env = fakeEnv();
  let read = false;
  const req = {
    method: "POST", url: API + "/subscribe", headers: new Headers({ "content-length": "5000000", origin: APP, "cf-connecting-ip": newSender() }),
    text: async () => { read = true; return "{}"; },
  };
  assert.equal((await worker.fetch(req, env)).status, 413);
  assert.equal(read, false, "the body should not be read");
  // ...and a big body without the header is still refused
  const big = { subscription: { endpoint: "https://fcm.googleapis.com/x", keys: await fakeKeys() }, pad: "x".repeat(5000) };
  assert.equal((await ask(env, post("/subscribe", big))).status, 413);
  assert.equal(env.SUBS.m.size, 0);
});

test("a huge body with no size given is dropped as soon as it passes the limit, not read to the end", async () => {
  const env = fakeEnv();
  const chunk = new Uint8Array(64 * 1024).fill(120), total = 30 * 1024 * 1024;
  let sent = 0, cancelled = false;
  const stream = new ReadableStream({
    pull(c) { if (sent >= total) return c.close(); sent += chunk.length; c.enqueue(chunk); },
    cancel() { cancelled = true; },
  }, { highWaterMark: 0 });
  const req = new Request(API + "/subscribe", { method: "POST", body: stream, duplex: "half",
    headers: { origin: APP, "cf-connecting-ip": newSender() } });
  const res = await ask(env, req);
  assert.equal(res.status, 413);
  assert.ok(sent <= 4 * chunk.length, `read ${sent} bytes of ${total}`);
  assert.ok(cancelled, "the rest of the body should be let go");
  assert.equal(env.meter.calls, 0);
});

test("deal tips by API (/submit) are closed unless TIPS_ENABLED is 1", async () => {
  const tip = { restaurant: "Wing Shack", deal: "Wings 50 cents Wednesday" };
  const off = fakeEnv();
  assert.equal((await ask(off, post("/submit", tip))).status, 404);
  assert.equal(off.SUBMISSIONS.m.size, 0);
  const on = fakeEnv({ TIPS_ENABLED: "1" });
  assert.equal((await ask(on, post("/submit", tip))).status, 200);
  assert.equal(on.SUBMISSIONS.m.size, 1);
  // only from the app, and only so many an hour from one sender
  assert.equal((await ask(on, post("/submit", tip, { origin: "https://evil.example" }))).status, 403);
  const ip = newSender();
  const answers = [];
  for (let i = 0; i < 12; i++) answers.push((await ask(on, post("/submit", tip, { "cf-connecting-ip": ip }))).status);
  assert.deepEqual(answers, [...Array(10).fill(200), 429, 429]);
  assert.equal(on.SUBMISSIONS.m.size, 11);
});

test("the owner's lists need the admin token", async () => {
  const env = fakeEnv();
  await signUp(env, "https://fcm.googleapis.com/fcm/send/abc");
  for (const path of ["/subscriptions", "/submissions"]) {
    for (const headers of [{}, { authorization: "Bearer wrong" }]) {
      for (const q of ["", "?paged=1"]) assert.equal((await ask(env, new Request(API + path + q, { headers }))).status, 404, path + q);
    }
    const ok = await ask(env, admin(path));
    assert.equal(ok.status, 200, path);
  }
  // no token configured at all: still closed
  const bare = fakeEnv({ ADMIN_TOKEN: undefined });
  assert.equal((await ask(bare, new Request(API + "/subscriptions", { headers: { authorization: "Bearer undefined" } }))).status, 404);
});

test("unsubscribe removes a stored sign-up", async () => {
  const env = fakeEnv();
  const e = "https://fcm.googleapis.com/fcm/send/abc";
  await signUp(env, e);
  assert.equal(env.SUBS.m.size, 1);
  await ask(env, post("/unsubscribe", { endpoint: e }));
  assert.equal(env.SUBS.m.size, 0);
  // the daily robot's clean-up has no browser behind it: no Origin, and that's fine
  await signUp(env, e);
  assert.equal((await ask(env, post("/unsubscribe", { endpoint: e }, { origin: null }))).status, 200);
  assert.equal(env.SUBS.m.size, 0);
});

test("unsubscribe: nonsense costs no storage call, and one sender can't empty the list", async () => {
  const env = fakeEnv();
  for (const junk of [{ endpoint: 123 }, { endpoint: { a: 1 } }, { endpoint: "x".repeat(1001) }, {}]) {
    assert.equal((await ask(env, post("/unsubscribe", junk))).status, 200);
    assert.equal(env.meter.calls, 0, JSON.stringify(junk).slice(0, 40));
  }
  for (const junk of ["null", "[]", "not json"]) assert.equal((await ask(env, post("/unsubscribe", junk))).status, 400, junk);
  const ip = newSender(), answers = [];
  for (let i = 0; i < 62; i++) answers.push((await ask(env, post("/unsubscribe", { endpoint: `https://fcm.googleapis.com/x${i}` }, { "cf-connecting-ip": ip }))).status);
  assert.deepEqual(answers, [...Array(60).fill(200), 429, 429]);
  // the daily robot sends the admin token and removes as many expired sign-ups as it needs to
  for (let i = 0; i < 200; i++) {
    const res = await ask(env, post("/unsubscribe", { endpoint: `https://fcm.googleapis.com/y${i}` }, { "cf-connecting-ip": ip, origin: null, authorization: "Bearer test-admin-token" }));
    assert.equal(res.status, 200, `removal ${i}`);
  }
});

// ---- the owner's list at any size ----

test("the sign-up list: every sign-up comes back once, in pages, however many there are", async () => {
  for (const n of [0, 1, 49, 50, 499, 500, 501, 1200, 5000]) {
    const env = fakeEnv();
    store(env, n);
    const got = [];
    let cursor = "", pages = 0;
    do {
      const res = await ask(env, admin("/subscriptions?paged=1" + (cursor ? "&cursor=" + encodeURIComponent(cursor) : "")));
      assert.equal(res.status, 200, `${n} stored, page ${pages + 1}`);
      assert.ok(env.meter.calls <= 10, `${n} stored: one page used ${env.meter.calls} storage calls`);
      const page = await res.json();
      assert.ok(page.subscriptions.length <= 500);
      got.push(...page.subscriptions);
      cursor = page.cursor; pages += 1;
    } while (cursor && pages < 50);
    assert.equal(cursor, null, `${n} stored: the last page says there is no more`);
    assert.equal(new Set(got.map((s) => s.subscription.endpoint)).size, n, `${n} stored`);
    assert.equal(got.length, n);
  }
});

test("the plain list still works where it used to fail (50 or more sign-ups)", async () => {
  // Before: one storage call per sign-up in a single request. Cloudflare's free plan allows 50 per request,
  // so by its documentation the list (and with it every daily alert) fails from about the 50th sign-up.
  for (const n of [0, 49, 50, 120, 1000, 3000]) {
    const env = fakeEnv();
    store(env, n);
    const res = await ask(env, admin("/subscriptions"));
    assert.equal(res.status, 200, `${n} stored`);
    const list = await res.json();
    assert.ok(Array.isArray(list));
    assert.equal(list.length, n);
  }
  // Too many for one request: it says so plainly, never a shortened list.
  const env = fakeEnv();
  store(env, 3001);
  const res = await ask(env, admin("/subscriptions"));
  assert.equal(res.status, 503);
  assert.match((await res.json()).error, /paged=1/);
  // deal tips use the same reader
  const tips = fakeEnv();
  for (let i = 0; i < 130; i++) tips.SUBMISSIONS.m.set(`t${i}`, JSON.stringify({ restaurant: "R", deal: `d${i}` }));
  assert.equal((await (await ask(tips, admin("/submissions"))).json()).length, 130);
  assert.equal((await (await ask(tips, admin("/submissions?paged=1"))).json()).submissions.length, 130);
});

test("one unreadable or just-deleted sign-up never hides the rest", async () => {
  const env = fakeEnv();
  store(env, 150);
  env.SUBS.m.set("k000007", "{ this is not json");
  env.meter.gone = ["k000120"];
  for (const path of ["/subscriptions", "/subscriptions?paged=1"]) {
    const data = await (await ask(env, admin(path))).json();
    assert.equal((Array.isArray(data) ? data : data.subscriptions).length, 148, path);
  }
});

// ---- limits on sign-ups ----

test("sign-ups only come from the Foodish app's own address", async () => {
  const e = "https://fcm.googleapis.com/fcm/send/abc";
  for (const origin of ["https://evil.example", "https://www.foodish.ca.evil.example", "null", null]) {
    const env = fakeEnv();
    assert.deepEqual(await signUp(env, e, null, { headers: { origin } }), { status: 403, body: { error: "sign-ups come from the Foodish app" } }, String(origin));
    assert.equal(env.SUBS.m.size, 0);
    assert.equal(env.meter.calls, 0);
  }
  for (const origin of ["https://www.foodish.ca", "https://foodish.ca", "http://localhost:8000"]) {
    assert.equal((await signUp(fakeEnv(), e, null, { headers: { origin } })).status, 200, origin);
  }
});

test("one sender gets 30 sign-up tries an hour; everyone else is unaffected", async () => {
  mock.timers.enable({ apis: ["Date"], now: new Date("2026-12-21T21:00:00Z") });
  try {
    const env = fakeEnv(), ip = "198.51.100.7", keys = await fakeKeys();
    const flood = (i) => signUp(env, `https://fcm.googleapis.com/fcm/send/flood-${i}`, keys, { headers: { "cf-connecting-ip": ip } });
    const answers = [];
    for (let i = 0; i < 1200; i++) answers.push((await flood(i)).status);
    assert.equal(answers.filter((s) => s === 200).length, 30);
    assert.equal(answers.filter((s) => s === 429).length, 1170);
    assert.equal(env.SUBS.m.size, 30);
    assert.ok(env.meter.put <= 30, "a refused try costs no storage write");
    // a real visitor somewhere else still gets through, and so does the flooder's neighbour
    assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/real")).status, 200);
    assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/real2", null, { headers: { "cf-connecting-ip": "198.51.100.8" } })).status, 200);
    // bad sign-ups count as tries too
    assert.equal((await signUp(env, "https://attacker.example/x", keys, { headers: { "cf-connecting-ip": ip } })).status, 429);
    // an hour later the count starts again
    mock.timers.tick(59 * 60 * 1000);
    assert.equal((await flood("still")).status, 429);
    mock.timers.tick(61 * 1000);
    assert.equal((await flood("later")).status, 200);
  } finally { mock.timers.reset(); }
});

test("new-style (IPv6) addresses are counted by the block a home or phone is given", async () => {
  const env = fakeEnv(), keys = await fakeKeys();
  const from = (ip, i) => signUp(env, `https://fcm.googleapis.com/fcm/send/v6-${ip}-${i}`, keys, { headers: { "cf-connecting-ip": ip } });
  const answers = [];
  for (let i = 0; i < 32; i++) answers.push((await from(`2001:db8:aa:bb::${(i + 1).toString(16)}`, i)).status);  // 32 addresses, one home
  assert.deepEqual(answers, [...Array(30).fill(200), 429, 429]);
  assert.equal((await from("2001:db8:aa:bb:1:2:3:4", "x")).status, 429);   // same block, written out in full
  assert.equal((await from("2001:db8:aa:cc::1", "y")).status, 200);        // next door
  assert.equal((await from("2001:DB8:AA:CC::2", "z")).status, 200);
});

test("there's a ceiling on stored sign-ups, and it's checked without re-counting every time", async () => {
  const env = fakeEnv();
  store(env, 4998);
  assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/a")).status, 200);
  const countedOnce = env.meter.list;
  assert.ok(countedOnce >= 5 && countedOnce <= 6, `first new sign-up counted the list with ${countedOnce} calls`);
  assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/b")).status, 200);
  const full = await signUp(env, "https://fcm.googleapis.com/fcm/send/c");
  assert.deepEqual(full, { status: 503, body: { error: "alerts are full for now" } });
  assert.equal(env.SUBS.m.size, 5000);
  assert.equal(env.meter.list, countedOnce, "later sign-ups reuse the count");
  // someone already signed up can still change their settings
  assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/a", null, { radius_km: 10 })).status, 200);
  assert.equal(env.SUBS.m.size, 5000);
});

test("the count of stored sign-ups is refreshed after five minutes", async () => {
  mock.timers.enable({ apis: ["Date"], now: new Date("2026-12-21T21:00:00Z") });
  try {
    const env = fakeEnv();
    store(env, 5000);
    assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/a")).status, 503);
    for (const k of [...env.SUBS.m.keys()].slice(0, 100)) env.SUBS.m.delete(k); // the daily robot removed 100 expired ones
    assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/a")).status, 503);
    mock.timers.tick(5 * 60 * 1000 + 1);
    assert.equal((await signUp(env, "https://fcm.googleapis.com/fcm/send/a")).status, 200);
  } finally { mock.timers.reset(); }
});

test("signing up again with nothing changed isn't written a second time", async () => {
  const env = fakeEnv(), e = "https://fcm.googleapis.com/fcm/send/abc", keys = await fakeKeys();
  for (let i = 0; i < 5; i++) assert.equal((await signUp(env, e, keys)).status, 200);
  assert.equal(env.meter.put, 1);
  assert.equal((await signUp(env, e, keys, { radius_km: 12 })).status, 200); // a real change is saved
  assert.equal(env.meter.put, 2);
  assert.equal(JSON.parse([...env.SUBS.m.values()][0]).radius_km, 12);
  assert.equal(env.SUBS.m.size, 1);
});

// ---- saying what really went wrong ----

test("the service's own storage trouble is a 503, not the sender's 'bad request'", async () => {
  const env = fakeEnv();
  await signUp(env, "https://fcm.googleapis.com/fcm/send/abc");
  env.meter.broken = true;
  const logged = mock.method(console, "error", () => {});
  const asks = [admin("/subscriptions"), admin("/subscriptions?paged=1"), admin("/submissions"),
    post("/subscribe", { subscription: { endpoint: "https://fcm.googleapis.com/fcm/send/new", keys: await fakeKeys() }, lat: 53.54, lng: -113.49 }),
    post("/unsubscribe", { endpoint: "https://fcm.googleapis.com/fcm/send/abc" })];
  for (const req of asks) {
    const res = await ask(env, req), text = await res.text();
    assert.equal(res.status, 503, req.url);
    assert.doesNotMatch(text, /KV|429|Too Many/, "the reason stays in Cloudflare's log");
  }
  assert.equal(logged.mock.callCount(), asks.length);
  logged.mock.restore();
});

test("the sender's own mistakes are still 4xx", async () => {
  const env = fakeEnv();
  assert.equal((await ask(env, post("/subscribe", "{ not json"))).status, 400);
  assert.equal((await ask(env, post("/subscribe", "null"))).status, 400);
  assert.equal((await ask(env, post("/subscribe", "[1,2]"))).status, 400);
  assert.equal((await ask(env, post("/subscribe", {}))).status, 400);
  assert.equal(env.meter.calls, 0);
});

test("the app can read every answer: each one carries the cross-site header", async () => {
  const env = fakeEnv();
  const reqs = [post("/subscribe", "{ not json"), post("/subscribe", {}, { origin: "https://evil.example" }), post("/nowhere", {})];
  for (const req of reqs) assert.equal((await ask(env, req)).headers.get("access-control-allow-origin"), APP);
});
