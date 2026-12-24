// The app itself (site/app.js), run in a pretend browser (tests/pretend-browser.mjs) with a fixed clock, a small
// made-up deals file and no network. Before this file nothing in the tests loaded app.js at all.
// Run: node --test tests/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { open, reply, never } from "./pretend-browser.mjs";

// The clock is Tuesday 17 Nov 2026, 5:30 pm in Edmonton. Places are a short walk from the centre of downtown.
const C = { lat: 53.5444, lng: -113.4909 };
const north = (metres) => ({ lat: C.lat + metres / 111195, lng: C.lng });
const place = (id, name, metres) => ({ id, name, ...north(metres), address: `${id} Jasper Ave`, website: "https://example.test/" + id });
const deal = (id, title, where, more = {}) => ({ id, title, description: "", price: null, price_unit: null, days: [0, 1, 2, 3, 4, 5, 6], start: null, end: null,
  categories: [], valid_from: null, valid_until: null, dine_in_only: false, source_url: "https://example.test/", restaurant_ids: [where], verified_at: "2026-11-17", ...more });
const file = (extraDeals = [], extraPlaces = []) => ({
  generated_at: "2026-11-17T10:05:00+00:00",
  restaurants: [place("r1", "The Pint", 100), place("r2", "Wing Shack", 250), place("r3", "Boston Pizza", 150), place("r4", "Far Pub", 3000), ...extraPlaces],
  deals: [
    deal("d1", "Wing night", "r1", { price: "$5", days: [2], start: "16:00", end: "19:00", categories: ["wings"] }),
    deal("d2", "Happy hour beer", "r2", { start: "15:00", end: "18:00", categories: ["happy hour", "drinks"] }),
    deal("d3", "Pizza special", "r3", { start: "17:00", end: "20:00", categories: ["pizza"] }),
    deal("d4", "Burger and a pint", "r4", { start: "16:00", end: "21:00", categories: ["burgers"] }),
    deal("d5", "Late night nachos", "r1", { start: "21:00", end: "23:00", categories: ["late night"] }),
    deal("d6", "Kids eat free", "r2", { categories: ["kids"] }),
    ...extraDeals,
  ],
});
const serve = (data) => async () => reply(data);
const edmonton = { storage: { city: "edmonton" } };  // a returning Edmonton visitor (a first visit guesses from the computer's time zone)
const HOUR = 60 * 60 * 1000;

test("the made-up file draws: 4 deals on now, nothing thrown", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });
  await b.settle();
  assert.equal(b.screen().count, "4");
  assert.match(b.screen().list, /The Pint/);
  assert.equal(b.screen().status, "");
  assert.deepEqual(b.log.errors, []);
});

// ---------- one bad record must not blank the city ----------
test("records the app can't draw are left out, and everything else is shown", async () => {
  const bad = [null, "deal", deal("b1", "Wednesday wings", "r1", { days: "Wed" }), deal("b2", "Day three", "r1", { days: 3 }),
    { ...deal("b3", "One place", "r1"), restaurant_ids: "r1" }, deal("b4", "Number price", "r1", { price: 5 }), deal("b5", "Odd kinds", "r1", { categories: "wings" })];
  const b = open({ ...edmonton, fetch: serve(file(bad, [null, { id: "r9", name: "No spot", lat: "53.5", lng: null }])) });
  await b.settle();
  assert.equal(b.state.load, "ready");
  assert.equal(b.screen().count, "4");                      // it used to be "–", with an empty list and no message
  assert.match(b.screen().list, /The Pint/);
  assert.doesNotMatch(b.screen().list, /Wednesday wings|Number price/);
  assert.deepEqual(b.log.errors, []);
  assert.match(b.log.warnings.join(), /left out 9 record/);
  await b.minute();                                          // the once-a-minute redraw used to throw from then on
  await b.pick("cats", { cat: "wings" });
  assert.equal(b.screen().count, "1");
});

test("a deal at a place that was left out just isn't shown", async () => {
  const b = open({ ...edmonton, fetch: serve(file([deal("x1", "Ghost deal", "nowhere", { start: "16:00", end: "19:00" })])) });
  await b.settle();
  assert.equal(b.screen().count, "4");
});

test("a file that still can't be drawn never leaves a blank page: the earlier deals stay, or there is a Try again", async () => {
  const boom = file([deal("boom", "Breaks the drawing", "r1")]);
  const breakOn = (b) => { const real = b.ctx.FoodishDealState.dealState; b.ctx.FoodishDealState.dealState = (d, at) => { if (d.id === "boom") throw new Error("can't draw this"); return real(d, at); }; };
  // first load
  let b = open({ ...edmonton, fetch: serve(boom) });
  breakOn(b);
  await b.settle();
  assert.equal(b.screen().status, "Couldn't load deals right now (unexpected file). Try again");
  assert.equal(b.screen().count, "–");
  // a refresh that brings it: yesterday's good file stays on screen
  const old = { ...file(), generated_at: "2026-11-16T10:05:00+00:00" };
  b = open({ ...edmonton, fetch: serve(old) });
  await b.settle();
  breakOn(b);
  b.opt.fetch = serve(boom);
  await b.tabShown();                                        // deals over 20 h old: the app asks again
  assert.equal(b.log.fetches.length, 2);
  assert.equal(b.screen().count, "4");
  assert.match(b.screen().list, /The Pint/);
  await b.minute();
});

// ---------- a day value outside 0-6 ----------
test("a 7 among a deal's days doesn't crash Details", async () => {
  const data = file();
  data.deals[0].days = [2, 7];
  const b = open({ ...edmonton, fetch: serve(data) });
  await b.settle();
  await b.clickData({ open: "r1" });                         // tap Details on The Pint
  assert.match(b.screen().list, /Wing night, \$5\. Tue, 4 pm to 7 pm\./);
  await b.minute();
  assert.deepEqual(b.log.errors, []);
});

test("days read like deal-state.js reads them: none listed means every day, order and repeats don't matter", async () => {
  const data = file();
  data.deals[0].days = [];
  data.deals[1].days = [5, 1, 3, 2, 4, 4];
  const b = open({ ...edmonton, fetch: serve(data) });
  await b.settle();
  await b.clickData({ open: "r1" });
  await b.clickData({ open: "r2" });
  assert.match(b.screen().list, /Wing night, \$5\. Every day, 4 pm to 7 pm\./);
  assert.match(b.screen().list, /Happy hour beer\. Weekdays, 3 pm to 6 pm\./);
});

test("a deal whose days can't be read is shown on no day, not on every day", async () => {
  // The rulebook's answer (spec/deal-states.json, "reading"): guessing "every day" would advertise a Wednesday
  // deal all week. The robot refuses such a deal when it publishes; this is the app's own fence.
  for (const days of [[7], ["Wed"], [true]]) {
    const data = file();
    data.deals[0].days = days;
    const b = open({ ...edmonton, fetch: serve(data) });
    await b.settle();
    assert.equal(b.screen().count, "3", JSON.stringify(days));       // the other three that are on now
    assert.doesNotMatch(b.screen().list, /Wing night/);
    await b.minute();
    assert.deepEqual(b.log.errors, []);
  }
});

// ---------- search ----------
test("a restaurant with an apostrophe in its name is found whichever apostrophe the keyboard types, or none", async () => {
  const data = file([deal("s1", "Two for one pizza", "r5", { start: "16:00", end: "20:00" }), deal("s2", "Slice and a pop", "r6", { start: "16:00", end: "20:00" })],
    [place("r5", "Domino's", 200), place("r6", "Nitza\u2019s Pizza", 300)]);   // most names are stored with ' and a few with the curly \u2019
  const b = open({ ...edmonton, fetch: serve(data) });
  await b.settle();
  const search = async (q) => { b.el("search").oninput({ target: Object.assign(b.el("search"), { value: q }) }); await b.settle(); return b.screen(); };
  for (const q of ["domino's", "domino\u2019s", "Domino\u2019s", "dominos"]) {   // a plain keyboard, an iPhone (twice), and no apostrophe at all
    const s = await search(q);
    assert.equal(s.count, "1", q);                           // the curly one and "dominos" used to find nothing
    assert.match(s.list, /Two for one pizza/, q);
  }
  for (const q of ["nitza's", "nitza\u2019s", "nitzas"]) assert.match((await search(q)).list, /Slice and a pop/, q);
  assert.equal((await search("domino\u2019s")).count, "1");
  assert.equal(b.el("search").value, "domino\u2019s");      // what was typed stays as typed
  assert.equal((await search("zzz's")).count, "0");
});

// ---------- the timetable on a wide screen ----------
// Each place's bars as the timetable draws them: [{ left, width }] in percent of the track.
const barsOf = (b, name) => {
  const row = b.el("timetable").innerHTML.split(/<div class="tt-row(?=[ "])/).slice(1).find((r) => r.includes(`class="nm">${name}<`));
  return row ? [...row.matchAll(/class="tt-bar[^"]*" style="left:([\d.]+)%;width:([\d.]+)%/g)].map((m) => ({ left: +m[1], width: +m[2] })) : null;
};

test("after midnight, a deal still on from last night is drawn from the left edge to its end", async () => {
  const data = file();
  data.deals = [deal("n1", "Late night wings", "r1", { days: [2], start: "22:00", end: "02:00" })];   // Tuesday 10 pm to 2 am
  const b = open({ ...edmonton, now: Date.parse("2026-11-18T07:30:00Z"), desktop: true, fetch: serve(data) });   // Wednesday 1:30 am
  await b.settle();
  assert.equal(b.screen().count, "1");
  assert.match(b.screen().list, /Until 2:00 am/);
  assert.match(b.el("timetable").innerHTML, /from 1 am to 9 am/);
  assert.deepEqual(barsOf(b, "The Pint"), [{ left: 0, width: 12.5 }]);   // 1 am to 2 am of eight hours; it used to be a sliver at the far right edge
});

test("another day's evening timetable leaves out deals that are over before it starts", async () => {
  const data = file();
  data.deals = [
    deal("t1", "Early bird breakfast", "r1", { start: "07:00", end: "10:00" }),
    deal("t2", "Evening wings", "r2", { start: "17:00", end: "20:00" }),
    deal("t3", "Lunch combo", "r3", { start: "11:00", end: "14:00" }),
    deal("t4", "Pizza night", "r3", { start: "18:00", end: "22:00" }),
  ];
  const b = open({ ...edmonton, url: "/?look=night", desktop: true, fetch: serve(data) });   // Tuesday 5:30 pm, Blue Hour
  await b.settle();
  await b.pick("daysDesk", { day: "3" });                    // the visitor picks Wednesday
  assert.match(b.el("timetable").innerHTML, /from 4 pm to 12 am/);
  assert.equal(barsOf(b, "The Pint"), null);                 // breakfast only: it used to take a row with an empty sliver at the left edge
  assert.deepEqual(barsOf(b, "Wing Shack"), [{ left: 12.5, width: 37.5 }]);
  assert.deepEqual(barsOf(b, "Boston Pizza"), [{ left: 25, width: 50 }]);   // its lunch deal isn't a second, empty bar
  assert.match(b.screen().list, /Early bird breakfast/);     // the list below still has the whole day
});

test("another day with deals only outside the timetable's hours: the note names the hours, it doesn't say nothing is timed", async () => {
  const data = file();
  data.deals = [deal("t1", "Early bird breakfast", "r1", { start: "07:00", end: "10:00" })];
  const b = open({ ...edmonton, url: "/?look=night", desktop: true, fetch: serve(data) });   // Tuesday 5:30 pm, Blue Hour
  await b.settle();
  await b.pick("daysDesk", { day: "3" });                    // the visitor picks Wednesday
  assert.match(b.screen().list, /Early bird breakfast/);     // the day does have a timed deal, in the list
  assert.equal(b.el("timetable").innerHTML.replace(/<[^>]+>/g, ""), "Nothing timed between 4 pm and 12 am on this day within 5 km.");   // it used to say "Nothing timed on this day"
});

test("a place with three different deal times gets a row tall enough for all three bars", async () => {
  const data = file();
  data.deals = [
    deal("s1", "Happy hour", "r1", { start: "16:00", end: "18:00" }),
    deal("s2", "Wing night", "r1", { start: "17:00", end: "20:00" }),
    deal("s3", "Late night nachos", "r1", { start: "21:00", end: "23:00" }),
    deal("s4", "Pizza special", "r3", { start: "17:00", end: "20:00" }),
  ];
  const b = open({ ...edmonton, url: "/?look=night", desktop: true, fetch: serve(data) });   // Tuesday 5:30 pm, Blue Hour
  await b.settle();
  // A row and its track are 30 px high in styles.css unless the app gives them a height of their own.
  const rowOf = (name) => b.el("timetable").innerHTML.split(/<div class="tt-row(?=[ "])/).slice(1).find((r) => r.includes(`class="nm">${name}<`));
  const bottoms = (row) => [...row.matchAll(/class="tt-bar[^>]*?top:(\d+)px;height:(\d+)px/g)].map((m) => +m[1] + +m[2]);
  const pint = rowOf("The Pint");
  assert.deepEqual(bottoms(pint), [14, 28, 42]);             // three bars, one under the other
  assert.equal(pint.match(/^[^>]*style="height:(\d+)px"/)?.[1], "46");               // the row holds the third bar: it used to hang 12 px below, onto the next place's row
  assert.equal(pint.match(/class="tt-track" style="height:(\d+)px"/)?.[1], "46");    // and so does the track the bars sit in
  assert.doesNotMatch(rowOf("Boston Pizza"), /style="height:\d+px"/);                // a place with one or two bars keeps the usual row
});

test("late at night the NOW label sits on the left of its line, where there is room for it", async () => {
  const data = file();
  data.deals = [deal("l1", "Late happy hour", "r1", { start: "16:00", end: "23:59" })];
  const flagAt = async (now) => {
    const b = open({ ...edmonton, now: Date.parse(now), desktop: true, fetch: serve(data) });
    await b.settle();
    return b.el("timetable").innerHTML.match(/class="flag" style="([^"]*)">([^<]*)</).slice(1);
  };
  assert.deepEqual(await flagAt("2026-11-18T02:00:00Z"), ["left:calc(50% + 6px)", "8:00 NOW"]);   // Tuesday 8 pm, mid-track: to the right of the line, as ever
  const [style, words] = await flagAt("2026-11-18T05:40:00Z");                                    // Tuesday 11:40 pm: the line is 20 minutes from the right edge
  assert.equal(words, "11:40 NOW");
  assert.match(style, /^right:calc\(4\.16\d*% \+ 6px\)$/);   // it used to be left:calc(95.83% + 6px), which ran off a laptop's screen and cut off the word NOW
});

test("the SUNSET label stays on the right of its line, clear of the NOW label", async () => {
  const data = file();
  data.deals = [deal("l1", "Late happy hour", "r1", { start: "16:00", end: "23:59" })];
  const b = open({ ...edmonton, now: Date.parse("2027-07-21T01:00:00Z"), desktop: true, fetch: serve(data) });   // Tuesday 20 July, 7 pm: sunset is near 9:50 pm, far along the track
  await b.settle();
  const html = b.el("timetable").innerHTML;
  assert.match(html, /class="flag" style="left:calc\([\d.]+% \+ 6px\)">7:00 NOW</);
  // on the left of its line it was printed on top of the NOW label for most of a summer evening
  assert.match(html, /class="sunset-flag" style="left:calc\((8[5-9]|9\d)[\d.]*% \+ 6px\)">SUNSET 9:\d\d</);
});

test("shortly before sunset the NOW label sits on the left of its line, clear of the SUNSET label", async () => {
  const data = file();
  data.deals = [deal("l1", "Late happy hour", "r1", { start: "16:00", end: "23:59" })];
  const marks = async (now) => {
    const b = open({ ...edmonton, now: Date.parse(now), desktop: true, fetch: serve(data) });
    await b.settle();
    const html = b.el("timetable").innerHTML;
    assert.match(html, /class="sunset-flag" style="left:calc\(60\.\d+% \+ 6px\)">SUNSET 5:1\d</);   // the SUNSET label never moves
    return html.match(/class="flag" style="([^"]*)">([^<]*)</).slice(1);
  };
  assert.deepEqual(await marks("2026-12-23T20:00:00Z"), ["left:calc(33.33333333333333% + 6px)", "2:00 NOW"]);   // Wednesday 23 December, 2 pm: sunset is over three hours off, so to the right of the line, as ever
  const [style, words] = await marks("2026-12-23T22:40:00Z");                                                   // 4:40 pm: sunset is at about 5:17, and Daylight ends at about 4:47
  assert.equal(words, "4:40 NOW");
  assert.match(style, /^right:calc\(44\.4\d*% \+ 6px\)$/);   // it used to be left:calc(55.55% + 6px), which printed "4:40 NOW" on top of "SUNSET 5:17"

  // 5:00 pm: still before sunset, but the look is now Blue Hour, where the SUNSET label is hidden (site/styles.css),
  // so there is nothing to keep clear of and the NOW label stays on the right of its line.
  const dusk = open({ ...edmonton, now: Date.parse("2026-12-23T23:00:00Z"), desktop: true, fetch: serve(data) });
  await dusk.settle();
  assert.equal(dusk.state.look, "night");
  assert.deepEqual(dusk.el("timetable").innerHTML.match(/class="flag" style="([^"]*)">([^<]*)</).slice(1), ["left:calc(12.5% + 6px)", "5:00 NOW"]);
});

test("a deal 'until midnight' with no start is on in the evening, with the time left counted to midnight", async () => {
  const data = file();
  data.deals = [deal("m1", "Late happy hour", "r1", { start: null, end: "00:00", categories: ["drinks"] })];
  const b = open({ ...edmonton, fetch: serve(data) });
  await b.settle();
  assert.equal(b.screen().count, "1");                               // it used to count as ended all day
  assert.match(b.screen().list, /Until midnight/);
  assert.match(b.screen().list, /6 H 30/);                           // 5:30 pm now: six and a half hours left, not a negative number
  assert.doesNotMatch(b.screen().list, /-\d+ MIN|-\d+ H/);
  assert.deepEqual(b.log.errors, []);
});

// ---------- alerts ----------
const BLOCKED = "Notifications are blocked for this site. You can allow them in your browser settings.";
test("a visitor whose browser says no to notifications is told why, and the note stays", async () => {
  for (const [start, answer] of [["default", "denied"], ["denied", "denied"], ["default", "default"]]) {
    const b = open({ ...edmonton, fetch: serve(file()), notification: start, notificationAnswer: answer });
    await b.settle();
    await b.tap("nearbyWatch");
    assert.equal(b.el("alertsMsg").textContent, BLOCKED, `${start} -> ${answer}`);   // it used to be "" at once
    assert.equal(b.el("nearbyWatch").getAttribute("aria-pressed"), "false");
    await b.minute();
    assert.equal(b.el("alertsMsg").textContent, BLOCKED, "still there after the next redraw");
    b.Notification.permission = "granted";                   // allowed in the browser's settings, back to the tab
    await b.tabShown();
    assert.equal(b.el("alertsMsg").textContent, "");
  }
});

const watching = { storage: { city: "edmonton", nearbyWatch: true }, notification: "granted" };
test("near several deals: ONE notification, not one each", async () => {
  const b = open({ ...watching, fetch: serve(file()) });
  await b.settle();
  await b.gps(C.lat, C.lng);
  assert.deepEqual(b.log.notifications.map((n) => [n.title, n.body]), [["3 deals on near you", "Wing night at The Pint, 100 m away · $5 + 2 more"]]);
  assert.equal(b.log.notifications[0].tag, "nearby-2026-11-17");
  await b.gps(C.lat, C.lng);                                 // the phone reports the same spot again
  await b.gps(C.lat + 0.0002, C.lng);                        // and a few steps on
  assert.equal(b.log.notifications.length, 1, "nothing is announced twice");
});

test("near one deal: it is named", async () => {
  const b = open({ ...watching, fetch: serve(file()) });
  await b.settle();
  const far = north(3000);
  await b.gps(far.lat, far.lng);
  assert.deepEqual(b.log.notifications.map((n) => [n.title, n.body]), [["Deal nearby: Burger and a pint", "Far Pub is 0 m away"]]);
});

test("nearby alerts follow the visitor's choices: big chains off, and 'only these kinds'", async () => {
  let b = open({ ...watching, storage: { ...watching.storage, chains: false }, fetch: serve(file()) });
  await b.settle();
  await b.gps(C.lat, C.lng);
  assert.deepEqual(b.log.notifications.map((n) => n.title), ["2 deals on near you"]);   // not Boston Pizza
  b = open({ ...watching, storage: { ...watching.storage, pushCats: "pizza, wings" }, fetch: serve(file()) });
  await b.settle();
  await b.gps(C.lat, C.lng);
  assert.deepEqual(b.log.notifications.map((n) => n.body), ["Wing night at The Pint, 100 m away · $5 + 1 more"]);
  b = open({ ...watching, storage: { ...watching.storage, pushCats: "sushi" }, fetch: serve(file()) });
  await b.settle();
  await b.gps(C.lat, C.lng);
  assert.deepEqual(b.log.notifications, []);
});

test("a deal that switches on later gets its own alert, once", async () => {
  const b = open({ ...watching, fetch: serve(file()) });
  await b.settle();
  await b.gps(C.lat, C.lng);
  await b.wait(3.75 * HOUR);                                 // 9:15 pm: the nachos are on
  await b.gps(C.lat, C.lng);
  await b.gps(C.lat, C.lng);
  assert.deepEqual(b.log.notifications.map((n) => n.title), ["3 deals on near you", "Deal nearby: Late night nachos"]);
});

test("alerts allowed again in the browser's settings: the nearby watch starts again without a reload", async () => {
  const b = open({ ...watching, notification: "denied", fetch: serve(file()) });
  await b.settle();
  assert.equal(b.log.watches - b.log.watchesCleared, 0);     // blocked: nothing is watching
  b.Notification.permission = "granted";
  await b.tabShown();
  assert.equal(b.log.watches - b.log.watchesCleared, 1);
  assert.equal(b.el("nearbyWatch").getAttribute("aria-pressed"), "true");
});

const SETUP_FAILED = "Couldn't set up daily alerts right now. Please try again later.";
test("a service worker that never becomes ready doesn't hold the alert switches for the whole visit", async () => {
  const b = open({ ...edmonton, fetch: serve(file()), notification: "granted", sw: "never-active" });
  await b.settle();
  await b.tap("pushDaily");
  assert.equal(b.state.alertsBusy, true);                    // waiting for the worker…
  await b.wait(10000);                                       // …for 10 seconds, not for ever
  assert.equal(b.state.alertsBusy, false);
  assert.equal(b.el("alertsMsg").textContent, SETUP_FAILED);
  assert.equal(b.saved("pushDaily"), false);
  assert.equal(b.el("pushDaily").getAttribute("aria-pressed"), "false");   // the switch doesn't claim "on" with no sign-up
  await b.tap("nearbyWatch");                                // the other switch works
  assert.equal(b.saved("nearbyWatch"), true);
  assert.equal(b.el("nearbyWatch").getAttribute("aria-pressed"), "true");
});

test("a service worker that can't install: the daily switch says so at once", async () => {
  const b = open({ ...edmonton, fetch: serve(file()), notification: "granted", sw: "fail" });
  await b.settle();
  await b.tap("pushDaily");
  assert.equal(b.state.alertsBusy, false);
  assert.equal(b.el("alertsMsg").textContent, SETUP_FAILED);
});

test("on a later open with the daily switch on and the worker stuck, the switches are free again after 10 s", async () => {
  const b = open({ storage: { city: "edmonton", pushDaily: true }, fetch: serve(file()), notification: "granted", sw: "never-active" });
  await b.settle();
  assert.equal(b.state.alertsBusy, true);
  await b.wait(10000);
  assert.equal(b.state.alertsBusy, false);
  await b.tap("nearbyWatch");
  assert.equal(b.saved("nearbyWatch"), true);
});

// The phone's own push store and the alerts service, both pretend. The phone keeps the sign-up its browser made
// from one open to the next (the pretend browser's built-in one always answers "no sign-up"); the service keeps
// the last sign-up it accepted, and can be switched to unreachable (up = false).
function alertsWorld() {
  const w = { sub: null, made: 0, up: true, posts: [], stored: null };
  w.fetch = async (url, init) => {
    if (!url.endsWith("/subscribe")) return reply(file());
    w.posts.push(JSON.parse(init.body));
    if (!w.up) throw new TypeError("Failed to fetch");
    w.stored = w.posts.at(-1);
    return reply({ ok: true });
  };
  // Opens the app on that phone; give the last open as `from` for "the same phone, opened again later".
  w.open = async (o, from) => {
    const b = from ? from.reload(o) : open({ ...o, fetch: w.fetch });
    (await b.ctx.navigator.serviceWorker.register()).pushManager = {
      async getSubscription() { return w.sub; },
      async subscribe() {
        const endpoint = `https://fcm.googleapis.com/fcm/send/phone-${++w.made}`;
        w.sub = { endpoint, toJSON: () => ({ endpoint }), async unsubscribe() { w.sub = null; return true; } };
        return w.sub;
      },
    };
    await b.settle();
    return b;
  };
  return w;
}

test("a daily alert signed up downtown moves to where the visitor really is once the phone says so", async () => {
  const w = alertsWorld();
  let b = await w.open({ ...edmonton, notification: "granted" });   // a first visit: location not shared yet
  await b.tap("pushDaily");
  assert.deepEqual([w.stored.lat, w.stored.lng, w.stored.radius_km], [53.544, -113.491, 5]);   // downtown, 5 km: all the app knew
  await b.pick("radiusGroup", { radius: "1" });                              // browsing closer in is not a request to shrink the alerts
  assert.equal(w.posts.length, 1);
  const home = north(-9800);                                                 // 9.8 km south
  b = await w.open({ location: "granted", position: home }, b);              // another day, location allowed, opened at home
  assert.equal(b.el("locText").textContent, "Near you");
  assert.deepEqual([w.stored.lat, w.stored.lng], [+home.lat.toFixed(3), +home.lng.toFixed(3)]);   // it used to stay downtown for good
  assert.equal(w.posts.length, 2);
  assert.equal(w.stored.radius_km, 5);                                       // the move keeps the alert's own distance, not the "1 km" on screen
  b = await w.open({ position: north(-9500) }, b);                           // 300 m from there: not worth a new sign-up
  assert.equal(w.posts.length, 2);
  // looking at another city is not a request to move the alerts
  await b.pick("cityPanel", { city: "vancouver" });
  b = await w.open({ url: "/?city=toronto", location: "prompt", position: "pending" }, b);
  assert.equal(b.state.city, "toronto");
  assert.equal(w.posts.length, 2);
  assert.equal(w.made, 1);                                                   // the same browser sign-up all along
});

test("a sign-up the alerts service never received is sent again on the next open", async () => {
  const w = alertsWorld();
  let b = await w.open({ ...edmonton, notification: "granted" });
  await b.tap("pushDaily");
  assert.equal(w.posts.length, 1);
  w.sub = null; w.stored = null;                             // the sign-up expires: the service removes it, the phone drops it
  w.up = false;
  b = await w.open({}, b);                                   // opened at a moment the service can't be reached
  assert.equal(w.posts.length, 2);                           // it tried, quietly
  assert.equal(b.el("pushDaily").getAttribute("aria-pressed"), "true");
  assert.equal(b.el("alertsMsg").textContent, "");
  w.up = true;
  b = await w.open({}, b);                                   // the next open
  assert.equal(w.stored && w.stored.subscription.endpoint, w.sub.endpoint);   // it used to stay missing: switch on, no alerts
  b = await w.open({}, b);
  assert.equal(w.posts.length, 3);                           // once it's through, later opens leave it alone
});

test("a change to 'only these kinds' that can't be saved leaves the daily switch on, and says so", async () => {
  const w = alertsWorld();
  let b = await w.open({ ...edmonton, notification: "granted" });
  await b.tap("pushDaily");
  w.up = false;                                              // the service can't be reached at that moment
  b.el("pushCats").value = "wings";
  b.el("pushCats").onchange();
  await b.settle();
  assert.equal(b.saved("pushDaily"), true);                  // it used to go to off, while the alerts kept arriving
  assert.equal(b.el("pushDaily").getAttribute("aria-pressed"), "true");
  assert.equal(b.el("alertsMsg").textContent, "Couldn't save that change right now. Please try again later.");
  assert.ok(w.sub && w.stored, "the sign-up is still there, so 'on' is the truth");
  w.up = true;
  await w.open({}, b);                                       // the next open sends the change by itself
  assert.deepEqual(w.stored.categories, ["wings"]);
  // a first sign-up that fails still ends with the switch off: nothing is stored then
  const first = alertsWorld();
  first.up = false;
  b = await first.open({ ...edmonton, notification: "granted" });
  await b.tap("pushDaily");
  assert.equal(b.el("alertsMsg").textContent, SETUP_FAILED);
  assert.equal(b.saved("pushDaily"), false);
  assert.equal(b.el("pushDaily").getAttribute("aria-pressed"), "false");
});

// ---------- loading ----------
test("a download that stalls ends in 'Try again' after 20 s, and trying again works", async () => {
  const b = open({ ...edmonton, fetch: never });
  await b.settle();
  assert.equal(b.screen().status, "Loading today's deals…");
  await b.wait(19000);
  assert.equal(b.screen().status, "Loading today's deals…");
  await b.wait(1000);
  assert.equal(b.screen().status, "Couldn't load deals right now (it took too long). Try again");   // it used to say Loading… for ever
  b.opt.fetch = serve(file());
  await b.el("status").children[0].onclick();
  await b.settle();
  assert.equal(b.screen().count, "4");
  assert.equal(b.screen().status, "");
});

test("a refresh that stalls keeps the deals on screen, and the next refresh isn't refused", async () => {
  const old = { ...file(), generated_at: "2026-11-17T01:00:00+00:00" };   // 22.5 h old: the app asks again when the tab comes back
  const b = open({ ...edmonton, fetch: serve(old) });
  await b.settle();
  b.opt.fetch = never;
  await b.tabShown();
  assert.equal(b.log.fetches.length, 2);
  await b.tabShown();
  assert.equal(b.log.fetches.length, 2, "one at a time while it's still waiting");
  await b.wait(20000);
  assert.equal(b.screen().count, "4");                       // still showing
  assert.equal(b.screen().status, "");                       // a failed refresh never hides deals
  b.opt.fetch = serve(file());
  await b.tabShown();
  assert.equal(b.log.fetches.length, 3);                     // it used to stay refused for as long as the first one hung
  assert.match(b.screen().updated, /^Last updated Nov 17, 2026/);
});

test("back the next day on a stalled connection: the deals on screen are redrawn for now, not left on yesterday evening", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });    // Tuesday 5:30 pm
  await b.settle();
  assert.equal(b.el("kickerTime").textContent, "Tuesday · 5:30 pm");
  assert.equal(b.screen().count, "4");
  b.opt.fetch = never;
  await b.wait(18 * HOUR);                                   // Wednesday 11:30 am: the file is over 20 h old, so the app asks again
  await b.tabShown();
  assert.equal(b.log.fetches.length, 2);
  assert.equal(b.el("kickerTime").textContent, "Wednesday · 11:30 am");   // it used to say Tuesday 5:30 pm until the minute timer fired
  assert.equal(b.screen().count, "0");                       // Tuesday evening's four are not "on now" on Wednesday morning
});

test("a slow answer that arrives in time is used, and its timer does nothing later", async () => {
  let answer;
  const b = open({ ...edmonton, fetch: () => new Promise((r) => { answer = r; }) });
  await b.settle();
  await b.wait(15000);
  answer(reply(file()));
  await b.settle();
  assert.equal(b.screen().count, "4");
  await b.wait(60000);
  assert.equal(b.state.load, "ready");
  assert.equal(b.screen().status, "");
});

test("visitors are never shown the browser's own error text", async () => {
  let b = open({ ...edmonton, fetch: async () => reply("<!DOCTYPE html><title>Hotel Wi-Fi: sign in</title>") });
  await b.settle();
  assert.equal(b.screen().status, "Couldn't load deals right now (unexpected reply). Try again");   // was: (Unexpected token '<', "<!DOCTYPE "... is not valid JSON)
  b = open({ ...edmonton });                                 // the connection fails: fetch throws "Failed to fetch"
  await b.settle();
  assert.equal(b.screen().status, "Couldn't load deals right now (network error). Try again");
  b = open({ ...edmonton, fetch: async () => reply({}, 503) });
  await b.settle();
  assert.equal(b.screen().status, "Couldn't load deals right now (error 503). Try again");
  b = open({ ...edmonton, fetch: async () => reply({ hello: "world" }) });
  await b.settle();
  assert.equal(b.screen().status, "Couldn't load deals right now (unexpected file). Try again");
});

test("the deals are asked for once more when a service worker takes charge (a first visit, or an app update), so it has a copy for offline", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });     // a first visit: no service worker is in charge of the page yet
  await b.settle();
  assert.equal(b.log.fetches.length, 1);                     // this download left before the worker existed, so the worker never saw it
  const before = JSON.stringify(b.screen());
  await b.workerTakesOver();
  assert.deepEqual(b.log.fetches, [b.log.fetches[0], b.log.fetches[0]]);   // the same address once more: the worker saves this one
  assert.equal(JSON.stringify(b.screen()), before);          // quietly: nothing on screen changes
  assert.equal(b.state.load, "ready");
  await b.workerTakesOver();
  assert.equal(b.log.fetches.length, 2);                     // once only

  const back = open({ ...edmonton, fetch: serve(file()), controlled: true });   // a later visit: the worker in charge saw the download and saved it
  await back.settle();
  assert.equal(back.log.fetches.length, 1);
  await back.workerTakesOver();                              // an app update: a new worker takes over and throws the old worker's saved copy away
  assert.deepEqual(back.log.fetches, [back.log.fetches[0], back.log.fetches[0]]);   // so the deals are asked for once more here too
  await back.workerTakesOver();
  assert.equal(back.log.fetches.length, 2);                  // once only
});

test("a tab left open and in view asks for newer deals once they're old (at most hourly) and says when they're a day old", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });    // the file is 13.4 h old at opening
  await b.settle();
  const hours = async (n) => { for (let m = 0; m < n * 60; m++) await b.minute(3); };
  await hours(6);                                            // 19.4 h old
  assert.equal(b.log.fetches.length, 1);
  await hours(4);                                            // 23.4 h old: it has started asking
  const asked = b.log.fetches.length - 1;
  assert.ok(asked >= 3 && asked <= 4, `asked ${asked} times in 4 hours`);
  assert.equal(b.screen().status, "");
  await hours(14);                                           // 37.4 h old and the robot still hasn't published
  assert.equal(b.screen().status, "These deals were last checked over a day ago.");
  assert.match(b.screen().updated, /over a day ago/);
  assert.ok(b.log.fetches.length <= 1 + 18, `${b.log.fetches.length} fetches in 24 hours`);
  b.opt.fetch = serve({ ...file(), generated_at: "2026-11-19T10:05:00+00:00" });
  await hours(1);
  assert.equal(b.screen().status, "");
  assert.match(b.screen().updated, /^Last updated Nov 19, 2026/);
});

test("a returning visitor with location allowed sees deals from their last spot while the phone finds them", async () => {
  const b = open({ storage: { city: "edmonton", lastLoc: north(2900) }, location: "granted", position: "pending", fetch: serve(file()) });
  await b.settle();
  assert.equal(b.state.loc, "locating");
  assert.equal(b.screen().count, "4");                       // it used to be "–" with an empty list until the phone answered
  assert.match(b.screen().list, /Far Pub/);
  b.geo.asks[0].ok({ coords: { latitude: C.lat, longitude: C.lng } });
  await b.settle();
  assert.equal(b.state.loc, "precise");
  assert.equal(b.el("locText").textContent, "Near you");
});

test("location refused with a last spot saved: the note names the last spot, not downtown", async () => {
  const b = open({ storage: { city: "edmonton", lastLoc: north(2900) }, location: "prompt", position: "denied", fetch: serve(file()) });
  await b.settle();
  await b.tap("locBtn");
  assert.equal(b.el("locText").textContent, "Your last spot");
  assert.equal(b.screen().status, "Location is off, so this is your last spot. Tap the place name to try again.");   // it used to say "this is Downtown Edmonton"
  assert.doesNotMatch(b.el("locBtn").title, /Downtown Edmonton/);
  const fresh = open({ ...edmonton, location: "prompt", position: "denied", fetch: serve(file()) });   // nothing saved: it really is downtown
  await fresh.settle();
  await fresh.tap("locBtn");
  assert.equal(fresh.screen().status, "Location is off, so this is Downtown Edmonton. Tap the place name to try again.");
});

// ---------- the city in the address ----------
test("a copied link carries its city, in Edmonton too", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });
  await b.settle();
  assert.equal(b.address, "/");                              // nothing chosen yet: the plain address
  await b.pick("cats", { cat: "wings" });
  assert.equal(b.address, "/?city=edmonton&cat=wings");      // it used to be /?cat=wings, which opened Toronto's wings in Toronto
  // someone in Toronto, whose Foodish usually shows Toronto, opens that link
  const friend = open({ url: b.address, storage: { city: "toronto" }, fetch: serve(file()) });
  await friend.settle();
  assert.equal(friend.state.city, "edmonton");
  assert.equal(friend.state.cityLocked, true);
  assert.equal(friend.state.cat, "wings");
});

test("reloading doesn't turn a city the visitor never chose into a chosen one", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });
  await b.settle();
  await b.pick("cats", { cat: "wings" });
  const again = b.reload();
  await again.settle();
  assert.equal(again.address, "/?city=edmonton&cat=wings");
  assert.equal(again.state.cat, "wings");
  assert.equal(again.state.cityLocked, false);
  // so when they travel, the same tab follows them
  const inToronto = b.reload({ location: "granted", position: { lat: 43.6532, lng: -79.3832 } });
  await inToronto.settle();
  assert.equal(inToronto.state.city, "toronto");
});

test("a Vancouver regular who never picked a city keeps the plain address, and is followed when they travel", async () => {
  const b = open({ storage: { city: "vancouver" }, fetch: serve(file()) });
  await b.settle();
  assert.equal(b.state.city, "vancouver");
  assert.equal(b.address, "/");                              // it used to become /?city=vancouver, which a reload then read as a choice
  const inToronto = b.reload({ location: "granted", position: { lat: 43.6532, lng: -79.3832 } });
  await inToronto.settle();
  assert.equal(inToronto.state.cityLocked, false);
  assert.equal(inToronto.state.city, "toronto");
});

test("a city picked in the picker is in the address and stays picked on reload", async () => {
  const b = open({ ...edmonton, fetch: serve(file()) });
  await b.settle();
  await b.pick("cityPanel", { city: "vancouver" });
  assert.equal(b.address, "/?city=vancouver");
  const again = b.reload({ location: "granted", position: C });   // even standing in Edmonton
  await again.settle();
  assert.equal(again.state.city, "vancouver");
  assert.equal(again.state.cityLocked, true);
});

test("the back button returns to the city that entry showed", async () => {
  const b = open({ storage: { city: "toronto" }, fetch: serve(file()) });
  await b.settle();
  const first = b.history.state;                             // the note on the entry the page opened with
  assert.deepEqual({ city: first.city, chosen: first.chosen }, { city: "toronto", chosen: false });
  await b.pick("cats", { cat: "wings" });
  assert.equal(b.address, "/?city=toronto&cat=wings");
  await b.back("/", first);
  assert.equal(b.state.city, "toronto");                     // the plain address is not "the default city"
  assert.equal(b.state.cat, null);
  // after picking another city further on, Back still returns to Toronto, unpicked
  await b.pick("cats", { cat: "wings" });
  await b.pick("cityPanel", { city: "vancouver" });
  assert.equal(b.address, "/?city=vancouver");               // (a new city starts with every kind of deal)
  await b.back("/", first);
  assert.equal(b.state.city, "toronto");
  assert.equal(b.state.cityLocked, false);
});

// ---------- the map view on a wide screen (styles.css) ----------
// Which @media blocks a rule sits in. Enough of a CSS reader for this one question.
function mediaOf(css, selector) {
  const at = css.indexOf(selector);
  assert.notEqual(at, -1, `${selector} is in styles.css`);
  const stack = [];
  let head = "";
  for (let i = 0; i < at; i++) {
    const ch = css[i];
    if (ch === "{") { stack.push(head.trim()); head = ""; } else if (ch === "}") { stack.pop(); head = ""; } else if (ch === ";") head = ""; else head += ch;
  }
  return stack.filter((h) => h.startsWith("@media"));
}
test("the map view hides the list, count and footer on phones only", () => {
  const css = readFileSync(new URL("../site/styles.css", import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  // A shared ?view=map link opened on a laptop used to show only the map, with no visible way back to the list.
  assert.deepEqual(mediaOf(css, "body.view-map .list"), ["@media (max-width: 1023px)"]);
  assert.deepEqual(mediaOf(css, "body.view-map .cats-row.on-map"), ["@media (max-width: 1023px)"]);
  const hide = /body\.view-map \.list,[^{]*\{([^}]*)\}/.exec(css);
  for (const part of [".list", ".foot", ".hero"]) assert.ok(hide[0].includes(`body.view-map ${part}`), part);
  assert.match(hide[1], /display:\s*none/);
  // and the wide layout starts exactly where the phone one stops
  assert.match(css, /@media \(min-width: 1024px\)/);
  assert.equal([...css.matchAll(/body\.view-map[^{]*\{[^}]*display:\s*none/g)].length, 1, "no other rule hides things in map view");
});

test("opened with ?view=map on a wide screen, the list is drawn beside the map", async () => {
  const b = open({ ...edmonton, url: "/?view=map&cat=wings", desktop: true, fetch: serve(file()) });
  await b.settle();
  assert.equal(b.screen().count, "1");
  assert.match(b.screen().list, /The Pint/);
});
