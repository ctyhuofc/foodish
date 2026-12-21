/* When is a deal "on"? The single rulebook, browser side.
 * Mirrors pipeline/deal_state.py; both must pass every case in spec/deal-states.json
 * (run: node --test tests/*.test.mjs). Loaded as a plain <script> before app.js (window.FoodishDealState),
 * and as a CommonJS module by the tests.
 *
 * States: expired · upcoming · not_today · all_day · later · on_now · ended · scheduled
 * (meanings in spec/deal-states.json). "all_day" is never "on now": we don't know opening hours.
 *
 * How a deal's values are read is part of the rulebook too ("reading" and "values" in the spec): toMins(),
 * daysOf() and dateOf() accept exactly the same text and numbers as the Python side, and nothing here
 * throws on an odd value. A hand-typed deal can't make the app and the alerts disagree.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.FoodishDealState = api;
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";
  const EVERY_DAY = [0, 1, 2, 3, 4, 5, 6];
  const MIDNIGHT = 24 * 60;
  const DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const S = Object.freeze({
    EXPIRED: "expired", UPCOMING: "upcoming", NOT_TODAY: "not_today", ALL_DAY: "all_day",
    LATER: "later", ON_NOW: "on_now", ENDED: "ended", SCHEDULED: "scheduled",
  });

  // Alberta and British Columbia both stopped changing their clocks in 2026. Many phones' and browsers'
  // time-zone data still expect the old November fall-back, which would put every "on now" an hour
  // off, so from that moment we use each zone's fixed offset instead. (Etc/GMT+6 means UTC-6.)
  // Zones not listed here (e.g. America/Toronto, which still changes clocks) use the device's normal tz data.
  const FIXED = {
    "America/Edmonton": { from: Date.UTC(2026, 10, 1, 8, 0), zone: "Etc/GMT+6" },  // Alberta: UTC-6 all year
    "America/Vancouver": { from: Date.UTC(2026, 10, 1, 9, 0), zone: "Etc/GMT+7" }, // B.C.: UTC-7 all year
  };

  // A wall-clock moment in the given zone: { date: "YYYY-MM-DD", day: 0-6 (0 = Sunday), mins: minutes since midnight or null }
  // The zone to format a moment with (handles the switch to permanent offsets above).
  function zoneFor(timeZone, when) {
    const fixed = FIXED[timeZone];
    return fixed && when.getTime() >= fixed.from ? fixed.zone : timeZone;
  }

  function zonedNow(timeZone, now) {
    const when = now || new Date();
    const zone = zoneFor(timeZone, when);
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", weekday: "short",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    }).formatToParts(when);
    const get = (t) => parts.find((p) => p.type === t).value;
    return {
      date: `${get("year")}-${get("month")}-${get("day")}`,
      day: DAY_NAMES.indexOf(get("weekday")),
      mins: (parseInt(get("hour"), 10) % 24) * 60 + parseInt(get("minute"), 10),
    };
  }

  // "2026-11-11T17:40" or "2026-11-11" (wall clock) -> moment. Used by the shared test cases.
  function momentFromLocal(text) {
    const [date, clock] = text.split("T");
    const day = new Date(date + "T12:00:00Z").getUTCDay();
    let mins = null;
    if (clock) { const [h, m] = clock.split(":").map(Number); mins = h * 60 + m; }
    return { date, day, mins };
  }

  const isDeal = (deal) => deal !== null && typeof deal === "object" && !Array.isArray(deal);
  // The only characters trimmed from around a time or date: space, tab, new line, return (the same four in
  // Python; trim() and Python's strip() each remove a different set of odd characters).
  const tidy = (text) => text.replace(/^[ \t\n\r]+|[ \t\n\r]+$/g, "");
  // "15:00" -> 900. Anything that isn't H:MM or HH:MM in plain digits is no time at all (null).
  function toMins(hhmm) {
    if (typeof hhmm !== "string") return null;
    const m = /^([01]?[0-9]|2[0-3]):([0-5][0-9])$/.exec(tidy(hhmm));
    return m ? Number(m[1]) * 60 + Number(m[2]) : null;
  }
  // The day in a valid_from / valid_until value, as "YYYY-MM-DD". A time written after it is left off
  // ("2026-11-11T00:00" is the 11th). Anything else can't be read and counts as no date (null).
  function dateOf(value) {
    if (typeof value !== "string") return null;
    const m = /^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])(?![0-9])/.exec(tidy(value));
    return m ? m[0] : null;
  }
  // The weekdays a deal runs on. Missing, null or an empty list: every day. A list: its whole numbers 0-6.
  // A days value that can't be read (not a list, or a list with no usable day in it, like ["Wed"]) gives no
  // days at all: the deal is shown on none, because guessing "every day" would advertise a Wednesday deal all week.
  function daysOf(deal) {
    const raw = isDeal(deal) ? deal.days : "";
    if (raw == null) return EVERY_DAY;
    if (!Array.isArray(raw)) return [];
    if (!raw.length) return EVERY_DAY;
    return raw.filter((d) => typeof d === "number" && Number.isInteger(d) && d >= 0 && d <= 6).map((d) => d + 0); // + 0: -0 is 0
  }
  const runsOn = (deal, day) => daysOf(deal).includes(day);
  // Inside its valid_from / valid_until dates (both inclusive). `date` is "YYYY-MM-DD".
  function isLive(deal, date) {
    if (!isDeal(deal)) return false;
    if (typeof date !== "string") return true;
    const until = dateOf(deal.valid_until), since = dateOf(deal.valid_from);
    return !(until && until < date) && !(since && since > date);
  }
  // The calendar day before "YYYY-MM-DD". Plain arithmetic, the same in Python.
  function dayBefore(date) {
    const m = typeof date === "string" ? /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(date) : null;
    if (!m) return date;
    let y = Number(m[1]), mo = Number(m[2]);
    const d = Number(m[3]), two = (n) => String(n).padStart(2, "0"), four = (n) => String(n).padStart(4, "0");
    if (d > 1) return `${four(y)}-${two(mo)}-${two(d - 1)}`;
    if (mo > 1) mo -= 1; else { y -= 1; mo = 12; }
    if (y < 1) return date;
    const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0);
    const last = mo === 2 && leap ? 29 : [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mo >= 1 && mo <= 12 ? mo - 1 : 0];
    return `${four(y)}-${two(mo)}-${two(last)}`;
  }

  // A deal with an end but no start ("lunch until 4 pm") starts this long before its end, but no later than
  // 11:00 (and no earlier than midnight). We don't know opening hours; "from midnight" lit lunch deals at 6 am.
  const ASSUMED_LEAD = 4 * 60, LATEST_ASSUMED_START = 11 * 60;
  // When the deal starts (minutes after midnight): its start time, or the assumed start for an end-only deal.
  function startOf(deal) {
    if (!isDeal(deal)) return null;
    const start = toMins(deal.start), end = toMins(deal.end);
    // an end of 00:00 with no start is "until midnight": the end of the day, not its first minute
    if (start == null && end != null) return Math.max(0, Math.min(LATEST_ASSUMED_START, (end || MIDNIGHT) - ASSUMED_LEAD));
    return start;
  }

  function dealState(deal, at) {
    if (!isDeal(deal)) return S.NOT_TODAY; // not a deal at all (a stray null in the file): shown on no day
    const days = daysOf(deal);
    const start = toMins(deal.start), end = toMins(deal.end);
    const overnight = start != null && end != null && end <= start;
    // After midnight, last night's late deal may still be running. That tail belongs to the night it
    // started on, so it is YESTERDAY's date that must be inside valid_from / valid_until: a 9 pm-2 am deal
    // valid until 31 Dec is still on at 1 am on 1 Jan, and one valid from the 16th is not on at 1 am on the 16th.
    if (at.mins != null && overnight && at.mins < end && days.includes((at.day + 6) % 7) && isLive(deal, dayBefore(at.date))) return S.ON_NOW;
    const until = dateOf(deal.valid_until), since = dateOf(deal.valid_from);
    if (until && until < at.date) return S.EXPIRED;
    if (since && since > at.date) return S.UPCOMING;
    if (at.mins == null) {
      if (!days.includes(at.day)) return S.NOT_TODAY;
      return start == null && end == null ? S.ALL_DAY : S.SCHEDULED;
    }
    if (!days.includes(at.day)) return S.NOT_TODAY;
    if (start == null && end == null) return S.ALL_DAY;
    const winStart = startOf(deal) ?? 0;
    const winEnd = overnight || !end ? MIDNIGHT : end; // no end, or an end of 00:00: until midnight
    if (at.mins < winStart) return S.LATER;
    if (at.mins < winEnd) return S.ON_NOW;
    return S.ENDED;
  }

  return { STATES: S, dealState, startOf, zonedNow, zoneFor, momentFromLocal, toMins, daysOf, dateOf, dayBefore, runsOn, isLive };
});
