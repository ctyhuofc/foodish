// Foodish API — a tiny Cloudflare Worker (free plan) that stores:
//   * alert sign-ups (push subscriptions + rough location)  -> KV namespace SUBS
//   * "share a deal" submissions                             -> KV namespace SUBMISSIONS
// Secrets: ADMIN_TOKEN (wrangler secret put ADMIN_TOKEN)
// Optional: TIPS_ENABLED = "1" opens /submit (deal tips by API; README step 6). Without it /submit answers 404.
//
// Cloudflare's free plan, as documented in Dec 2026 (developers.cloudflare.com, Workers and KV "Limits"):
//   * 50 calls to storage per request (a read of up to 100 keys at once counts as one call)
//   * 1,000 new or changed stored items per day; 100,000 reads per day
// Everything below is built to stay inside those: lists are read 100 at a time and sent in pages,
// and a sign-up that changes nothing isn't written again.

// Generous boxes around each city Foodish covers (see cities.json), with the city centre as fallback.
// When you add a city to cities.json, add it here too (tests/test_cities.py checks).
const CITY_AREAS = [
  { id: "edmonton", lat: 53.544, lng: -113.491, south: 53, north: 54, west: -114.2, east: -113 },
  { id: "vancouver", lat: 49.283, lng: -123.121, south: 48.9, north: 49.6, west: -123.6, east: -122.4 },
  { id: "toronto", lat: 43.653, lng: -79.383, south: 43.3, north: 44.2, west: -80.0, east: -78.8 },
];

const ALLOWED_ORIGINS = ["https://www.foodish.ca", "https://foodish.ca", "http://localhost:8000"];

function cors(req) {
  const o = req.headers.get("origin") || "";
  return {
    "access-control-allow-origin": ALLOWED_ORIGINS.includes(o) ? o : ALLOWED_ORIGINS[0],
    "access-control-allow-methods": "GET,POST,OPTIONS",
    "access-control-allow-headers": "content-type,authorization",
    vary: "origin",
  };
}
const json = (req, body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...cors(req) } });

// The push services real browsers use. A sign-up must point at one of these, so nobody can make the daily
// alert job call their own server (or a server that never answers). Keep in step with PUSH_HOSTS in pipeline/notify.py.
//   fcm.googleapis.com         Chrome, Android, Samsung Internet, Opera, Brave and other Chromium browsers
//   *.push.services.mozilla.com  Firefox (desktop and Android): updates.push.services.mozilla.com
//   *.notify.windows.com       Microsoft Edge on Windows (e.g. wns2-par02p.notify.windows.com)
//   *.push.apple.com           Safari on Mac, and iPhone/iPad Home Screen apps: web.push.apple.com
const PUSH_HOSTS = ["fcm.googleapis.com"];
const PUSH_HOST_ENDINGS = [".push.services.mozilla.com", ".notify.windows.com", ".push.apple.com"];

// A browser key as bytes (base64url, or plain base64; padding optional), or null if it isn't one.
function keyBytes(s) {
  if (typeof s !== "string" || s.length > 200 || !/^[A-Za-z0-9_+/-]+={0,2}$/.test(s)) return null;
  const t = s.replace(/=+$/, "").replace(/-/g, "+").replace(/_/g, "/");
  try { return Uint8Array.from(atob(t + "===".slice((t.length + 3) % 4)), (c) => c.charCodeAt(0)); } catch { return null; }
}
// Is this a real browser push sign-up? Only looks at the data: no storage, no network.
async function goodSubscription(sub) {
  const e = sub?.endpoint;
  if (typeof e !== "string" || e.length > 1000 || !/^[\x21-\x7e]+$/.test(e)) return false; // no spaces or odd characters
  let u;
  try { u = new URL(e); } catch { return false; }
  const h = u.hostname;
  if (u.protocol !== "https:" || u.username || u.password || u.port) return false;
  if (!PUSH_HOSTS.includes(h) && !PUSH_HOST_ENDINGS.some((end) => h.endsWith(end))) return false;
  if (!e.startsWith(`https://${h}/`)) return false; // the address as written must name that same host (no backslash or "@" tricks)
  const p256dh = keyBytes(sub.keys?.p256dh), auth = keyBytes(sub.keys?.auth);
  if (!(p256dh && p256dh.length === 65 && p256dh[0] === 4 && auth && auth.length === 16)) return false;
  // The browser's key must also be a real point on the P-256 curve, or the alert can't be encrypted for it.
  try { await crypto.subtle.importKey("raw", p256dh, { name: "ECDH", namedCurve: "P-256" }, false, []); return true; } catch { return false; }
}

async function sha(s) {
  const b = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, "0")).join("").slice(0, 32);
}
// What went wrong decides the answer: the sender's mistake is a 4xx, the service's own trouble is a 503.
// (Until Dec 2026 everything was "400 bad request", so a storage hiccup looked like a wrong password.)
class Refused extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

const MAX_BODY = 4000; // bytes; a real sign-up is under 2,000
async function body(req) {
  // Refuse a big body before reading it. The header can be missing or wrong, so the body is also
  // counted as it arrives, and reading stops the moment it is past the limit.
  if (+req.headers.get("content-length") > MAX_BODY) throw new Refused(413, "too large");
  let text;
  if (req.body && typeof req.body.getReader === "function") {
    const reader = req.body.getReader(), parts = [];
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BODY) { await reader.cancel().catch(() => {}); throw new Refused(413, "too large"); }
      parts.push(value);
    }
    const all = new Uint8Array(size);
    let at = 0;
    for (const part of parts) { all.set(part, at); at += part.byteLength; }
    text = new TextDecoder().decode(all);
  } else {
    text = await req.text();
    if (text.length > MAX_BODY) throw new Refused(413, "too large");
  }
  let b;
  try { b = JSON.parse(text); } catch { throw new Refused(400, "bad request"); }
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new Refused(400, "bad request");
  return b;
}

// ---- the owner's lists ----
const PAGE = 500;      // items sent per page
const BULK = 100;      // Cloudflare reads at most 100 keys in one call
const MAX_CALLS = 40;  // storage calls one request may make (the free plan allows 50)
// One page of a list: one call for the names, then one call per 100 items. 500 items = 6 calls.
async function readPage(ns, cursor) {
  const page = await ns.list({ limit: PAGE, ...(cursor ? { cursor } : {}) });
  const names = page.keys.map((k) => k.name), items = [];
  for (let i = 0; i < names.length; i += BULK) {
    const batch = names.slice(i, i + BULK);
    const found = await ns.get(batch, "text"); // a Map of name -> text (null if it was deleted meanwhile)
    for (const name of batch) {
      const v = found.get(name);
      if (v == null) continue;
      try { items.push(JSON.parse(v)); } catch { /* one unreadable item never hides the rest */ }
    }
  }
  return { items, cursor: page.list_complete ? null : page.cursor, calls: 1 + Math.ceil(names.length / BULK) };
}
// GET /subscriptions?paged=1[&cursor=...] answers { <name>: [...], cursor } one page at a time; the daily
// robot (pipeline/notify.py) asks again with the cursor until it comes back null. That works at any size.
// Without "paged" the answer is the plain list, as it always was, for as long as it fits in one request.
async function sendList(req, url, ns, name) {
  const cursor = (url.searchParams.get("cursor") || "").slice(0, 2000);
  if (url.searchParams.get("paged")) {
    const page = await readPage(ns, cursor);
    return json(req, { [name]: page.items, cursor: page.cursor });
  }
  const all = [];
  let next = "", calls = 0;
  do {
    const page = await readPage(ns, next);
    all.push(...page.items);
    next = page.cursor; calls += page.calls;
  } while (next && calls + 1 + PAGE / BULK <= MAX_CALLS);
  if (next) return json(req, { error: `too many to send at once: ask for ${url.pathname}?paged=1` }, 503);
  return json(req, all);
}

// ---- limits on sign-ups ----
// Sign-ups need no login, by design (anyone can turn on alerts). Three things keep that from being abused:
//   1. they must come from the Foodish app's own address (another website can't sign its visitors up);
//   2. one sender gets a number of tries an hour. This is counted in the worker's memory, which Cloudflare
//      restarts now and then and keeps per data centre: it stops one computer looping, not a determined
//      attacker with many addresses. Nothing about the sender is stored;
//   3. there's a ceiling on how many sign-ups are stored at all, far above what Foodish has. Raise
//      MAX_SIGNUPS when the real number gets near it.
const PER_HOUR = { subscribe: 30, unsubscribe: 60, submit: 10 };
const HOUR = 60 * 60 * 1000;
const MAX_SIGNUPS = 5000;
const COUNT_FRESH = 5 * 60 * 1000; // how long a count of stored sign-ups is trusted (it costs storage calls)
const tries = new Map();           // "<what>|<sender>" -> { n, until }
const counts = new WeakMap();      // storage -> { n, at }

// Who is asking: the address Cloudflare saw. A home or phone gets a whole block of new-style (IPv6)
// addresses, so those are counted by their first half.
function sender(req) {
  let ip = (req.headers.get("cf-connecting-ip") || "unknown").toLowerCase();
  if (ip.includes(":") && ip.includes(".")) ip = ip.slice(ip.lastIndexOf(":") + 1); // an old-style address written the new way
  if (!ip.includes(":")) return ip;
  const [head, tail = ""] = ip.split("::");
  const h = head.split(":").filter(Boolean), t = tail.split(":").filter(Boolean);
  const full = ip.includes("::") ? [...h, ...Array(Math.max(8 - h.length - t.length, 0)).fill("0"), ...t] : h;
  return full.slice(0, 4).join(":");
}
function allow(what, req) {
  const now = Date.now(), key = `${what}|${sender(req)}`;
  if (tries.size > 20000) { for (const [k, v] of tries) if (v.until <= now) tries.delete(k); if (tries.size > 20000) tries.clear(); }
  let t = tries.get(key);
  if (!t || t.until <= now) { t = { n: 0, until: now + HOUR }; tries.set(key, t); }
  t.n += 1;
  if (t.n > PER_HOUR[what]) throw new Refused(429, "too many tries from this address: try again in an hour");
}
const fromTheApp = (req) => ALLOWED_ORIGINS.includes(req.headers.get("origin") || "");

// How many sign-ups are stored, counted up to the ceiling: one storage call per 1,000.
async function storedSignUps(ns) {
  const seen = counts.get(ns);
  if (seen && Date.now() - seen.at < COUNT_FRESH) return seen.n;
  let n = 0, cursor;
  do {
    const page = await ns.list({ limit: 1000, ...(cursor ? { cursor } : {}) });
    n += page.keys.length;
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor && n < MAX_SIGNUPS);
  counts.set(ns, { n, at: Date.now() });
  return n;
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { headers: cors(req) });
    // Without ADMIN_TOKEN set, "Bearer undefined" would otherwise match: admin stays off until it's configured.
    const admin = Boolean(env.ADMIN_TOKEN) && req.headers.get("authorization") === `Bearer ${env.ADMIN_TOKEN}`;

    try {
      if (req.method === "POST" && url.pathname === "/subscribe") {
        if (!fromTheApp(req)) throw new Refused(403, "sign-ups come from the Foodish app");
        allow("subscribe", req);
        const b = await body(req);
        const sub = b.subscription;
        if (!(await goodSubscription(sub))) return json(req, { error: "bad subscription" }, 400);
        const rec = {
          subscription: { endpoint: sub.endpoint, keys: { p256dh: sub.keys.p256dh, auth: sub.keys.auth } },
          lat: Math.round(+b.lat * 1000) / 1000, lng: Math.round(+b.lng * 1000) / 1000,
          radius_km: Math.min(Math.max(+b.radius_km || 5, 1), 25),
          categories: (Array.isArray(b.categories) ? b.categories : []).slice(0, 8).map((c) => String(c).slice(0, 30)),
          updated: new Date().toISOString(),
        };
        // A subscriber must be in or near a city Foodish covers; anything else falls back to the nearest
        // city's centre, so a bad or far-away location can't sign up for alerts it will never get.
        const home = CITY_AREAS.find((c) => rec.lat > c.south && rec.lat < c.north && rec.lng > c.west && rec.lng < c.east);
        if (!home) {
          const nearest = CITY_AREAS.map((c) => ({ c, d: Math.hypot(rec.lat - c.lat, rec.lng - c.lng) }))
            .filter((x) => Number.isFinite(x.d)).sort((a, b) => a.d - b.d)[0];
          const c = nearest ? nearest.c : CITY_AREAS[0];
          rec.lat = c.lat; rec.lng = c.lng;
        }
        const key = await sha(sub.endpoint);
        const before = await env.SUBS.get(key, "text");
        if (before === null) {
          if ((await storedSignUps(env.SUBS)) >= MAX_SIGNUPS) throw new Refused(503, "alerts are full for now");
        } else {
          // Signing up again with nothing changed (alerts switched off and on, or a browser renewing its
          // sign-up) isn't written again: the free plan stores 1,000 new or changed items a day.
          let old = null;
          try { old = JSON.parse(before); } catch { /* unreadable: write it afresh */ }
          if (old && JSON.stringify({ ...old, updated: "" }) === JSON.stringify({ ...rec, updated: "" })) return json(req, { ok: true });
        }
        await env.SUBS.put(key, JSON.stringify(rec));
        if (before === null && counts.has(env.SUBS)) counts.get(env.SUBS).n += 1;
        return json(req, { ok: true });
      }
      if (req.method === "POST" && url.pathname === "/unsubscribe") {
        if (!admin) allow("unsubscribe", req); // the daily robot removes expired sign-ups with the admin token: no limit
        const b = await body(req);
        if (typeof b.endpoint === "string" && b.endpoint && b.endpoint.length <= 1000) {
          await env.SUBS.delete(await sha(b.endpoint));
        }
        return json(req, { ok: true });
      }
      // Deal tips by API are off unless TIPS_ENABLED is "1" (the app sends tips by email: TIPS in site/config.js).
      if (req.method === "POST" && url.pathname === "/submit" && env.TIPS_ENABLED === "1") {
        if (!fromTheApp(req)) throw new Refused(403, "tips come from the Foodish app");
        allow("submit", req);
        const b = await body(req);
        const rec = {
          restaurant: String(b.restaurant || "").slice(0, 120), deal: String(b.deal || "").slice(0, 300),
          url: String(b.url || "").slice(0, 300), at: new Date().toISOString(),
        };
        if (!rec.restaurant || !rec.deal) return json(req, { error: "missing fields" }, 400);
        await env.SUBMISSIONS.put(`${rec.at}-${crypto.randomUUID().slice(0, 6)}`, JSON.stringify(rec), { expirationTtl: 60 * 60 * 24 * 60 });
        return json(req, { ok: true });
      }
      if (req.method === "GET" && url.pathname === "/subscriptions" && admin) return await sendList(req, url, env.SUBS, "subscriptions");
      if (req.method === "GET" && url.pathname === "/submissions" && admin) return await sendList(req, url, env.SUBMISSIONS, "submissions");
      return json(req, { error: "not found" }, 404);
    } catch (e) {
      if (e instanceof Refused) return json(req, { error: e.message }, e.status);
      // Anything else is the service's own trouble (storage refused or unreachable), not the sender's.
      // The reason goes to Cloudflare's log only; the answer never repeats it.
      console.error("Foodish alerts service:", e && e.message);
      return json(req, { error: "the alerts service had a problem of its own" }, 503);
    }
  },
};
