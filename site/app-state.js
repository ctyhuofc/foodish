/* The app's small rules that don't touch the page: what the address bar means, which message the status
 * line shows, whether alerts are on, what a "deal nearby" alert says, which alert sign-ups still need
 * deleting, what a visit count sends, which day is chosen, which records of the deals file can be drawn,
 * and the stages of the "tell us a deal" form.
 * No page, no storage, no clock: everything comes in as arguments, so tests/app-state.test.mjs can check
 * every case. Loaded as a plain <script> before app.js (window.FoodishAppState), and as a CommonJS module
 * by the tests. app.js applies the answers to the page. State machines: docs/STATE_MACHINES.md.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.FoodishAppState = api;
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // ---------- the address bar ----------
  //   ?city=vancouver  ?cat=wings  ?day=3 (0 = Sunday)  ?now=1  ?view=map  ?km=2  ?q=tacos  ?look=day (testing)
  // Anything we don't recognise is ignored (null), never guessed.
  function normalizeDay(day, today) {
    if (day == null || !(day >= 0 && day <= 6)) return null;
    return day === today ? null : day;  // "today" is the live view, not a schedule for today
  }
  // search: "?cat=wings&day=3" (or URLSearchParams text). today: 0-6 in the shown city; leave out to keep the day as given.
  function parseLink(search, { cityIds = [], radii = [], today } = {}) {
    const p = new URLSearchParams(search || "");
    const city = (p.get("city") || "").trim().toLowerCase();
    const cat = (p.get("cat") || "").trim().toLowerCase();
    const dayN = parseInt(p.get("day"), 10);
    let day = dayN >= 0 && dayN <= 6 ? dayN : null;
    if (today != null) day = normalizeDay(day, today);
    const radius = parseFloat(p.get("km"));
    const look = p.get("look");
    return {
      city: cityIds.includes(city) ? city : null,
      cat: cat || null,
      day,
      onNow: p.get("now") === "1",
      view: p.get("view") === "map" ? "map" : "list",
      radius: radii.includes(radius) ? radius : null,
      q: p.get("q") || "",
      look: look === "day" || look === "night" ? look : null,
    };
  }
  // The address for the current filters, without the "?". The distance only when it differs from the visitor's
  // saved one; ?look= only while it is forced.
  // The city is written when it was chosen (link or picker), and whenever the address says anything else: a copied
  // "wings on Thursday" link must open the same city for whoever receives it, in every city alike. The plain
  // address with nothing chosen stays plain: it means "Foodish, wherever you are".
  function buildLink(f, { savedRadius } = {}) {
    const p = new URLSearchParams();
    p.set("city", f.city);
    if (f.cat) p.set("cat", f.cat);
    if (f.day != null) p.set("day", f.day);
    if (f.onNow) p.set("now", "1");
    if (f.view === "map") p.set("view", "map");
    if (f.radius !== savedRadius) p.set("km", f.radius);
    if ((f.q || "").trim()) p.set("q", f.q.trim());
    if (f.look) p.set("look", f.look);
    if (!f.cityLocked && [...p.keys()].length === 1) p.delete("city");
    return p.toString();
  }
  // The app writes the city into the address itself (above), so a city in the address is not always a link
  // somebody followed. Each address the app writes gets a note in the browser's history entry saying which
  // city it was and whether the visitor chose it. Reloading, a restored tab and back/forward read the note:
  // a city the visitor never chose stays free to follow their location. An address with no note (a link
  // opened fresh, a bookmark) is a choice, as before.
  const linkNote = ({ step, city, cityLocked }) => ({ foodish: step, city, chosen: !!cityLocked });
  // link: what parseLink read. note: history.state (anything). Gives { city, locked }; city null = no city
  // named anywhere (keep the last-used one, unlocked).
  function cityFromLink(link, note, cityIds = []) {
    const n = note && typeof note === "object" && cityIds.includes(note.city) ? note : null;
    if (link.city) return { city: link.city, locked: !(n && n.city === link.city && n.chosen === false) };
    return { city: n ? n.city : null, locked: false };
  }
  // Switching view, day or category is a step the back button undoes; anything else just updates the address.
  const historyStep = ({ view, day, cat }) => `${view}|${day}|${cat}`;

  // ---------- the status line under the count ----------
  // One line, several things that want it. Most important first: a failed load with nothing to show (with a
  // Try again button), then "Loading…" with nothing to show, then a note about the visitor's location, then
  // "these deals are old". Deals already on screen are never hidden by a failed refresh.
  const STATUS = Object.freeze({ LOADING: "loading", ERROR: "error", STALE: "stale", NOTE: "note", NONE: "none" });
  function statusLine({ load, hasData, errorDetail, stale, locNote } = {}) {
    if (load === "error" && !hasData) return { kind: STATUS.ERROR, text: `Couldn't load deals right now (${errorDetail || "network error"}).`, retry: true };
    if (load === "loading" && !hasData) return { kind: STATUS.LOADING, text: "Loading today's deals…", retry: false };
    if (locNote) return { kind: STATUS.NOTE, text: locNote, retry: false };
    if (stale) return { kind: STATUS.STALE, text: "These deals were last checked over a day ago.", retry: false };
    return { kind: STATUS.NONE, text: "", retry: false };
  }

  // ---------- alerts ----------
  // "on" only if the visitor asked for alerts AND the browser still allows notifications. Never stored.
  function alertsState({ wanted, permission }) {
    if (!wanted) return "off";
    return permission === "granted" ? "on" : "blocked";
  }
  const BLOCKED_TEXT = "Notifications are blocked for this site. You can allow them in your browser settings.";
  // The message under the alert switches: the "blocked" note while blocked, gone once the browser allows
  // notifications again. Any other message (such as "couldn't set up") is left alone.
  // permission is the browser's own answer ("granted", "denied", "default"). A visitor refused on their very
  // first tap has nothing switched on yet (state "off"), and the note must stay for them too: it used to be
  // wiped the moment it was written.
  function alertsMessage(st, current, permission) {
    if (st === "blocked") return current || BLOCKED_TEXT;
    if (current === BLOCKED_TEXT) return st === "on" || permission === "granted" ? "" : current;
    return current;
  }

  // "When I'm near a deal that's on": ONE notification for everything newly in range, however many deals
  // that is (it used to be one each: nine at once downtown at happy hour).
  // found: [{ title, price, place, metres }], nearest first. null = nothing to say.
  function nearbyAlert(found) {
    if (!Array.isArray(found) || !found.length) return null;
    const f = found[0], more = found.length - 1, price = f.price ? ` · ${f.price}` : "";
    if (!more) return { title: `Deal nearby: ${f.title}`, body: `${f.place} is ${f.metres} m away${price}` };
    return { title: `${found.length} deals on near you`, body: `${f.title} at ${f.place}, ${f.metres} m away${price} + ${more} more` };
  }
  // The "only these kinds" box: no kinds listed means every kind.
  // The box is free text and the deals only ever carry a short list of kinds, mostly plurals ("burgers",
  // "tacos", "happy hour"). Someone who typed "burger", "taco" or "happy hour." matched nothing and got no
  // alerts from a switch that showed on. So a typed kind counts when a deal's kind starts with it, or it
  // starts with a deal's kind, punctuation at its ends aside. Not "anywhere inside": "tea" is inside "steak".
  // pipeline/notify.py (wanted_kind) reads the box the same way for the daily alert: change both together.
  function wantedKind(kinds, categories) {
    const want = (Array.isArray(kinds) ? kinds : []).map((k) => String(k || "").replace(/^[\s.,;:!?'"]+|[\s.,;:!?'"]+$/g, "")).filter(Boolean);
    return !want.length || (Array.isArray(categories) ? categories : []).some((c) => typeof c === "string" && c !== "" && want.some((k) => c.startsWith(k) || k.startsWith(c)));
  }

  // Turning the daily heads-up off asks the alerts service to delete this browser's sign-up (its notification
  // address and rounded location). If that request fails, the address waits in a short list (saved on the phone)
  // and is sent again on later opens until the service says it's deleted. result: "queued" (about to ask),
  // "deleted" (the service said so), "failed" (keep waiting), "signed_up" (on again with that address: the
  // service's copy is current, so it must not be deleted later). Only https addresses are kept, at most 5.
  const UNSUB_MAX = 5;
  function nextUnsubscribes(list, { endpoint, result }) {
    const ok = (e) => typeof e === "string" && /^https:\/\/[^\s]+$/.test(e);
    const kept = (Array.isArray(list) ? list : []).filter(ok);
    const others = kept.filter((e) => e !== endpoint);
    if (result === "queued") return ok(endpoint) ? [...others, endpoint].slice(-UNSUB_MAX) : kept;
    if (result === "deleted" || result === "signed_up") return others;
    return kept;  // "failed": nothing changes
  }

  // The daily heads-up is sent from the alerts service's copy of the sign-up, so the app notes on the phone
  // what the service last accepted (the browser's notification address, the rounded spot and the distance) and posts the
  // sign-up again, quietly, when that note is out of date: nothing noted or another address (the browser made
  // a new sign-up, or the last post never got through), or the phone has given a precise location more than
  // REPOST_KM from the noted spot (alerts switched on downtown before location was shared stayed downtown).
  // posted: the note, or null. endpoint: the browser's address now (null = it has none). movedKm: how far a
  // precise fix is from the noted spot; leave it out when the app is only guessing where the visitor is.
  // The city and the distance on screen are left out on purpose: looking at Toronto or tapping "1 km" is not
  // a request to move the alerts.
  const REPOST_KM = 1;
  function signUpStale(posted, endpoint, movedKm) {
    if (!posted || !endpoint || posted.endpoint !== endpoint) return true;
    return movedKm != null && movedKm > REPOST_KM;
  }

  // ---------- counting visits (GoatCounter) ----------
  // GoatCounter would send the whole address, search included (?q=tacos). We send the page's path only.
  function visitData(data, pathname) {
    const d = { ...(data || {}), p: pathname || "/" };
    delete d.q;
    return d;
  }

  // ---------- "A deal we missed?" form ----------
  const SUBMIT = Object.freeze({ IDLE: "idle", SENDING: "sending", SENT: "sent", ERROR: "error", EMAIL: "email" });
  const SUBMIT_TEXT = {
    idle: "", sending: "Sending…", sent: "Thanks! We'll check it and add it soon.",
    error: "Couldn't send that. Please try again.", email: "Your email app should open with the deal filled in.",
  };
  const submitView = (s) => ({ disabled: s === SUBMIT.SENDING, text: SUBMIT_TEXT[s] ?? "" });

  // ---------- the deals file ----------
  // One record the app can't draw must not blank the whole city (a hand-added deal with "days": "Wed" did:
  // an empty page, no message, no Try again). Records with the wrong shape are left out and the rest are drawn.
  // The robot refuses the same shapes when it publishes (pipeline/scrape.py), so this is the second fence.
  const isText = (v) => typeof v === "string";
  const textOrNone = (v) => v == null || isText(v);
  const listOrNone = (v) => v == null || Array.isArray(v);
  const DEAL_TEXT = ["price", "price_unit", "description", "start", "end", "valid_from", "valid_until", "verified_at", "source_url"];
  function usableRestaurant(r) {
    return !!r && typeof r === "object" && isText(r.id) && r.id !== "" && isText(r.name) && r.name.trim() !== ""
      && Number.isFinite(r.lat) && Number.isFinite(r.lng) && textOrNone(r.address) && textOrNone(r.website);
  }
  function usableDeal(d) {
    return !!d && typeof d === "object" && isText(d.id) && d.id !== "" && isText(d.title) && d.title.trim() !== ""
      && listOrNone(d.days) && Array.isArray(d.restaurant_ids)
      && listOrNone(d.categories) && (d.categories || []).every(isText)
      && DEAL_TEXT.every((k) => textOrNone(d[k]));
  }
  // The file with only the records that can be drawn, and how many were left out. null = not a deals file at all.
  function usableData(data) {
    if (!data || typeof data !== "object" || !Array.isArray(data.deals) || !Array.isArray(data.restaurants)) return null;
    const restaurants = data.restaurants.filter(usableRestaurant), deals = data.deals.filter(usableDeal);
    return { data: { ...data, restaurants, deals }, dropped: data.restaurants.length - restaurants.length + data.deals.length - deals.length };
  }

  // ---------- links from the deals file ----------
  // A deal's link comes from a restaurant's website via the AI. Only plain web addresses (http/https) are
  // used; anything else ("javascript:...", "data:...", nonsense) gives "" so no link is shown.
  function safeUrl(u) {
    if (typeof u !== "string" || !u) return "";
    try {
      const url = new URL(u);
      return url.protocol === "http:" || url.protocol === "https:" ? url.href : "";
    } catch { return ""; }
  }

  return { safeUrl, parseLink, buildLink, linkNote, cityFromLink, historyStep, normalizeDay, STATUS, statusLine, alertsState, alertsMessage, BLOCKED_TEXT,
    nearbyAlert, wantedKind, usableData, usableDeal, usableRestaurant, nextUnsubscribes, signUpStale, visitData, SUBMIT, submitView };
});
