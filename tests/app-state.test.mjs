// The app's page-free rules (site/app-state.js): the address bar, the status line, alerts, the chosen day.
// Run: node --test tests/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const as = require("../site/app-state.js");

const RULES = { cityIds: ["edmonton", "vancouver", "toronto"], radii: [1, 2, 5, 10, 999], today: 0 };
const BLANK = { city: null, cat: null, day: null, onNow: false, view: "list", radius: null, q: "", look: null };

// [address, what it means] with today = Sunday (0)
const LINKS = [
  ["", {}],
  ["?city=vancouver", { city: "vancouver" }],
  ["?city=Vancouver%20", { city: "vancouver" }],
  ["?city=nowhere", {}],
  ["?cat=Wings", { cat: "wings" }],
  ["?day=3", { day: 3 }],
  ["?day=0", {}],                        // today is the live view, not a schedule
  ["?day=9", {}],
  ["?day=-1", {}],
  ["?day=tuesday", {}],
  ["?now=1", { onNow: true }],
  ["?now=yes", {}],
  ["?view=map", { view: "map" }],
  ["?view=satellite", {}],
  ["?km=2", { radius: 2 }],
  ["?km=999", { radius: 999 }],
  ["?km=3", {}],
  ["?q=tacos", { q: "tacos" }],
  ["?look=day", { look: "day" }],
  ["?look=night", { look: "night" }],
  ["?look=pink", {}],
  ["?city=toronto&cat=pizza&day=5&now=1&view=map&km=1&q=slice&look=day",
    { city: "toronto", cat: "pizza", day: 5, onNow: true, view: "map", radius: 1, q: "slice", look: "day" }],
];
for (const [search, want] of LINKS) {
  test(`parseLink ${search || "(empty)"}`, () => {
    assert.deepEqual(as.parseLink(search, RULES), { ...BLANK, ...want });
  });
}

test("parseLink without today keeps the day as written", () => {
  assert.equal(as.parseLink("?day=0", { ...RULES, today: undefined }).day, 0);
});

const OPTS = { defaultCity: "edmonton", savedRadius: 5 };
const base = { city: "edmonton", cityLocked: false, cat: null, day: null, onNow: false, view: "list", radius: 5, q: "", look: null };
// [filters, address]
// The city is in the address when it was chosen, and whenever the address says anything else: a copied
// "wings" link from Edmonton used to open Toronto's wings for someone in Toronto. Same rule in every city.
const BUILDS = [
  [{}, ""],                                             // nothing chosen: the plain address, "wherever you are"
  [{ city: "vancouver" }, ""],                          // same in every city (this used to be "city=vancouver")
  [{ cityLocked: true }, "city=edmonton"],             // picked on purpose: kept in a shared link
  [{ city: "vancouver", cityLocked: true }, "city=vancouver"],
  [{ cat: "wings" }, "city=edmonton&cat=wings"],
  [{ city: "toronto", cat: "wings" }, "city=toronto&cat=wings"],
  [{ day: 3 }, "city=edmonton&day=3"],
  [{ day: 0 }, "city=edmonton&day=0"],
  [{ onNow: true }, "city=edmonton&now=1"],
  [{ view: "map" }, "city=edmonton&view=map"],
  [{ radius: 2 }, "city=edmonton&km=2"],
  [{ radius: 5 }, ""],                                  // the saved distance isn't repeated
  [{ q: "  tacos " }, "city=edmonton&q=tacos"],
  [{ q: "   " }, ""],
  [{ look: "night" }, "city=edmonton&look=night"],
  [{ city: "toronto", cat: "happy hour", day: 4, onNow: true, view: "map", radius: 10, q: "beer", look: "day" },
    "city=toronto&cat=happy+hour&day=4&now=1&view=map&km=10&q=beer&look=day"],
];
for (const [f, want] of BUILDS) {
  test(`buildLink ${JSON.stringify(f)}`, () => assert.equal(as.buildLink({ ...base, ...f }, OPTS), want));
}

test("buildLink → parseLink round trip", () => {
  const f = { ...base, city: "vancouver", cat: "happy hour", day: 2, onNow: true, view: "map", radius: 1, q: "beer", look: "night" };
  const back = as.parseLink("?" + as.buildLink(f, OPTS), RULES);
  assert.deepEqual(back, { city: "vancouver", cat: "happy hour", day: 2, onNow: true, view: "map", radius: 1, q: "beer", look: "night" });
});

test("every address with a filter names its city, so parseLink gives it back", () => {
  for (const [f] of BUILDS) {
    const link = as.buildLink({ ...base, ...f }, OPTS);
    if (link) assert.equal(as.parseLink("?" + link, RULES).city, f.city || base.city, link);
  }
});

// A city in the address is not always a link somebody followed: the app writes it there itself, with a note
// in the history entry. Reloading must not turn a city the visitor never chose into a locked one.
const IDS = ["edmonton", "vancouver", "toronto"];
const link = (search) => as.parseLink(search, RULES);
test("cityFromLink: a link opened fresh, or a bookmark, is a choice (no note)", () => {
  assert.deepEqual(as.cityFromLink(link("?city=vancouver&cat=wings"), null, IDS), { city: "vancouver", locked: true });
  assert.deepEqual(as.cityFromLink(link("?city=edmonton"), undefined, IDS), { city: "edmonton", locked: true });
});
test("cityFromLink: an address the app wrote for a city nobody chose stays unlocked on reload", () => {
  const note = as.linkNote({ step: "list|null|wings", city: "edmonton", cityLocked: false });
  assert.deepEqual(note, { foodish: "list|null|wings", city: "edmonton", chosen: false });
  assert.deepEqual(as.cityFromLink(link("?city=edmonton&cat=wings"), note, IDS), { city: "edmonton", locked: false });
});
test("cityFromLink: a city picked on purpose stays locked on reload", () => {
  const note = as.linkNote({ step: "list|null|null", city: "vancouver", cityLocked: true });
  assert.deepEqual(as.cityFromLink(link("?city=vancouver"), note, IDS), { city: "vancouver", locked: true });
});
test("cityFromLink: the plain address names no city; the entry's note remembers which one it showed", () => {
  assert.deepEqual(as.cityFromLink(link(""), null, IDS), { city: null, locked: false });
  assert.deepEqual(as.cityFromLink(link(""), as.linkNote({ step: "s", city: "toronto", cityLocked: false }), IDS), { city: "toronto", locked: false });
  assert.deepEqual(as.cityFromLink(link("?cat=wings"), { foodish: "old entry, written before notes had a city" }, IDS), { city: null, locked: false });
});
test("cityFromLink: a note that doesn't match the address, or isn't ours, is ignored", () => {
  const forEdmonton = as.linkNote({ step: "s", city: "edmonton", cityLocked: false });
  assert.deepEqual(as.cityFromLink(link("?city=vancouver"), forEdmonton, IDS), { city: "vancouver", locked: true });
  for (const junk of ["text", 7, [], { city: "atlantis", chosen: false }, { city: "vancouver" }, { city: "vancouver", chosen: 0 }]) {
    assert.deepEqual(as.cityFromLink(link("?city=vancouver"), junk, IDS), { city: "vancouver", locked: true }, JSON.stringify(junk));
  }
});

test("historyStep is view|day|category", () => {
  assert.equal(as.historyStep({ view: "list", day: null, cat: null }), "list|null|null");
  assert.equal(as.historyStep({ view: "map", day: 3, cat: "wings" }), "map|3|wings");
});

// [inputs, kind, retry]
const STATUS = [
  [{ load: "loading", hasData: false }, "loading", false],
  [{ load: "loading", hasData: false, locNote: "Location is off" }, "loading", false],
  [{ load: "error", hasData: false, errorDetail: "error 500" }, "error", true],
  [{ load: "error", hasData: false, errorDetail: "error 500", locNote: "Location is off", stale: true }, "error", true],
  [{ load: "error", hasData: true, errorDetail: "error 500" }, "none", false],      // a failed refresh keeps the deals shown
  [{ load: "ready", hasData: true, locNote: "Location is off", stale: true }, "note", false],
  [{ load: "ready", hasData: true, stale: true }, "stale", false],
  [{ load: "loading", hasData: true, stale: true }, "stale", false],
  [{ load: "ready", hasData: true }, "none", false],
];
for (const [input, kind, retry] of STATUS) {
  test(`statusLine ${JSON.stringify(input)} → ${kind}`, () => {
    const s = as.statusLine(input);
    assert.equal(s.kind, kind);
    assert.equal(s.retry, retry);
  });
}
test("statusLine wording", () => {
  assert.equal(as.statusLine({ load: "error", hasData: false, errorDetail: "you're offline" }).text, "Couldn't load deals right now (you're offline).");
  assert.equal(as.statusLine({ load: "loading", hasData: false }).text, "Loading today's deals…");
  assert.equal(as.statusLine({ load: "ready", hasData: true, stale: true }).text, "These deals were last checked over a day ago.");
  assert.equal(as.statusLine({ load: "ready", hasData: true, locNote: "Showing Downtown Toronto." }).text, "Showing Downtown Toronto.");
  assert.equal(as.statusLine({ load: "ready", hasData: true }).text, "");
});

test("alertsState: on only when wanted and allowed", () => {
  assert.equal(as.alertsState({ wanted: false, permission: "granted" }), "off");
  assert.equal(as.alertsState({ wanted: false, permission: "denied" }), "off");
  assert.equal(as.alertsState({ wanted: true, permission: "granted" }), "on");
  assert.equal(as.alertsState({ wanted: true, permission: "denied" }), "blocked");
  assert.equal(as.alertsState({ wanted: true, permission: "default" }), "blocked");
  assert.equal(as.alertsState({ wanted: true, permission: "unsupported" }), "blocked");
});

test("alertsMessage: the blocked note comes and goes; other messages stay", () => {
  const other = "Couldn't set up daily alerts right now. Please try again later.";
  assert.equal(as.alertsMessage("blocked", ""), as.BLOCKED_TEXT);
  assert.equal(as.alertsMessage("blocked", other), other);
  assert.equal(as.alertsMessage("on", as.BLOCKED_TEXT, "granted"), "");
  assert.equal(as.alertsMessage("on", other, "granted"), other);
  assert.equal(as.alertsMessage("off", "", "denied"), "");
  assert.equal(as.alertsMessage("off", other, "denied"), other);
});

test("alertsMessage: a visitor refused on the first tap still sees why (nothing is switched on yet, so the state is off)", () => {
  // This used to be asserted the other way round: the note was wiped the instant it was written.
  for (const permission of ["denied", "default", "unsupported", undefined]) {
    assert.equal(as.alertsMessage("off", as.BLOCKED_TEXT, permission), as.BLOCKED_TEXT, String(permission));
  }
  // allowed again in the browser's settings (still off, or back on): the note goes
  assert.equal(as.alertsMessage("off", as.BLOCKED_TEXT, "granted"), "");
  assert.equal(as.alertsMessage("on", as.BLOCKED_TEXT, "granted"), "");
});

test("nearbyAlert: one notification, however many deals are in range", () => {
  assert.equal(as.nearbyAlert([]), null);
  assert.equal(as.nearbyAlert(null), null);
  const wings = { title: "Wing night", price: "$5", place: "The Pint", metres: 120 };
  assert.deepEqual(as.nearbyAlert([wings]), { title: "Deal nearby: Wing night", body: "The Pint is 120 m away · $5" });
  assert.deepEqual(as.nearbyAlert([{ ...wings, price: null }]), { title: "Deal nearby: Wing night", body: "The Pint is 120 m away" });
  const nine = [wings, ...Array.from({ length: 8 }, (_, i) => ({ title: "Deal " + i, price: null, place: "Bar " + i, metres: 200 + i }))];
  assert.deepEqual(as.nearbyAlert(nine), { title: "9 deals on near you", body: "Wing night at The Pint, 120 m away · $5 + 8 more" });
});

test("wantedKind: the 'only these kinds' box; empty means every kind", () => {
  assert.equal(as.wantedKind([], ["wings"]), true);
  assert.equal(as.wantedKind(undefined, undefined), true);
  assert.equal(as.wantedKind([""], ["wings"]), true);
  assert.equal(as.wantedKind(["wings", "burgers"], ["happy hour", "wings"]), true);
  assert.equal(as.wantedKind(["wings"], ["happy hour"]), false);
  assert.equal(as.wantedKind(["wings"], undefined), false);
});

// The same cases as OnlyTheseKinds in tests/test_notify.py: the daily alert must read the box the same way.
test("wantedKind: a kind typed the everyday way still counts ('burger' for burgers), but not a word inside another", () => {
  assert.equal(as.wantedKind(["burger"], ["burgers"]), true);                // it used to match nothing: switch on, no alerts
  assert.equal(as.wantedKind(["taco"], ["drinks", "tacos"]), true);
  assert.equal(as.wantedKind(["happy hours"], ["happy hour"]), true);
  assert.equal(as.wantedKind(["happy hour."], ["happy hour"]), true);        // a full stop at the end
  assert.equal(as.wantedKind(["tea"], ["steak"]), false);                    // inside the word, not the start of it
  assert.equal(as.wantedKind(["beer"], ["drinks"]), false);                  // another word altogether still matches nothing
  assert.equal(as.wantedKind(["."], ["wings"]), true);                       // only punctuation: nothing listed, so every kind
  assert.equal(as.wantedKind(["wings"], [""]), false);
});

test("signUpStale: the daily sign-up is posted again when the service's copy is missing, for another address, or over 1 km off", () => {
  const posted = { endpoint: "https://push.example/a", lat: 53.544, lng: -113.491 };   // what the service last accepted
  assert.equal(as.signUpStale(posted, "https://push.example/a"), false);        // on opening, nothing changed
  assert.equal(as.signUpStale(null, "https://push.example/a"), true);           // nothing saved: the last post never got through
  assert.equal(as.signUpStale(posted, "https://push.example/b"), true);         // the browser made a new sign-up since
  assert.equal(as.signUpStale(posted, null), true);                             // the browser lost its sign-up
  assert.equal(as.signUpStale(posted, "https://push.example/a", 0.4), false);   // a precise fix close to the saved spot
  assert.equal(as.signUpStale(posted, "https://push.example/a", 10.6), true);   // signed up downtown, really at home
});

// ---------- the deals file: one bad record must not blank the city ----------
const goodDeal = { id: "d1", title: "Wing night", description: "", price: "$5", price_unit: null, days: [3], start: "16:00", end: null,
  categories: ["wings"], valid_from: null, valid_until: null, dine_in_only: true, source_url: "https://x.example/", restaurant_ids: ["r1"], verified_at: "2026-12-20" };
const goodPlace = { id: "r1", name: "The Pint", lat: 53.54, lng: -113.49, address: "10125 109 St", website: null };
test("usableDeal / usableRestaurant: what the robot publishes is accepted", () => {
  assert.equal(as.usableDeal(goodDeal), true);
  assert.equal(as.usableDeal({ id: "d2", title: "Lunch", restaurant_ids: [] }), true);   // optional fields left out
  assert.equal(as.usableDeal({ ...goodDeal, days: [2, 7] }), true);                      // a 7 is ignored, like deal-state.js does
  assert.equal(as.usableRestaurant(goodPlace), true);
  assert.equal(as.usableRestaurant({ id: "r2", name: "X", lat: 0, lng: 0 }), true);
});
const BAD_DEALS = { "null": null, "a list": [], "text": "deal", 'days: "Wed"': { ...goodDeal, days: "Wed" }, "days: 3": { ...goodDeal, days: 3 },
  'restaurant_ids: "r1"': { ...goodDeal, restaurant_ids: "r1" }, "no restaurant_ids": { ...goodDeal, restaurant_ids: undefined },
  'categories: "wings"': { ...goodDeal, categories: "wings" }, "categories: [7]": { ...goodDeal, categories: [7] },
  "no title": { ...goodDeal, title: "" }, "title: 7": { ...goodDeal, title: 7 }, "no id": { ...goodDeal, id: undefined },
  "price: 5": { ...goodDeal, price: 5 }, "start: 1600": { ...goodDeal, start: 1600 }, "verified_at: 20261220": { ...goodDeal, verified_at: 20261220 },
  "price_unit: {}": { ...goodDeal, price_unit: {} }, "valid_until: 0": { ...goodDeal, valid_until: 0 } };
for (const [name, d] of Object.entries(BAD_DEALS)) test(`usableDeal refuses ${name}`, () => assert.equal(as.usableDeal(d), false));
const BAD_PLACES = { "null": null, "no id": { ...goodPlace, id: "" }, "name: 7": { ...goodPlace, name: 7 }, 'lat: "53.5"': { ...goodPlace, lat: "53.5" },
  "lng: null": { ...goodPlace, lng: null }, "lat: NaN": { ...goodPlace, lat: NaN }, "address: 7": { ...goodPlace, address: 7 } };
for (const [name, r] of Object.entries(BAD_PLACES)) test(`usableRestaurant refuses ${name}`, () => assert.equal(as.usableRestaurant(r), false));

test("usableData keeps the good records, counts the rest, and leaves the file's other fields alone", () => {
  const file = { generated_at: "2026-12-21T10:00:00+00:00", city: "Edmonton", deals: [goodDeal, { ...goodDeal, id: "d2", days: "Wed" }, null], restaurants: [goodPlace, null] };
  const got = as.usableData(file);
  assert.equal(got.dropped, 3);
  assert.deepEqual(got.data.deals, [goodDeal]);
  assert.deepEqual(got.data.restaurants, [goodPlace]);
  assert.equal(got.data.generated_at, file.generated_at);
  assert.equal(file.deals.length, 3);  // the original isn't changed
  for (const notAFile of [null, [], "text", {}, { deals: [] }, { deals: {}, restaurants: [] }]) assert.equal(as.usableData(notAFile), null);
});

test("usableData: every record in the published deals files is usable", async () => {
  const { readFileSync, existsSync } = await import("node:fs");
  const cities = JSON.parse(readFileSync(new URL("../cities.json", import.meta.url), "utf8")).cities;
  for (const c of cities) {
    const path = new URL(`../${c.data_dir}/deals.json`, import.meta.url);
    if (!existsSync(path)) continue;
    const file = JSON.parse(readFileSync(path, "utf8"));
    const got = as.usableData(file);
    assert.equal(got.dropped, 0, c.id);
    assert.equal(got.data.deals.length, file.deals.length, c.id);
  }
});

test("normalizeDay: today is the live view", () => {
  assert.equal(as.normalizeDay(2, 2), null);   // left open past midnight: Tuesday is now today
  assert.equal(as.normalizeDay(2, 1), 2);
  assert.equal(as.normalizeDay(null, 1), null);
  assert.equal(as.normalizeDay(0, 6), 0);
  assert.equal(as.normalizeDay(7, 1), null);
});

test("submit form: Send is off only while sending", () => {
  assert.deepEqual(as.submitView(as.SUBMIT.SENDING), { disabled: true, text: "Sending…" });
  assert.deepEqual(as.submitView(as.SUBMIT.SENT), { disabled: false, text: "Thanks! We'll check it and add it soon." });
  assert.deepEqual(as.submitView(as.SUBMIT.ERROR), { disabled: false, text: "Couldn't send that. Please try again." });
  assert.deepEqual(as.submitView(as.SUBMIT.EMAIL), { disabled: false, text: "Your email app should open with the deal filled in." });
  assert.deepEqual(as.submitView(as.SUBMIT.IDLE), { disabled: false, text: "" });
});

// Turning daily alerts off must really delete the sign-up kept by the alerts service. The browser's address is
// remembered first ("queued"), and forgotten only once the service has said it's deleted, or the same address
// is signed up again (then the service's copy is the current one and must not be deleted later).
test("alerts off: the sign-up waits to be deleted until the service says it's done", () => {
  const A = "https://fcm.googleapis.com/fcm/send/aaa", B = "https://updates.push.services.mozilla.com/wpush/v2/bbb";
  const next = as.nextUnsubscribes;
  assert.deepEqual(next([], { endpoint: A, result: "queued" }), [A]);
  assert.deepEqual(next([A], { endpoint: A, result: "queued" }), [A]);            // never twice
  assert.deepEqual(next([A], { endpoint: B, result: "queued" }), [A, B]);         // an older one still waits
  assert.deepEqual(next([A, B], { endpoint: A, result: "deleted" }), [B]);
  assert.deepEqual(next([A], { endpoint: A, result: "failed" }), [A]);            // try again on the next open
  assert.deepEqual(next([A], { endpoint: A, result: "signed_up" }), []);          // on again with the same address
  assert.deepEqual(next([A], { endpoint: B, result: "signed_up" }), [A]);
  assert.deepEqual(next(null, { endpoint: A, result: "deleted" }), []);
  // the list is small, and only holds real https addresses (it is read back from storage)
  const many = ["1", "2", "3", "4", "5", "6"].map((n) => `https://push.example/${n}`);
  assert.deepEqual(many.reduce((l, e) => next(l, { endpoint: e, result: "queued" }), []), many.slice(-5));
  assert.deepEqual(next(["javascript:x", 42, "http://plain.example/x", A], { endpoint: B, result: "failed" }), [A]);
  assert.deepEqual(next("nonsense", { endpoint: "not a url", result: "queued" }), []);
});

// Visits are counted by path only: what comes after the "?" (a search like ?q=tacos) is never sent.
test("visitData sends the path, never the address's search part", () => {
  const sent = as.visitData({ p: "/?q=tacos&city=vancouver", q: "?q=tacos&city=vancouver", t: "Foodish", r: "", s: [390] }, "/");
  assert.deepEqual(sent, { p: "/", t: "Foodish", r: "", s: [390] });
  assert.equal(as.visitData({ p: "/x?q=1" }, "").p, "/");
  assert.equal(as.visitData(null, "/privacy/").p, "/privacy/");
});

// A deal's link only ever opens a plain web page (FIX: a website could talk the AI into a "javascript:" link).
test("safeUrl keeps http(s) links and drops everything else", () => {
  assert.equal(as.safeUrl("https://wingplace.ca/specials"), "https://wingplace.ca/specials");
  assert.equal(as.safeUrl("http://wingplace.ca/"), "http://wingplace.ca/");
  for (const bad of ["javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,<b>x</b>", "vbscript:x",
    "//evil.example", "/specials", "not a url", "", null, undefined, 42, { href: "https://x.ca" }]) {
    assert.equal(as.safeUrl(bad), "", String(bad));
  }
});
