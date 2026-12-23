// A small pretend browser for tests/app.test.mjs. It runs the REAL site/config.js, deal-state.js, sky.js,
// app-state.js and app.js in a node vm: a page made of blank elements, a clock the test sets, timers the test
// fires, and a fetch the test answers. Nothing goes over the network and nothing is installed.
//
// It is not a real browser: there is no layout and no CSS, and elements are found by id only. It checks what
// the app writes (text, html, the address, storage, notifications) and that nothing throws.
import { readFileSync } from "node:fs";
import vm from "node:vm";

const SITE = new URL("../site/", import.meta.url);
const read = (f) => readFileSync(new URL(f, SITE), "utf8");
const FILES = ["config.js", "deal-state.js", "sky.js", "app-state.js", "app.js"];
const ORIGIN = "https://www.foodish.ca";

class El {
  constructor(id) {
    this.id = id || ""; this.textContent = ""; this._html = ""; this.hidden = false; this.value = ""; this.disabled = false;
    this.title = ""; this.href = ""; this.className = ""; this.style = {}; this.dataset = {}; this.attrs = {}; this.children = []; this._q = {};
    const cls = new Set();
    this.classList = { toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)), contains: (c) => cls.has(c), add: (c) => cls.add(c), remove: (c) => cls.delete(c) };
  }
  set innerHTML(v) { this._html = String(v); }
  get innerHTML() { return this._html; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  addEventListener(t, fn) { (this["_on" + t] ||= []).push(fn); }
  append(...xs) { for (const x of xs) { if (typeof x === "string") this.textContent += x; else { this.children.push(x); this.textContent += x.textContent; } } }
  appendChild(x) { this.children.push(x); return x; }
  insertBefore(x) { this.children.push(x); return x; }
  remove() {}
  focus() {}
  click() { if (this.onclick) return this.onclick({ target: this }); }
  scrollIntoView() {}
  reportValidity() { return true; }
  reset() {}
  closest() { return null; }
  querySelector(sel) { if (sel === ".map-note") return null; return (this._q[sel] ||= new El(sel)); }
  querySelectorAll() { return []; }
}

// A reply the app's fetch can read. json: the file (an object), or text that isn't JSON (a Wi-Fi sign-in page).
export const reply = (json, status = 200) => ({
  ok: status >= 200 && status < 300, status,
  async json() { return typeof json === "string" ? JSON.parse(json) : json; },
});
export const never = () => new Promise(() => {}); // a connection that stalls: no answer, no error

/* Options:
 *   url            the address the page is opened at ("/", "/?city=vancouver&cat=wings")
 *   now            the moment, in ms (default Tue 17 Nov 2026, 5:30 pm in Edmonton)
 *   storage        what's saved on the phone: { city: "toronto", nearbyWatch: true, … } (the app's own keys)
 *   historyState   the note on this history entry (null = opened fresh; a reload keeps the old one)
 *   desktop        true = a screen 1024 px wide or more
 *   location       "prompt" | "granted" | "denied" (the browser's location permission)
 *   position       { lat, lng } answers at once | "denied" | "pending" (never answers)
 *   notification   "default" | "granted" | "denied";  notificationAnswer: what the visitor answers when asked
 *   sw             "ok" | "never-active" (installs but never becomes ready) | "fail" (can't register)
 *   controlled     true = a service worker from an earlier visit is already in charge of the page (default: a first visit)
 *   fetch          (url, init) => reply(...) | never()        (none given = "Failed to fetch")
 */
export function open(o = {}) {
  const opt = { url: "/", now: Date.parse("2026-11-17T23:30:00Z"), storage: {}, historyState: null, desktop: false, location: "prompt",
    position: "pending", notification: "default", notificationAnswer: "denied", sw: "ok", fetch: null, ...o };
  const els = new Map();
  const el = (id) => { if (!els.has(id)) els.set(id, new El(id)); return els.get(id); };
  const lookPicks = ["auto", "day", "night"].map((v) => { const e = new El(); e.dataset.lookPick = v; return e; });
  const viewBtns = ["list", "map"].map((v) => { const e = new El(); e.dataset.view = v; return e; });
  const docListeners = {}, winListeners = {}, swListeners = {}, timers = [], intervals = [];
  const log = { fetches: [], history: [], notifications: [], warnings: [], errors: [], watches: 0, watchesCleared: 0 };
  let nowMs = opt.now;
  class FakeDate extends Date {
    constructor(...a) { if (a.length === 0) super(nowMs); else super(...a); }
    static now() { return nowMs; }
  }
  const u0 = new URL(ORIGIN + opt.url);
  const location = { pathname: u0.pathname, search: u0.search, hash: u0.hash, origin: u0.origin,
    get href() { return this.origin + this.pathname + this.search + this.hash; }, set href(v) { log.navigated = v; } };
  const history = {
    state: opt.historyState,
    _set(kind, st, url) { const u = new URL(url, ORIGIN); location.pathname = u.pathname; location.search = u.search; location.hash = u.hash; this.state = st; log.history.push(`${kind} ${u.pathname}${u.search}${u.hash}`); },
    pushState(st, t, url) { this._set("push", st, url); }, replaceState(st, t, url) { this._set("replace", st, url); },
  };
  const ls = new Map(Object.entries(opt.storage).map(([k, v]) => ["foodish:" + k, JSON.stringify(v)]));
  const localStorage = { getItem: (k) => (ls.has(k) ? ls.get(k) : null), setItem: (k, v) => { ls.set(k, String(v)); } };
  const geo = { asks: [], watchers: [] };
  const geolocation = {
    getCurrentPosition(ok, fail) {
      geo.asks.push({ ok, fail });
      if (opt.position && typeof opt.position === "object") ok({ coords: { latitude: opt.position.lat, longitude: opt.position.lng } });
      else if (opt.position === "denied") fail({ code: 1 });
    },
    watchPosition(ok) { geo.watchers.push(ok); log.watches++; return geo.watchers.length; },
    clearWatch() { log.watchesCleared++; },
  };
  const swReg = {
    pushManager: { async getSubscription() { return null; }, async subscribe() { return { endpoint: "https://fcm.googleapis.com/fcm/send/x", toJSON() { return {}; } }; } },
    showNotification(title, opts) { log.notifications.push({ title, ...opts }); },
  };
  const serviceWorker = {
    async register() { if (opt.sw === "fail") throw new Error("install failed"); return swReg; },
    get ready() { return opt.sw === "ok" ? Promise.resolve(swReg) : new Promise(() => {}); }, // never active: never settles, as in browsers
    async getRegistration() { return opt.sw === "ok" ? swReg : undefined; },
    // No worker is in charge of a first visit's page; one takes charge a moment later (b.workerTakesOver()).
    controller: opt.controlled ? {} : null,
    addEventListener(t, fn, o) { (swListeners[t] ||= []).push({ fn, once: !!(o && o.once) }); },
  };
  const Notification = function (title, opts) { log.notifications.push({ title, ...opts }); };
  Notification.permission = opt.notification;
  Notification.requestPermission = async () => { Notification.permission = opt.notificationAnswer; return Notification.permission; };
  const document = {
    documentElement: { dataset: { look: "night" } }, title: "", hidden: false, visibilityState: "visible",
    body: new El("body"), head: new El("head"),
    getElementById: el,
    querySelector: (sel) => el("q:" + sel),
    querySelectorAll: (sel) => (sel === "[data-look-pick]" ? lookPicks : sel.includes("[data-view]") ? viewBtns : []),
    createElement: (tag) => new El("<" + tag + ">"),
    addEventListener(t, fn) { (docListeners[t] ||= []).push(fn); },
  };
  const ctx = {
    document, location, history, localStorage, URL, URLSearchParams, Intl, Math, JSON, Promise, Blob, Uint8Array, Map, Set, Object, Array, String, Number,
    isNaN, parseInt, parseFloat, encodeURIComponent, atob, btoa, Error, TypeError, AbortController,
    console: { log() {}, warn: (...a) => log.warnings.push(a.join(" ")), error: (...a) => log.errors.push(a.map(String).join(" ")) },
    Date: FakeDate,
    navigator: { userAgent: "Mozilla/5.0 (Linux; Android 14) Chrome/130", onLine: true, geolocation, serviceWorker,
      permissions: { query: async () => ({ state: opt.location }) } },
    matchMedia: (q) => ({ matches: q.includes("min-width") ? opt.desktop : false, addEventListener() {} }),
    fetch: async (url, init) => { log.fetches.push(String(url)); if (!opt.fetch) throw new TypeError("Failed to fetch"); return opt.fetch(String(url), init); },
    setTimeout: (fn, ms) => { timers.push({ fn, at: nowMs + (ms || 0) }); return timers.length; },
    clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].fn = null; },
    setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
    addEventListener: (t, fn) => { (winListeners[t] ||= []).push(fn); },
    scrollTo() {}, Notification, PushManager: function () {},
  };
  ctx.window = ctx; ctx.self = ctx;
  vm.createContext(ctx);
  const settle = async (n = 30) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
  const saved = (k) => (ls.has("foodish:" + k) ? JSON.parse(ls.get("foodish:" + k)) : undefined);
  const b = {
    opt, ctx, el, log, geo, Notification, history, location, saved, settle,
    get state() { return ctx.__foodish.state; },
    get address() { return location.pathname + location.search + location.hash; },
    // Time passes: timers that have come due are fired (in order), then promises get to run.
    async wait(ms) {
      nowMs += ms;
      for (const t of timers.slice().sort((x, y) => x.at - y.at)) if (t.fn && t.at <= nowMs) { const fn = t.fn; t.fn = null; fn(); }
      await settle();
    },
    async minute(turns = 30) { nowMs += 60000; for (const i of intervals) i.fn(); await settle(turns); },    // the app's once-a-minute timer
    async gps(lat, lng) { for (const w of geo.watchers) w({ coords: { latitude: lat, longitude: lng } }); await settle(); }, // a fix for the nearby watch
    docEvent(type, ev = {}) { for (const fn of docListeners[type] || []) fn(ev); },
    winEvent(type, ev = {}) { for (const fn of winListeners[type] || []) fn(ev); },
    // A click on something render() drew: the app finds it with target.closest(), which answers with these data-* values.
    async clickData(dataset) { const t = new El(); t.dataset = dataset; b.docEvent("click", { target: { closest: (sel) => (sel === ".bldg" ? null : t) } }); await settle(); },
    async pick(id, dataset) { el(id).onclick({ target: { closest: () => ({ dataset }) } }); await settle(); },   // a chip inside #cats, #cityPanel, …
    async tap(id) { el(id).click(); await settle(); },   // not awaited: a tap that is still being dealt with must not hold the test
    async back(url, state = null) { const u = new URL(url, ORIGIN); location.pathname = u.pathname; location.search = u.search; location.hash = u.hash; history.state = state; b.winEvent("popstate", {}); await settle(); },
    async workerTakesOver() { serviceWorker.controller = {}; for (const l of (swListeners.controllerchange || []).splice(0)) { l.fn(); if (!l.once) swListeners.controllerchange.push(l); } await settle(); },
    async tabShown() { b.docEvent("visibilitychange"); await settle(); },
    screen() { return { count: el("count").textContent, status: el("status").textContent, list: el("listTop").innerHTML + el("listBottom").innerHTML, city: el("cityName").textContent, updated: el("updated").textContent }; },
    // The same tab reloaded (or restored): same address, same saved things, same note on the history entry.
    reload(more = {}) {
      const storage = Object.fromEntries([...ls].map(([k, v]) => [k.replace(/^foodish:/, ""), JSON.parse(v)]));
      return open({ ...opt, url: b.address, storage, historyState: history.state, now: nowMs, ...more });
    },
  };
  for (const f of FILES) vm.runInContext(read(f), ctx, { filename: "site/" + f });
  return b;
}
