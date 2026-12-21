// Browser side of the shared deal-timing rules: must pass every case in spec/deal-states.json.
// Run: node --test tests/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const ds = require("../site/deal-state.js");
const spec = JSON.parse(readFileSync(new URL("../spec/deal-states.json", import.meta.url), "utf8"));

for (const c of spec.cases) {
  test(c.name, () => assert.equal(ds.dealState(c.deal, ds.momentFromLocal(c.at)), c.expect));
}

test("spec lists exactly the states the code returns", () => {
  assert.deepEqual(new Set(Object.keys(spec.states)), new Set(Object.values(ds.STATES)));
});

// How a deal's values are read ("reading" and "values" in the spec): the same list the Python side runs.
const READERS = { time: ds.toMins, date: ds.dateOf, days: (v) => ds.daysOf({ days: v }), start: ds.startOf, "day before": ds.dayBefore };
test("every spec value is read the way the spec says", () => {
  for (const v of spec.values) {
    assert.equal(JSON.stringify(READERS[v.read](v.value)), JSON.stringify(v.as), `${v.read} ${JSON.stringify(v.value)}`);
  }
  assert.deepEqual(new Set(spec.values.map((v) => v.read)), new Set(Object.keys(READERS)));
});
test("a deal with no days at all runs every day; unreadable days run on none", () => {
  assert.deepEqual(ds.daysOf({}), [0, 1, 2, 3, 4, 5, 6]);
  for (const days of ["Wed", 3, ["Wed"], [true], {}, ""]) {
    assert.deepEqual([0, 1, 2, 3, 4, 5, 6].filter((d) => ds.runsOn({ days }, d)), [], JSON.stringify(days));
  }
});
test("inside its dates: a time after the date is left off, unreadable dates are ignored", () => {
  const deal = { valid_from: "2026-11-11T09:00", valid_until: "2026-11-13 23:00" };
  assert.deepEqual([10, 11, 12, 13, 14].map((d) => ds.isLive(deal, `2026-11-${d}`)), [false, true, true, true, false]);
  assert.equal(ds.isLive({ valid_until: 20261110, valid_from: ["2099-01-01"] }, "2026-11-11"), true);
  assert.equal(ds.isLive(null, "2026-11-11"), false);
});
// Whatever is in a deal, there is an answer and no exception: one odd record can't blank the list.
test("no odd value in any field throws", () => {
  const ODD = [null, undefined, true, false, 0, 3, -1, 3.5, 1e30, "", " ", "Wed", "3", "15:00", "\ufeff15:00", "2026-11-11", "2026-11-11T00:00",
    [], [3], ["Wed"], [null], [[3]], [true], {}, { 0: 3 }, 20261111];
  const states = new Set(Object.values(ds.STATES));
  const moments = ["2026-11-11T16:00", "2026-11-12T01:00", "2026-11-11"].map(ds.momentFromLocal);
  for (const field of ["days", "start", "end", "valid_from", "valid_until"]) {
    for (const odd of ODD) {
      const deal = { days: [3], start: "21:00", end: "02:00", [field]: odd };
      for (const at of moments) {
        assert.ok(states.has(ds.dealState(deal, at)), `${field} ${JSON.stringify(odd)}`);
        ds.startOf(deal); ds.daysOf(deal); ds.runsOn(deal, at.day); ds.isLive(deal, at.date);
      }
    }
  }
});
test("things that aren't deals are not_today, never an error", () => {
  const at = ds.momentFromLocal("2026-11-11T16:00");
  for (const junk of [null, undefined, 0, 7, true, "deal", [], [{}], 3.5]) {
    assert.equal(ds.dealState(junk, at), "not_today");
    assert.deepEqual([ds.daysOf(junk), ds.startOf(junk), ds.isLive(junk, at.date), ds.runsOn(junk, 3)], [[], null, false, false]);
  }
});

// Alberta stays on UTC-6 year-round from 1 Nov 2026; these must hold even with a device's outdated tz data.
const at = (iso) => ds.zonedNow("America/Edmonton", new Date(iso));
test("Edmonton clock: November evening is UTC-6", () => assert.deepEqual(at("2026-11-11T23:30:00Z"), { date: "2026-11-11", day: 3, mins: 1050 }));
test("Edmonton clock: just after UTC midnight is still yesterday", () => assert.deepEqual(at("2026-11-12T03:00:00Z"), { date: "2026-11-11", day: 3, mins: 1260 }));
test("Edmonton clock: midnight reads as 0, not 24", () => assert.equal(at("2026-11-12T06:00:00Z").mins, 0));
test("Edmonton clock: January 2027 stays UTC-6", () => assert.equal(at("2027-01-15T18:00:00Z").mins, 720));
test("Edmonton clock: summer is UTC-6", () => assert.equal(at("2026-07-01T18:00:00Z").mins, 720));
test("Edmonton clock: old winters were UTC-7", () => assert.equal(at("2026-01-15T19:00:00Z").mins, 720));

// Every city in cities.json keeps its fixed UTC offset all year, whatever the device's tz data says.
const cities = JSON.parse(readFileSync(new URL("../cities.json", import.meta.url), "utf8")).cities;
for (const c of cities) {
  const summer = c.utc_offset_hours + (c.observes_dst ? 1 : 0);
  test(`${c.name} clock: UTC${c.utc_offset_hours} in January, UTC${summer} in July 2027`, () => {
    const noon = (off) => (12 + off + 24) % 24 * 60;
    assert.equal(ds.zonedNow(c.timezone, new Date("2027-01-15T12:00:00Z")).mins, noon(c.utc_offset_hours));
    assert.equal(ds.zonedNow(c.timezone, new Date("2027-07-15T12:00:00Z")).mins, noon(summer));
  });
}
test("Toronto clock: one hour ahead of Edmonton this winter", () => {
  assert.equal(ds.zonedNow("America/Toronto", new Date("2026-11-11T21:30:00Z")).mins, 990);
});
test("Toronto clock: springs forward on 14 Mar 2027", () => {
  assert.equal(ds.zonedNow("America/Toronto", new Date("2027-03-14T06:59:00Z")).mins, 119);
  assert.equal(ds.zonedNow("America/Toronto", new Date("2027-03-14T07:00:00Z")).mins, 180);
});
test("Vancouver clock: an hour behind Edmonton", () => {
  const at = new Date("2026-11-11T21:30:00Z");
  assert.equal(ds.zonedNow("America/Edmonton", at).mins, 930);
  assert.equal(ds.zonedNow("America/Vancouver", at).mins, 870);
});
test("Vancouver clock: old winters were UTC-8", () => assert.equal(ds.zonedNow("America/Vancouver", new Date("2026-01-15T20:00:00Z")).mins, 720));
test("same moment, same happy hour: on in Edmonton, not yet in Vancouver", () => {
  const deal = { start: "15:00", end: "18:00" }, at = new Date("2026-11-11T21:30:00Z");
  assert.equal(ds.dealState(deal, ds.zonedNow("America/Edmonton", at)), "on_now");
  assert.equal(ds.dealState(deal, ds.zonedNow("America/Vancouver", at)), "later");
});
