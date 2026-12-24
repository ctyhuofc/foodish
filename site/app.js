/* Foodish — front-end app ("Blue Hour" design). No build step: plain JS, works on any static host.
 * The rule everywhere: a deal that is on right now is lit (yellow); later today is an outline; all day sits on
 * the blue band; deals that have ended aren't shown. Deal timing comes only from deal-state.js; the look (Daylight or
 * Blue Hour) only from sky.js. State machines are documented in docs/STATE_MACHINES.md. */
(() => {
  "use strict";
  const CFG = window.FOODISH_CONFIG;
  const DS = window.FoodishDealState;
  const SKY = window.FoodishSky;
  const AS = window.FoodishAppState;   // the app's page-free rules (address bar, status line, alerts, form)
  const ST = DS.STATES;
  const DAY_LONG = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  const $ = (id) => document.getElementById(id);

  // ---------- safe localStorage ----------
  const store = {
    get(k, d) { try { const v = localStorage.getItem("foodish:" + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("foodish:" + k, JSON.stringify(v)); } catch {} },
  };

  // ---------- state ----------
  const LOAD = Object.freeze({ LOADING: "loading", READY: "ready", ERROR: "error" });
  // "away": we know where the visitor is, but it's far from the city being shown, so distances are measured
  // from that city's centre.
  const LOC = Object.freeze({ LOCATING: "locating", PRECISE: "precise", LAST_KNOWN: "last_known", DEFAULT: "default", AWAY: "away" });
  const STALE_AFTER_H = 36;            // the whole file is older than this: a gentle "last checked" note
  const STALE_DEAL_DAYS = 30;          // one deal not re-checked for this long: "may be out of date"
  const RADII = [1, 2, 5, 10, 999];
  const CITIES = CFG.CITIES;
  const NEAR_KM = 100;
  const MOVED_KM = 0.15;               // the nearby-watch redraws the list after a move this big
  const NEARBY_KM = 0.4;               // "near a deal": this close to a place with something on now
  const LOAD_TIMEOUT_MS = 20000;       // a deals download that hasn't finished by now has stalled: offer Try again
  const REFRESH_AFTER_H = 20;          // deals this old are fetched again (when the tab comes back, or while it stays open)
  const REFRESH_EVERY_MS = 60 * 60 * 1000; // ...but a tab left open asks at most once an hour
  const SW_READY_MS = 10000;           // how long to wait for the service worker before giving up on a sign-up
  const cityById = (id) => CITIES.find((c) => c.id === id);
  // Big chains, for the "Include big chains" switch (matched against restaurant names).
  const CHAINS = ["domino", "papa john", "panago", "pizza 73", "pizza hut", "little caesar", "boston pizza", "earls",
    "carl s jr", "east side mario", "freshii", "wok box", "chuck e", "blaze pizza", "smashburger", "mcdonald", "a and w", // isChain turns "&" into "and": "A&W" is matched as "a and w"
    "wendy", "burger king", "subway", "kfc", "popeyes", "starbucks", "tim horton", "booster juice", "dairy queen",
    "denny", "ihop", "applebee", "montana s", "kelseys", "swiss chalet", "harvey s", "taco bell", "five guys", "mary brown",
    "the keg", "cactus club", "joey", "moxie", "white spot", "milestones", "chipotle", "osmow", "mucho burrito", "quesada"];

  const state = {
    city: CFG.DEFAULT_CITY, cityLocked: false, gps: null,
    load: LOAD.LOADING, data: null, byId: new Map(),
    loadSeq: 0,           // each load() gets a number; only the newest one may show its result
    loadError: null,      // why the last load failed (shown only while there are no deals to show)
    loadAt: 0,            // when the last load() started (a tab left open refreshes at most once an hour)
    stale: false,         // the deals file is over a day old
    loc: null, me: null,
    locNote: null,        // a note about the visitor's location ("Location is off, so…"), for the status line
    day: null,            // 0-6, null = today
    onNow: false,         // ?now=1: only what's on right now
    radius: store.get("radius", 5),
    cat: null, q: "",
    view: "list",
    chains: store.get("chains", true),
    lookPref: store.get("look", "auto"),  // auto | day | night (the menu setting)
    lookForced: null,                      // ?look=day|night, for testing; never saved
    look: document.documentElement.dataset.look || "night",
    histStep: null,       // view|day|category last written to the address (for the back button)
    open: new Set(),      // place blocks showing "what else is on"
    allDayAll: false,
    nowAll: false,        // show every place on now (the list starts with the first 8)
    laterAll: false,      // show every start time later today (the list starts with the first 5)
    schedAll: new Set(),  // other-day sections opened in full, as "day|section"
    sel: null,            // place selected on the map
    selDismissed: false,  // the visitor closed the map card: don't pick a place for them again until something changes
    panel: null,          // the open drop-down: null | "city" | "search"
    submit: AS.SUBMIT.IDLE, // the "A deal we missed?" form
    alertsBusy: false,    // an alerts change is being set up (a second tap waits for it)
    map: null, layer: null, meMarker: null, mapKey: "",
    watchId: null, lastScroll: 0,
  };

  // ---------- time ----------
  const city = () => cityById(state.city);
  const cityCentre = () => ({ lat: city().center[0], lng: city().center[1] });
  const nowLocal = () => DS.zonedNow(city().timezone);
  const clock = (m) => { m = ((m % 1440) + 1440) % 1440; const h = Math.floor(m / 60), mm = m % 60; return `${((h + 11) % 12) + 1}:${String(mm).padStart(2, "0")}`; };
  const ampm = (m) => (((m % 1440) + 1440) % 1440 >= 720 ? "pm" : "am");
  const clockAP = (m) => `${clock(m)} ${ampm(m)}`;
  const shortAP = (m) => { const c = clock(m); return (c.endsWith(":00") ? c.slice(0, -3) : c) + " " + ampm(m); };
  function hoursText(d) {
    const s = DS.toMins(d.start), e = DS.toMins(d.end);
    if (s != null && e != null) return `${shortAP(s)} to ${shortAP(e)}`;
    if (s != null) return `from ${shortAP(s)} to close`;
    if (e != null) return `until ${shortAP(e)}`;
    return "all day";
  }
  function daysText(d) {
    // the same reading as deal-state.js: day values that aren't 0-6 don't count (a 7 used to crash Details)
    // (a deal whose days can't be read at all runs on no day, so it is never shown and never gets here)
    const ds = [...new Set(DS.daysOf(d))].sort();
    if (!ds.length || ds.length === 7) return "Every day";
    if (ds.join() === "1,2,3,4,5") return "Weekdays";
    if (ds.join() === "0,6") return "Weekends";
    return ds.map((x) => DAY_LONG[x].slice(0, 3)).join(", ");
  }
  const leftText = (m) => (m < 60 ? `${m} MIN` : `${Math.floor(m / 60)} H ${String(m % 60).padStart(2, "0")}`);
  // When an "on now" deal ends, in minutes on today's clock (may pass 1440 for after-midnight endings). null = until close.
  function endsAt(d, now) {
    const s = DS.toMins(d.start), e = DS.toMins(d.end);
    if (e == null) return null;
    if (s == null && e === 0) return 1440; // "until midnight" with no start: the end of today, not its first minute
    if (s != null && e <= s) return now.mins < e ? e : e + 1440; // overnight: tail after midnight, or tonight's end
    return e;
  }
  // The city's UTC offset in minutes right now (for calendar files).
  function utcOffsetMins() {
    const n = new Date(), z = DS.zonedNow(city().timezone, n);
    const local = Date.UTC(+z.date.slice(0, 4), +z.date.slice(5, 7) - 1, +z.date.slice(8, 10), Math.floor(z.mins / 60), z.mins % 60);
    return Math.round((local - Math.floor(n.getTime() / 60000) * 60000) / 60000);
  }

  // ---------- geo ----------
  function km(a, b) {
    const R = 6371, toR = (x) => (x * Math.PI) / 180;
    const dLat = toR(b.lat - a.lat), dLng = toR(b.lng - a.lng);
    const h = Math.sin(dLat / 2) ** 2 + Math.cos(toR(a.lat)) * Math.cos(toR(b.lat)) * Math.sin(dLng / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }
  const kmShort = (d) => (d < 1 ? d.toFixed(2) : d < 10 ? d.toFixed(1) : String(Math.round(d)));
  const kmCaps = (d) => `${kmShort(d)} KM`;
  const radiusText = (r) => (r >= 999 ? `all of ${city().name}` : `${r} km`);

  // ---------- text helpers ----------
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  const isChain = (name) => { const k = " " + String(name || "").toLowerCase().replace(/&/g, " and ").replace(/[^a-z0-9]+/g, " ") + " "; return CHAINS.some((c) => k.includes(" " + c)); };
  function priceValue(p) {
    if (!p) return null;
    const cents = /(\d+(?:\.\d+)?)\s*¢/.exec(p); if (cents) return +cents[1] / 100;
    const m = /\$\s*(\d+(?:\.\d+)?)/.exec(p) || /^(\d+(?:\.\d+)?)$/.exec(p.trim());
    return m ? +m[1] : null;
  }
  const percentOff = (p) => { const m = /(\d{1,2})\s*%/.exec(p || ""); return m ? +m[1] : null; };
  // The big figure for a deal: its price, or (no price) a short word from its title.
  function figure(d) {
    if (d.price) return { text: d.price, word: !/\d/.test(d.price) || d.price.length > 9 };
    return { text: shortTitle(d.title), word: true };
  }
  const shortTitle = (t) => { const s = String(t || "Deal"); return s.length > 22 ? s.slice(0, 21).trimEnd() + "…" : s; };
  // The small caps line under a big figure: what the price buys. A deal with no price already shows its title big,
  // so it gets a short piece of its description instead (descLine).
  const what = (d) => (d.price ? d.price_unit || d.title : "");
  const descLine = (d) => { const s = String(d.description || "").trim(); return s.length > 90 ? s.slice(0, 88).replace(/\s+\S*$/, "") + "…" : s; };
  const under = (d) => (d.price ? `<span class="unit">${esc(what(d))}</span>` : descLine(d) ? `<span class="desc-s">${esc(descLine(d))}</span>` : "");
  const fig = (d, extra = "") => { const f = figure(d); return `<span class="num${f.word ? " word" : ""}${extra}">${esc(f.text)}</span>`; };
  // Small line icons for the place actions (stroked by the shared svg rule in styles.css).
  const ICON = {
    pin: '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 22s7-6.2 7-12a7 7 0 1 0-14 0c0 5.8 7 12 7 12z"/><circle cx="12" cy="10" r="2.5"/></svg>',
    go: '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 11 21 3l-8 18-2-8z"/></svg>',
    web: '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.8 3 2.8 15 0 18M12 3c-2.8 3-2.8 15 0 18"/></svg>',
  };
  // A small line drawing for each kind of deal, drawn like the other icons: readable in any language.
  const FOOD = {
    beer: '<path d="M5 8h10v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1z"/><path d="M15 11h2a2 2 0 0 1 2 2v2a2 2 0 0 1-2 2h-2"/><path d="M5 8c0-2 1.5-3 3-3 .8-1.3 2.2-2 3.5-1.5C13 3.2 15 4.5 15 6.5V8"/><path d="M8.5 11v7M11.5 11v7"/>',
    cocktail: '<path d="M4 4h16l-8 9z"/><path d="M12 13v7M8 20h8"/><circle cx="14.5" cy="6.5" r="1"/>',
    wine: '<path d="M8 3h8v5a4 4 0 0 1-8 0z"/><path d="M12 12v8M8 20h8"/>',
    whisky: '<path d="M6 6h12l-1.5 13a1 1 0 0 1-1 1h-7a1 1 0 0 1-1-1z"/><path d="M6.5 11h11"/><path d="M10 13h3v3h-3z"/>',
    cheers: '<path d="M4 5h5v3a2.5 2.5 0 0 1-5 0z"/><path d="M6.5 10.5V18M4.5 18h4"/><path d="M15 5h5v3a2.5 2.5 0 0 1-5 0z"/><path d="M17.5 10.5V18M15.5 18h4"/><path d="M12 2v3M10 3.2l.8 1.3M14 3.2l-.8 1.3"/>',
    burger: '<path d="M4 11a8 6 0 0 1 16 0z"/><path d="M3 14h18"/><path d="M5 17h14v1a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2z"/>',
    pizza: '<path d="M12 21 3 6a15 15 0 0 1 18 0z"/><circle cx="9.5" cy="9" r="1.3"/><circle cx="14.5" cy="10" r="1.3"/><circle cx="12" cy="14.5" r="1.3"/>',
    wings: '<path d="M10 14c-2-2-2-6 1-9s7-3 9 0 0 7-3 9-5 2-7 0z"/><path d="M10 14l-3.5 3.5"/><circle cx="4.8" cy="17.6" r="1.4"/><circle cx="6.4" cy="19.2" r="1.4"/>',
    taco: '<path d="M3 17a9 9 0 0 1 18 0z"/><path d="M7.5 12.5l1-1.5M11.5 10.5l1-1.5M15.5 12l1-1.5"/>',
    pasta: '<path d="M3 12h18a9 9 0 0 1-18 0z"/><path d="M8 12c0-3 2-3 2-7M12 12c0-3 2-3 2-7M16 12c0-2.5-1.5-3.5-1.5-5.5"/>',
    steak: '<path d="M4 13c0-5 4-8 9-8s7 3 7 6-3 4-5 6-4 3-7 3-4-3-4-7z"/><circle cx="14" cy="10" r="2"/>',
    sushi: '<ellipse cx="12" cy="8" rx="7" ry="3"/><path d="M5 8v8c0 1.7 3.1 3 7 3s7-1.3 7-3V8"/><ellipse cx="12" cy="8" rx="3" ry="1.2"/>',
    fish: '<path d="M2 12c3-5 10-6 15 0-5 6-12 5-15 0z"/><path d="M17 12l4-4v8z"/><circle cx="7" cy="11" r=".8"/>',
    fries: '<path d="M5 10h14l-2 11H7z"/><path d="M8 10 6.5 3M10.5 10 10 2.5M13.5 10 14 2.5M16 10 17.5 3"/>',
    coffee: '<path d="M4 9h12v6a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5z"/><path d="M16 11h1.5a2.5 2.5 0 0 1 0 5H16"/><path d="M8 3c-1 1 1 2 0 4M12 3c-1 1 1 2 0 4"/>',
    cake: '<path d="M4 20h16v-8H4z"/><path d="M4 15c2 1 4 1 6 0s4-1 6 0 3 1 4 0"/><path d="M12 12V8"/><path d="M12 4.5c1 1 1 2 0 2.5-1-.5-1-1.5 0-2.5z"/>',
    egg: '<circle cx="10" cy="12" r="7"/><path d="M17 12h5"/><circle cx="10" cy="12" r="2"/>',
    sandwich: '<path d="M3 18 12 5l9 13z"/><path d="M5.5 14.5h13"/>',
    family: '<circle cx="7" cy="6" r="2"/><circle cx="17" cy="6" r="2"/><circle cx="12" cy="11" r="1.5"/><path d="M4 20v-6a3 3 0 0 1 6 0v6M14 20v-6a3 3 0 0 1 6 0v6M10.5 20v-3a1.5 1.5 0 0 1 3 0v3"/>',
    kids: '<circle cx="12" cy="7" r="3"/><path d="M7 21v-4a5 5 0 0 1 10 0v4"/>',
    moon: '<path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/>',
    leaf: '<path d="M5 19c0-9 6-14 15-14 0 9-5 15-14 15"/><path d="M5 19l8-8"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    plate: '<path d="M7 3v7a2 2 0 0 0 4 0V3M9 3v18"/><path d="M17 3c-2 2-2 7 0 9v9"/>',
    all: '<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z"/>',
  };
  const fi = (k, size = 22) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true">${FOOD[k] || FOOD.plate}</svg>`;
  const CAT_ICON = { drinks: "beer", "happy hour": "cheers", pizza: "pizza", lunch: "sandwich", appetizers: "fries", family: "family", pasta: "pasta", wings: "wings", seafood: "fish", burgers: "burger", "late night": "moon", chicken: "wings", tacos: "taco", breakfast: "egg", steak: "steak", dessert: "cake", brunch: "egg", kids: "kids", vegetarian: "leaf", coffee: "coffee", sushi: "sushi", "early bird": "sun", combo: "plate" };
  // The deal's own words win, food before drink (a burger & pint is a burger, a cocktail a cocktail); then its most specific kind.
  const WORD_ICON = [[/wing/i, "wings"], [/burger/i, "burger"], [/pizza/i, "pizza"], [/taco/i, "taco"], [/pasta|spaghetti|linguine/i, "pasta"], [/steak/i, "steak"], [/sushi|roll/i, "sushi"], [/oyster|shrimp|mussel|fish/i, "fish"], [/nacho|fries|appet|app\b|bites/i, "fries"], [/coffee|latte/i, "coffee"], [/dessert|cake|pie/i, "cake"],
    [/cocktail|martini|margarita|caesar/i, "cocktail"], [/wine|prosecco|sangria/i, "wine"], [/highball|whisk|rye|shot|spirit|tequila/i, "whisky"], [/pint|beer|draft|draught|lager|ipa|jug|pitcher|bottle|tall ?can|sleeve/i, "beer"]];
  const GENERIC = new Set(["happy hour", "drinks", "lunch", "family", "late night", "kids", "early bird", "combo", "deals"]);
  const emo = (d) => {
    const text = `${d.price_unit || ""} ${d.title || ""}`;
    const w = WORD_ICON.find(([re]) => re.test(text));
    if (w) return fi(w[1], 20);
    const cats = d.categories || [];
    return fi(cats.filter((c) => !GENERIC.has(c)).concat(cats).map((c) => CAT_ICON[c]).find(Boolean) || "plate", 20);
  };
  ICON.more = '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
  ICON.map = '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2z"/><path d="M9 4v14M15 6v14"/></svg>';
  // What a price buys, in a few words: the unit when it says something ("pints", "6 oz wine"),
  // else the deal's name ("$5 late night favourites", "20% off happy hour").
  const VAGUE_UNIT = new Set(["each", "select items", "drinks", "deals", "items", "per person"]);
  const lowerFirst = (t) => (/^[A-Z][a-z]/.test(t) ? t[0].toLowerCase() + t.slice(1) : t);
  const forWhat = (d) => {
    if (!d.price) return d.title;
    return d.price_unit && !VAGUE_UNIT.has(d.price_unit.toLowerCase()) ? d.price_unit : lowerFirst(d.title || "");
  };
  const directions = (r) => `https://www.google.com/maps/dir/?api=1&destination=${r.lat},${r.lng}`;
  function staleNote(d) {
    if (!d.verified_at) return "";
    const t = Date.parse(d.verified_at.slice(0, 10) + "T12:00:00Z");
    if (isNaN(t) || Date.now() - t < STALE_DEAL_DAYS * 864e5) return "";
    return `May be out of date: last seen on their site ${new Date(t).toLocaleDateString("en-CA", { month: "short", day: "numeric" })}.`;
  }

  // ---------- city ----------
  // First visit, before any location permission: guess the city from the phone's time zone, so a
  // visitor in Vancouver or Toronto doesn't open on Edmonton. Only the zone's name is read, not the time.
  const ZONE_CITY = { "America/Vancouver": "vancouver", "America/Toronto": "toronto", "America/Montreal": "toronto",
    "America/Nipigon": "toronto", "America/Thunder_Bay": "toronto", "America/Edmonton": "edmonton" };
  function cityFromClock() {
    let zone = "";
    try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* old browser */ }
    const id = ZONE_CITY[zone] || (CITIES.find((c) => c.timezone === zone) || {}).id;
    return cityById(id) ? id : CFG.DEFAULT_CITY;
  }
  function nearestCity(pt) {
    return CITIES.map((c) => ({ city: c, km: km(pt, { lat: c.center[0], lng: c.center[1] }) })).sort((a, b) => a.km - b.km)[0];
  }
  function setCity(id, { locked = state.cityLocked } = {}) {
    if (!cityById(id)) return;
    const changed = id !== state.city;
    state.city = id; state.cityLocked = locked;
    store.set("city", id);
    $("cityName").textContent = city().name;
    document.title = `Foodish — Restaurant deals near you in ${city().name}`;
    $("browseLink").href = city().id === CFG.DEFAULT_CITY ? "deals/" : `${city().id}/deals/`;
    buildCityPanel();
    if (changed) {
      state.data = null; state.byId = new Map(); state.cat = null; state.sel = null; state.selDismissed = false; resetList();
      state.stale = false; state.loadError = null;
      $("updated").textContent = "";
      applyLook();
      load();
    }
  }
  function buildCityPanel() {
    $("cityPanel").innerHTML = CITIES.map((c) => `<button type="button" data-city="${esc(c.id)}" aria-pressed="${c.id === state.city}">
      <span class="nm">${esc(c.name)}</span><span class="tz">${esc(c.label.replace(/^Downtown /, "").toUpperCase())}</span></button>`).join("");
  }

  // ---------- location ----------
  // The location note lasts until the next locate or a precise fix; a fallback without a note clears it,
  // so a note never names a city that is no longer shown.
  function setLocation(loc, coords, note) {
    state.loc = loc;
    state.locNote = loc === LOC.LOCATING || loc === LOC.PRECISE ? null : note || null;
    if (loc === LOC.PRECISE) {
      state.me = { lat: coords.lat, lng: coords.lng, label: "Near you" };
      store.set("lastLoc", { lat: coords.lat, lng: coords.lng });
      reconcilePush(); // the daily alert follows the visitor: signed up downtown, really 10 km away
    } else if (loc === LOC.LAST_KNOWN) state.me = { ...coords, label: "Your last spot" };
    else if (loc === LOC.DEFAULT || loc === LOC.AWAY) state.me = { ...cityCentre(), label: city().label };
    $("locText").textContent = loc === LOC.LOCATING ? "Finding you…" : state.me.label;
    $("locBtn").title = loc === LOC.PRECISE ? "Showing deals near you" : note || "Tap to use my location";
    $("locBtn").setAttribute("aria-label", loc === LOC.PRECISE ? "Near you. Tap to update your location" : `${state.me ? state.me.label : ""}. ${note || "Tap to use my location"}`);
    renderStatus();
    if (loc !== LOC.LOCATING) render();
  }
  function applyPosition(coords) {
    state.gps = coords;
    const near = nearestCity(coords);
    if (near.km <= NEAR_KM && near.city.id !== state.city && !state.cityLocked) setCity(near.city.id);
    if (km(coords, cityCentre()) <= NEAR_KM) setLocation(LOC.PRECISE, coords);
    else setLocation(LOC.AWAY, null, near.km > NEAR_KM ? `Foodish isn't in your area yet, so this is ${city().label}.` : `Showing ${city().label}.`);
  }
  function locate({ quiet = false } = {}) {
    if (!("geolocation" in navigator)) { setFallbackLocation("Location isn't available on this device."); return; }
    if (state.loc === LOC.LOCATING) return; // already asking
    setLocation(LOC.LOCATING);
    // Some browsers let the "allow location?" question be closed without an answer and then never call back
    // (their timeout only starts once allowed). Fall back after 20 s; a position that arrives later still counts.
    let settled = false;
    const fail = () => { if (settled) return; settled = true; setFallbackLocation(quiet ? null : (place) => `Location is off, so this is ${place}. Tap the place name to try again.`); };
    const timer = setTimeout(fail, 20000);
    navigator.geolocation.getCurrentPosition(
      (p) => { settled = true; clearTimeout(timer); applyPosition({ lat: p.coords.latitude, lng: p.coords.longitude }); },
      () => { clearTimeout(timer); fail(); },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 5 * 60 * 1000 }
    );
  }
  // A note may be a sentence with the place left open: only here is it known which spot is used, and the note
  // must name that one (it used to say "this is Downtown Edmonton" while measuring from the last spot).
  function setFallbackLocation(note) {
    const last = store.get("lastLoc", null);
    const say = (place) => (typeof note === "function" ? note(place) : note);
    if (last && km(last, cityCentre()) <= NEAR_KM) setLocation(LOC.LAST_KNOWN, last, say("your last spot"));
    else setLocation(LOC.DEFAULT, null, say(city().label));
  }
  function relocate() { if (state.gps) applyPosition(state.gps); else setFallbackLocation(); }

  // ---------- look (Daylight / Blue Hour) ----------
  // Decided by the sun in the shown city, unless the visitor picked one in Settings (or ?look= for testing).
  // Applied on load, on city change and when the tab comes back, never while someone is scrolling.
  function sunToday() {
    const c = city(), now = nowLocal();
    return SKY.sunTimes(c.center[0], c.center[1], now.date, (d) => DS.zonedNow(c.timezone, d));
  }
  function wantedLook() {
    if (state.lookForced) return state.lookForced;
    if (state.lookPref === "day" || state.lookPref === "night") return state.lookPref;
    return SKY.lookAt(nowLocal().mins, sunToday());
  }
  function applyLook() {
    const look = wantedLook();
    state.look = look;
    document.documentElement.dataset.look = look;
    if (!state.lookForced && state.lookPref === "auto") store.set("lastLook", look);
    document.querySelector('meta[name="theme-color"]').setAttribute("content", look === "day" ? "#E6E3DA" : "#121A3A");
    document.querySelectorAll("[data-look-pick]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lookPick === state.lookPref)));
    const sun = sunToday();
    if (state.lookPref === "auto" && sun) {
      const now = nowLocal().mins, dusk = sun.set - SKY.DUSK_LEAD_MINS;
      $("lookNote").textContent = look === "day"
        ? `Follows the sky in ${city().name}: Blue Hour starts at ${clockAP(dusk)} today.`
        : now < sun.rise ? `Follows the sky in ${city().name}: Daylight from ${clockAP(sun.rise)}.`
        : `Follows the sky in ${city().name}: Daylight again from about ${clockAP(sun.rise)} tomorrow.`;
    } else $("lookNote").textContent = state.lookPref === "auto" ? "" : "Fixed on this device. Pick Auto to follow the sky.";
    if (state.map) state.mapKey = ""; // re-style markers
  }

  // ---------- data ----------
  function setLoad(next, detail) {
    state.load = next;
    if (next === LOAD.LOADING && !state.data) $("count").textContent = "–";
    if (next === LOAD.ERROR) state.loadError = detail;
    if (next === LOAD.READY) {
      state.loadError = null; state.stale = false;
      const g = state.data.generated_at ? new Date(state.data.generated_at) : null;
      if (g && !isNaN(g)) noteAge(g);
    }
    renderStatus();
    if (next === LOAD.READY || !state.data) render(); // nothing to show yet: clear the last city's deals
  }
  // How old the deals on screen are: the footer line, and the "over a day ago" flag for the status line.
  function noteAge(g) {
    const ageH = (Date.now() - g.getTime()) / 36e5;
    const when = g.toLocaleString("en-CA", { timeZone: DS.zoneFor(city().timezone, g), dateStyle: "medium", timeStyle: "short" });
    const text = ageH > STALE_AFTER_H ? `Deals last checked ${when.replace(/\.$/, "")}, over a day ago, so some may have changed.` : `Last updated ${when.replace(/\.$/, "")}.`;
    if ($("updated").textContent !== text) $("updated").textContent = text;
    state.stale = ageH > STALE_AFTER_H;
  }
  // A tab left open and in view: once the deals are old, say so and ask for newer ones (at most once an hour).
  function keepFresh() {
    const g = state.data && state.data.generated_at ? new Date(state.data.generated_at) : null;
    if (!g || isNaN(g)) return;
    const wasStale = state.stale;
    noteAge(g);
    if (state.stale !== wasStale) renderStatus();
    if (Date.now() - g.getTime() > REFRESH_AFTER_H * 36e5 && Date.now() - state.loadAt > REFRESH_EVERY_MS) load();
  }
  // The status line under the count has one writer. Which message wins is decided in app-state.js.
  let statusKey = "";
  function renderStatus() {
    const s = AS.statusLine({ load: state.load, hasData: !!state.data, errorDetail: state.loadError, stale: state.stale, locNote: state.locNote });
    const key = `${s.kind}|${s.text}`;
    if (key === statusKey) return; // unchanged: don't make screen readers repeat it
    statusKey = key;
    const el = $("status");
    el.textContent = s.text;
    if (s.retry) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "link-btn"; b.id = "retryLoad"; b.textContent = "Try again";
      b.onclick = () => load();
      el.append(" ", b);
    }
  }
  // A reason we wrote ourselves, safe to show a visitor. Anything else (the browser's own error text, such as
  // "Unexpected token '<'" when a Wi-Fi sign-in page answers instead of the deals) is shown as "network error".
  const sayable = (text) => Object.assign(new Error(text), { sayable: true });
  async function fetchDeals(url, signal) {
    const res = await fetch(url, signal ? { cache: "no-cache", signal } : { cache: "no-cache" });
    if (res.status === 404) throw sayable(`${city().name} deals aren't ready yet`);
    if (!res.ok) throw sayable(`error ${res.status}`);
    let raw;
    try { raw = await res.json(); } catch { throw sayable("unexpected reply"); }
    const usable = AS.usableData(raw); // records the app can't draw are left out; the rest are shown
    if (!usable) throw sayable("unexpected file");
    if (usable.dropped) console.warn(`Foodish: left out ${usable.dropped} record(s) of the deals file that couldn't be read`);
    return usable.data;
  }
  async function load() {
    if (state.load === LOAD.LOADING && state.data) return;
    const forCity = state.city, seq = ++state.loadSeq;
    const stillWanted = () => seq === state.loadSeq && forCity === state.city; // a newer load or another city wins
    state.loadAt = Date.now();
    setLoad(LOAD.LOADING);
    // A connection that stalls never answers and never fails by itself: after 20 s, stop waiting and say so,
    // so there is a Try again and later refreshes aren't refused while this one hangs.
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    let timer, data;
    const tooSlow = new Promise((_, reject) => { timer = setTimeout(() => { reject(sayable("it took too long")); if (ctl) ctl.abort(); }, LOAD_TIMEOUT_MS); });
    try {
      data = await Promise.race([fetchDeals(city().dataUrl, ctl && ctl.signal), tooSlow]);
    } catch (e) {
      if (!stillWanted()) return;
      setLoad(LOAD.ERROR, navigator.onLine === false ? "you're offline" : e && e.sayable ? e.message : "network error");
      return;
    } finally { clearTimeout(timer); }
    if (!stillWanted()) return;
    const before = { data: state.data, byId: state.byId };
    state.data = data;
    state.byId = new Map(data.restaurants.map((r) => [r.id, r]));
    try { setLoad(LOAD.READY); } catch (e) {
      // The file passed the checks but something in it still couldn't be drawn. Never leave a blank page with
      // no message: go back to what was showing (or to "couldn't load", with Try again).
      console.error(e);
      state.data = before.data; state.byId = before.byId;
      setLoad(LOAD.ERROR, "unexpected file");
      if (state.data) render();
    }
  }

  // ---------- compute ----------
  // Deals that have ended today are left out on purpose: a visitor can't do anything with them.
  const RANK = { [ST.ON_NOW]: 0, [ST.LATER]: 1, [ST.ALL_DAY]: 2, [ST.SCHEDULED]: 1 };
  const inCat = (it) => !state.cat || (it.d.categories || []).includes(state.cat);
  // Every deal relevant to the chosen day within the radius (category not applied: the street and the
  // category counts need all of them). Search and the chains switch apply everywhere.
  function results() {
    if (!state.data || !state.me) return [];
    const now = nowLocal();
    // another day's tab is checked against that day's date, so a deal ending Nov 14 isn't on Tuesday the 17th
    const at = state.day == null ? now : { date: isoForDay(state.day), day: state.day, mins: null };
    const q = state.q.trim().toLowerCase();
    const out = [];
    for (const d of state.data.deals) {
      const status = DS.dealState(d, at);
      if (!(status in RANK)) continue;
      const branches = (d.restaurant_ids || []).map((id) => state.byId.get(id)).filter(Boolean)
        .map((r) => ({ r, dist: km(state.me, r) })).filter((x) => x.dist <= state.radius).sort((a, b) => a.dist - b.dist);
      if (!branches.length) continue;
      if (!state.chains && branches.every((b) => isChain(b.r.name))) continue;
      if (q && !matchesSearch(d, branches.map((b) => b.r.name), q)) continue;
      out.push({ d, status, nearest: branches[0], branches });
    }
    out.sort((a, b) => RANK[a.status] - RANK[b.status] || a.nearest.dist - b.nearest.dist);
    return out;
  }
  // The search test: the lowercased query appears in the deal's title, description, categories or place names.
  // Apostrophes are ignored on both sides: iPhones type the curly one, most names are stored with the straight
  // one and a few with the curly, so "domino’s", "domino's" and "dominos" must all find Domino's.
  function matchesSearch(d, names, q) {
    const plain = (t) => t.replace(/['’‘]/g, "");
    return plain(`${d.title} ${d.description || ""} ${(d.categories || []).join(" ")} ${names.join(" ")}`.toLowerCase()).includes(plain(q));
  }
  // Group deals by the place they're nearest at.
  function byPlace(items) {
    const m = new Map();
    for (const it of items) {
      const r = it.nearest.r;
      if (!m.has(r.id)) m.set(r.id, { r, dist: it.nearest.dist, items: [] });
      m.get(r.id).items.push(it);
    }
    return [...m.values()].sort((a, b) => a.dist - b.dist);
  }
  // Deals that aren't on the chosen day, by the soonest day they run (for "coming up this week").
  function comingUp(limit = 6) {
    if (!state.data || !state.me) return [];
    const now = nowLocal(), base = state.day == null ? now.day : state.day;
    const baseDate = state.day == null ? now.date : isoForDay(state.day);
    const q = state.q.trim().toLowerCase();
    const seen = new Map(), hits = [];
    for (const d of state.data.deals) {
      if (state.cat && !(d.categories || []).includes(state.cat)) continue;
      const branches = (d.restaurant_ids || []).map((id) => state.byId.get(id)).filter(Boolean)
        .map((x) => ({ r: x, dist: km(state.me, x) })).filter((x) => x.dist <= state.radius).sort((a, b) => a.dist - b.dist);
      const r = branches[0];
      if (!r || (!state.chains && isChain(r.r.name))) continue;
      if (q && !matchesSearch(d, branches.map((b) => b.r.name), q)) continue;
      for (let i = 1; i < 7; i++) {
        const day = (base + i) % 7;
        const st = DS.dealState(d, { date: addDays(baseDate, i), day, mins: null });
        if (st === ST.SCHEDULED || st === ST.ALL_DAY) {
          const n = seen.get(r.r.id) || 0;
          if (n < 2) { hits.push({ i, day, d, r: r.r, dist: r.dist }); seen.set(r.r.id, n + 1); }
          break;
        }
      }
    }
    return hits.sort((a, b) => a.i - b.i || a.dist - b.dist).slice(0, limit);
  }

  // ---------- render ----------
  function render() {
    // A chosen day that has become today (the app was left open past midnight, or the city's clock differs)
    // is the live today view again. Not a back-button step: the address is just updated.
    const day = AS.normalizeDay(state.day, nowLocal().day);
    if (day !== state.day) { state.day = day; if (state.histStep != null) state.histStep = AS.historyStep(state); }
    buildDays();
    writeLinkFilters();
    renderRadius();
    if (!state.data || !state.me) { renderHeroEmpty(); return; }
    const all = results();
    const today = state.day == null;
    const now = nowLocal();
    renderHero(all, today, now);
    renderCats(all, today);
    if (today) renderToday(all, now); else renderOtherDay(all);
    renderTimetable(all, today, now);
    if (state.map || state.view === "map" || isDesktop()) renderMap(all, today, now);
    syncAlertsUI();
  }
  const isDesktop = () => matchMedia("(min-width: 1024px)").matches;

  // Nothing to show yet (loading, failed, or no location): never leave another city's deals on screen.
  function renderHeroEmpty() {
    $("kickerTime").textContent = `${DAY_LONG[nowLocal().day]} · ${clockAP(nowLocal().mins)}`;
    if (!state.data) {
      $("count").textContent = "–";
      for (const id of ["listTop", "listBottom", "street", "streetKm", "cats", "timetable", "subline"]) $(id).innerHTML = "";
      $("sheet").hidden = true;
      if (state.layer) state.layer.clearLayers();
    }
  }
  function renderRadius() {
    $("radiusBtn").textContent = radiusText(state.radius);
    $("radiusSel").innerHTML = RADII.map((r) => `<option value="${r}"${r === state.radius ? " selected" : ""}>${r >= 999 ? "All" : `${r} km`}</option>`).join("");
    $("radiusGroup").innerHTML = RADII.map((r) => `<button type="button" data-radius="${r}" aria-pressed="${r === state.radius}">${r >= 999 ? "ALL" : r === RADII[0] ? r + " KM" : r}</button>`).join("");
  }

  function renderHero(all, today, now) {
    const sel = all.filter(inCat);
    let n, word;
    if (today) {
      n = sel.filter((i) => i.status === ST.ON_NOW).length;
      word = n === 1 ? "deal on now" : "deals on now";
      $("kickerTime").textContent = `${DAY_LONG[now.day]} · ${clockAP(now.mins)}`;
    } else {
      n = sel.length;
      word = `${n === 1 ? "deal" : "deals"} on ${DAY_LONG[state.day]}`;
      $("kickerTime").textContent = `${DAY_LONG[state.day]} ${dateForDay(state.day).getUTCDate()}`;
    }
    $("count").textContent = String(n);
    $("countWord").textContent = word;
    // the street: 8 nearby places, those with something on now (then later today) first, drawn nearest first
    const score = (p) => (p.items.some((i) => inCat(i) && (!today || i.status === ST.ON_NOW)) ? 0 : p.items.some((i) => inCat(i) && i.status === ST.LATER) ? 1 : 2);
    const places = byPlace(all).sort((a, b) => score(a) - score(b) || a.dist - b.dist).slice(0, 8).sort((a, b) => a.dist - b.dist);
    const f = 0.6;  // the phone's street sits beside the count (styles.css "phone first screen"), so it's 60% height
    $("street").innerHTML = places.map((p, i) => {
      const its = p.items.slice().sort((a, b) => RANK[a.status] - RANK[b.status]).slice(0, 12);
      const rows = Math.ceil(its.length / 2);
      const h = Math.round(f * Math.min(150, Math.max(70, 54 + its.length * 16, 9 + rows * 22 + 6)));
      const slots = Math.max(2, Math.floor((h - 9 * f) / (22 * f)) * 2);
      let lit = 0;
      const wins = [];
      for (let k = 0; k < slots; k++) {
        const it = its[k];
        let cls = "";
        if (it && inCat(it)) {
          if (!today || it.status === ST.ON_NOW) { cls = "lit"; lit++; }
          else if (it.status === ST.LATER) cls = "w-later";
        }
        wins.push(`<span class="win ${cls}"${cls === "lit" ? ` style="animation-delay:${(0.15 + i * 0.12 + lit * 0.06).toFixed(2)}s"` : ""}></span>`);
      }
      const label = `${p.r.name}, ${kmShort(p.dist)} km: ${lit ? `${lit} ${lit === 1 ? "deal" : "deals"} ${today ? "on now" : ""}` : today ? "nothing on right now" : "no matching deals"}`;
      return `<a class="bldg" href="#p-${esc(p.r.id)}" style="height:${h}px" aria-label="${esc(label)}">${wins.join("")}</a>`;
    }).join("");
    $("streetKm").innerHTML = places.map((p) => `<span>${kmShort(p.dist)}</span>`).join("");
    // the sun over the street (Daylight only)
    const sun = sunToday();
    if (sun) {
      const f = Math.min(1, Math.max(0, (now.mins - sun.rise) / (sun.set - sun.rise)));
      const x = 6 + f * 346, y = (1 - f) ** 2 * 66 + 2 * (1 - f) * f * -40 + f ** 2 * 66;
      $("sun").style.left = `${(x / 358) * 100}%`; $("sun").style.top = `${Math.max(0, y - 15)}px`;
    }
    // one plain line
    const placesCount = byPlace(all).length;
    if (today) {
      const later = all.filter((i) => i.status === ST.LATER);
      const first = later.reduce((m, i) => Math.min(m, DS.startOf(i.d) ?? 1e9), 1e9);
      $("subline").textContent = all.length
        ? `${all.length} ${all.length === 1 ? "deal" : "deals"} left today at ${placesCount} ${placesCount === 1 ? "place" : "places"}.` +
          (later.length ? ` ${later.length} more switch on from ${shortAP(first)}.` : "")
        : `Nothing left today within ${radiusText(state.radius)}.`;
    } else {
      $("subline").textContent = `${placesCount} ${placesCount === 1 ? "place has" : "places have"} something on ${DAY_LONG[state.day]}.`;
    }
  }

  function renderCats(all, today) {
    const now = new Map(), total = new Map();
    for (const it of all) for (const c of it.d.categories || []) {
      total.set(c, (total.get(c) || 0) + 1);
      if (!today || it.status === ST.ON_NOW) now.set(c, (now.get(c) || 0) + 1);
    }
    let cats = [...total.keys()].sort((a, b) => (now.get(b) || 0) - (now.get(a) || 0) || total.get(b) - total.get(a)).slice(0, 10);
    if (state.cat && !cats.includes(state.cat)) cats.unshift(state.cat);
    const allN = today ? all.filter((i) => i.status === ST.ON_NOW).length : all.length;
    $("cats").innerHTML = [null, ...cats].map((c, i) => {
      const n = c ? now.get(c) || 0 : allN;
      return `<button type="button" data-cat="${esc(c || "")}" aria-pressed="${state.cat === c}" class="pic${n ? "" : " none"}"><span class="e" aria-hidden="true">${fi(c ? CAT_ICON[c] || "plate" : "all", 26)}</span><span class="w">${esc(c ? c : "All")}</span>${n ? `<sup>${n}</sup>` : ""}</button>`;
    }).join("");
  }

  // ----- today -----
  function renderToday(all, now) {
    const sel = all.filter(inCat);
    const on = sel.filter((i) => i.status === ST.ON_NOW);
    const later = sel.filter((i) => i.status === ST.LATER);
    const allDay = sel.filter((i) => i.status === ST.ALL_DAY);
    let top = "";
    if (!on.length) top += emptyNow(sel, later, allDay);
    if (on.length) top += onNowGroups(on, now);
    if (later.length && !state.onNow) top += laterSection(later, now);
    // ?now=1 hides later and all-day deals; say so, and offer the way out.
    if (state.onNow) top += `<button type="button" class="show-all" data-shownow>Showing only what's on now. Show everything</button>`;
    $("listTop").innerHTML = top;
    let bottom = "";
    if (allDay.length && !state.onNow) bottom += allDaySection(allDay);
    if (!sel.length) bottom += comingUpSection();
    $("listBottom").innerHTML = bottom;
  }
  function emptyNow(sel, later, allDay) {
    const what = state.cat ? `${esc(state.cat)} deals` : "deals";
    const big = sel.length ? `No ${what} on right now within ${esc(radiusText(state.radius))}.` : `Nothing left today within ${esc(radiusText(state.radius))}.`;
    const hint = state.onNow && (later.length || allDay.length) ? "Tap Show everything below to see what's on later today."
      : later.length ? "See what switches on later, below." : allDay.length ? "The all-day deals below run whenever the restaurant is open." : "Try a wider distance, another day, or clear the search.";
    return `<div class="empty${later.length ? " has-later" : ""}"><p class="big">${big}</p><p>${hint}</p></div>`;
  }

  function onNowGroups(on, now) {
    const places = byPlace(on).map((p) => {
      const ends = p.items.map((i) => endsAt(i.d, now));
      const end = ends.every((e) => e == null) ? null : Math.min(...ends.filter((e) => e != null));
      return { ...p, end, left: end == null ? null : end - now.mins };
    });
    places.sort((a, b) => (a.end ?? 1e9) - (b.end ?? 1e9) || a.dist - b.dist);
    const groups = [];
    for (const p of places) {
      const key = p.end == null ? "close" : String(p.end);
      let g = groups[groups.length - 1];
      if (!g || g.key !== key) { g = { key, end: p.end, left: p.left, places: [] }; groups.push(g); }
      g.places.push(p);
    }
    let html = "", shown = 0;
    const cap = state.nowAll ? Infinity : 12;
    for (const g of groups) {
      if (shown >= cap) break;
      const title = g.end == null ? "Until close" : g.end % 1440 === 0 ? "Until midnight" : `Until ${clock(g.end)} ${ampm(g.end)}`;
      const meta = (g.left != null ? leftText(g.left) + " · " : "") + `${g.places.length} ${g.places.length === 1 ? "place" : "places"}`;
      const hot = g.left != null && g.left < 45;
      let blocks = "";
      for (let i = 0; i < g.places.length && shown < cap; i++) {
        const p = g.places[i];
        shown++;
        blocks += placeRow(p);
      }
      html += `<section class="group" aria-label="${esc(title)}"><div class="ghead"><h2>${esc(title)}</h2><span class="meta${hot ? " hot" : ""}">${esc(meta)}</span></div><div class="rows">${blocks}</div></section>`;
    }
    if (places.length > shown) html += `<button type="button" class="show-more" data-nowall>Show ${places.length - shown} more ${places.length - shown === 1 ? "place" : "places"} on now</button>`;
    return html;
  }
  // Pick a treatment from the shape of the place's deals; never the same one twice in a row.
  // "Something wrong?" link for a place: an email to Foodish with the listing filled in.
  const CONTACT = CFG.CONTACT_EMAIL || "yates@foodish.ca";
  function fixLink(r) {
    const subject = `Foodish listing: ${r.name}${r.address ? ` (${r.address})` : ""}`;
    const body = `Restaurant: ${r.name}\nAddress: ${r.address || ""}\nCity: ${city().name}\n\nWhat's wrong (or "please remove us"):\n`;
    return `mailto:${CONTACT}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  }
  function details(p) {
    const id = p.r.id, open = state.open.has(id);
    const more = p.items.length > 1 || p.items.some((i) => i.d.description);
    const srcs = [...new Set(p.items.map((i) => AS.safeUrl(i.d.source_url) || AS.safeUrl(p.r.website)).filter(Boolean))];
    const body = open ? `<div class="more-text">${p.items.map((i) => {
      const bits = [esc(i.d.title) + (i.d.price ? `, ${esc(i.d.price)}` : "") + ".", i.d.description ? esc(i.d.description) : "",
        `${esc(daysText(i.d))}, ${esc(hoursText(i.d))}.`, i.d.dine_in_only ? "Dine-in only." : "", esc(staleNote(i.d))].filter(Boolean).join(" ");
      return `<p>${bits}</p>`;
    }).join("")}${p.items[0].branches.length > 1 ? `<p>Also at ${p.items[0].branches.length - 1} more ${p.items[0].branches.length === 2 ? "location" : "locations"} within ${esc(radiusText(state.radius))}.</p>` : ""}${p.r.address ? `<p>${esc(p.r.address)}</p>` : ""}<p class="fix"><a href="${esc(fixLink(p.r))}">Something wrong, or own this restaurant? Tell us</a></p></div>` : "";
    return `${body}<div class="blk-foot">
      ${more ? `<button type="button" class="ico more${open ? " is-open" : ""}" data-open="${esc(id)}" aria-expanded="${open}" aria-label="${open ? "Less" : "Details"}">${ICON.more}</button>` : "<span></span>"}
      <span class="acts"><button type="button" class="ico" data-mapsel="${esc(id)}" aria-label="Map">${ICON.map}</button>${srcs[0] ? `<a class="ico" href="${esc(srcs[0])}" target="_blank" rel="noopener" aria-label="Website">${ICON.web}</a>` : ""}<a class="ico go" href="${directions(p.r)}" target="_blank" rel="noopener" aria-label="Directions">${ICON.go}</a></span></div>`;
  }
  // Every place on now gets the same plain row, nearest first within each end time: the list is for
  // comparing quickly, not for promoting one restaurant over another.
  function placeRow(p) {
    // One deal per line: picture, price, then what it buys ("$5.50 pints"), so a first-time visitor
    // can tell what's on without opening anything.
    const deals = p.items.slice(0, 3).map((i) => `<span class="dl"><span class="e" aria-hidden="true">${emo(i.d)}</span>${i.d.price ? `<b>${esc(i.d.price)}</b> ` : ""}${esc(forWhat(i.d))}</span>`).join("")
      + (p.items.length > 3 ? `<span class="dl more-n">+${p.items.length - 3} more</span>` : "");
    return `<article class="nrow" id="p-${esc(p.r.id)}"><div class="nrow-main"><div class="txt"><h3 class="nm">${esc(p.r.name)}</h3>
      <p class="deals" data-open="${esc(p.r.id)}">${deals}</p></div><span class="km">${ICON.pin}${esc(kmShort(p.dist))} km</span></div>${details(p)}</article>`;
  }

  function laterSection(later, now) {
    const groups = new Map();
    for (const it of later) {
      const s = DS.startOf(it.d);
      if (!groups.has(s)) groups.set(s, []);
      groups.get(s).push(it);
    }
    const starts = [...groups.keys()].sort((a, b) => a - b);
    const lo = state.look === "day" ? 600 : 960;
    let from = Math.min(lo, Math.floor(now.mins / 60) * 60), to = from + (state.look === "day" ? 720 : 480);
    if (now.mins >= to) { from = Math.floor(now.mins / 60) * 60 - 60; to = from + 480; }
    const span = to - from, pos = (m) => Math.min(100, Math.max(0, ((m - from) / span) * 100));
    const railItems = byPlace(later).slice(0, 8);
    const bars = railItems.map((p, k) => {
      const s = Math.min(...p.items.map((i) => DS.startOf(i.d)));
      const ends = p.items.map((i) => { const st = DS.startOf(i.d), e = DS.toMins(i.d.end); return e == null ? to : e <= st ? e + 1440 : e; });
      const e = Math.max(...ends);
      return `<span class="r" style="left:${pos(s)}%;width:${Math.max(1, pos(e) - pos(s))}%;top:${4 + k * 18}px"></span>`;
    }).join("");
    const ticks = [];
    for (let t = from; t <= to; t += 120) ticks.push(`<span style="left:${pos(t)}%">${t === from || t === to ? shortAP(t).toUpperCase() : clock(t).replace(":00", "")}</span>`);
    const first = starts[0], inMins = first - now.mins;
    const rows = (its) => byPlace(its).map((p) => {
      const d = p.items[0].d;
      const sub = [p.items.map((i) => i.d.price ? `${i.d.price} ${what(i.d)}` : i.d.title).slice(0, 2).join(", "), hoursText(d), kmShort(p.dist) + " km", d.dine_in_only ? "dine-in" : ""].filter(Boolean).join(" · ");
      return { p, sub };
    });
    const hero = rows(groups.get(first)).map(({ p, sub }) => `<div class="lrow" id="p-${esc(p.r.id)}"><div class="txt"><p class="nm">${esc(p.r.name)}</p><p class="sub">${esc(sub)}</p></div>
      <button type="button" class="outline-btn" data-cal="${esc(p.items[0].d.id)}" data-place="${esc(p.r.id)}"><svg width="15" height="15" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16v14H4zM4 10h16M8 3v4M16 3v4"/></svg>Add to calendar</button></div>`).join("");
    const cap = state.laterAll ? Infinity : 5;
    const rest = starts.slice(1, cap).map((s) => `<div class="start-group"><span class="outline-num" aria-hidden="true">${clock(s)}</span><div class="places">
      <span class="when">${clock(s)} ${ampm(s).toUpperCase()} · IN ${leftText(s - now.mins)}</span>
      ${rows(groups.get(s)).slice(0, cap).map(({ p, sub }) => `<div class="place" id="p-${esc(p.r.id)}"><p class="nm">${esc(p.r.name)}</p><p class="sub">${esc(sub)}</p><button type="button" class="cal" data-cal="${esc(p.items[0].d.id)}" data-place="${esc(p.r.id)}">Add to calendar</button></div>`).join("")}
      </div></div>`).join("");
    const hidden = starts.slice(1, 5).reduce((n, s) => n + Math.max(0, rows(groups.get(s)).length - 5), 0);
    const more = !state.laterAll && (starts.length > 5 || hidden)
      ? `<button type="button" class="show-all" data-laterall>Show everything later today${starts.length > 5 ? ` (${starts.length - 5} more start times)` : ""}</button>` : "";
    return `<section class="later" aria-label="Later today"><p class="eyebrow">${now.mins < 720 ? "LATER TODAY" : state.look === "day" ? "SWITCHING ON LATER" : "LATER TONIGHT"}</p>
      <div class="later-hero"><p class="outline-num${clock(first).length > 4 ? " long" : ""}"><span class="t">${clock(first)}</span><span class="ap">${ampm(first).toUpperCase()}</span></p><p class="in">switches on<br>in ${leftText(inMins).toLowerCase()}</p></div>
      <div class="rail-wrap" aria-hidden="true"><div class="rail" style="height:${8 + railItems.length * 18}px">${bars}<span class="needle" style="left:${pos(now.mins)}%"></span></div><div class="rail-axis">${ticks.join("")}</div></div>
      <div>${hero}</div>${rest}${more}</section>`;
  }

  function allDayRows(items) {
    return byPlace(items).flatMap((p) => p.items.map((i) => ({ i, p })))
      .sort((a, b) => a.p.dist - b.p.dist)
      .map(({ i, p }) => {
        const f = figure(i.d);
        const where = p.r.name + (i.branches.length > 1 ? ` · ${i.branches.length} nearby` : "") + (i.d.dine_in_only ? " · dine-in" : "");
        return `<div class="arow" id="p-${esc(p.r.id)}"><span class="num${f.word ? " word" : ""}">${esc(f.word && f.text.length > 12 ? "DEAL" : f.text)}</span>
          <span class="txt"><span class="what">${esc(i.d.price ? i.d.title : i.d.title)}${i.d.price_unit ? ` <small>(${esc(i.d.price_unit)})</small>` : ""}</span><span class="where">${esc(where)}</span></span><span class="d">${kmShort(p.dist)}</span></div>`;
      });
  }
  function allDaySection(items) {
    const rows = allDayRows(items);
    const shown = state.allDayAll ? rows : rows.slice(0, 6);
    return `<section class="allday" aria-label="All day"><div class="ghead2"><h2>ALL DAY</h2><span>${rows.length} ${rows.length === 1 ? "deal" : "deals"}, no clock to watch</span></div>
      <div class="rows">${shown.join("")}</div>${rows.length > 6 && !state.allDayAll ? `<button type="button" class="show-all" data-allday>Show all ${rows.length}</button>` : ""}</section>`;
  }
  function comingUpSection() {
    const hits = comingUp();
    if (!hits.length) return "";
    return `<section class="later" aria-label="Coming up this week"><p class="eyebrow">COMING UP THIS WEEK</p><ul class="soon">${hits.map((h) =>
      `<li><button type="button" data-day="${h.day}"><span class="when">${DAY_LONG[h.day].slice(0, 3)}</span><span class="what">${esc(h.d.title)}${h.d.price ? " · " + esc(h.d.price) : ""}<small>${esc(h.r.name)} · ${kmShort(h.dist)} km</small></span></button></li>`).join("")}</ul></section>`;
  }

  // ----- another day: a schedule, not countdowns -----
  function renderOtherDay(all) {
    const sel = all.filter(inCat);
    const timed = sel.filter((i) => i.status === ST.SCHEDULED).sort((a, b) => (DS.startOf(a.d) ?? -1) - (DS.startOf(b.d) ?? -1) || a.nearest.dist - b.nearest.dist);
    const untimed = sel.filter((i) => i.status === ST.ALL_DAY);
    const row = (i) => {
      const s = DS.toMins(i.d.start), e = DS.toMins(i.d.end);
      const t = s != null ? shortAP(s).toUpperCase() : e != null ? "TILL " + shortAP(e).toUpperCase() : "";
      return `<div class="srow" id="p-${esc(i.nearest.r.id)}"><span class="t">${esc(t)}</span><div class="txt"><p class="nm">${esc(i.nearest.r.name)}</p><p class="sub">${esc(i.d.title)} · ${esc(hoursText(i.d))} · ${kmShort(i.nearest.dist)} km${i.d.dine_in_only ? " · dine-in" : ""}</p></div>${i.d.price ? `<span class="p">${esc(i.d.price)}</span>` : ""}</div>`;
    };
    const part = (title, its) => {
      if (!its.length) return "";
      const key = `${state.day}|${title}`, all = state.schedAll.has(key);
      const more = its.length > 40 && !all ? `<button type="button" class="show-all" data-schedall="${esc(key)}">Show all ${its.length}</button>` : "";
      return `<section class="group"><div class="ghead"><h2>${title}</h2><span class="meta">${its.length} ${its.length === 1 ? "deal" : "deals"}</span></div><div class="sched">${(all ? its : its.slice(0, 40)).map(row).join("")}</div>${more}</section>`;
    };
    const aft = timed.filter((i) => (DS.startOf(i.d) ?? 0) < 17 * 60), eve = timed.filter((i) => (DS.startOf(i.d) ?? 0) >= 17 * 60);
    $("listTop").innerHTML = (sel.length ? "" : `<div class="empty"><p class="big">Nothing posted for ${DAY_LONG[state.day]} within ${esc(radiusText(state.radius))}.</p><p>Try a wider distance or another day.</p></div>`)
      + part("Daytime", aft) + part("Evening", eve);
    $("listBottom").innerHTML = (untimed.length ? allDaySection(untimed) : "") + (sel.length ? "" : comingUpSection());
  }

  // ----- desktop: the evening (or day) as a timetable -----
  function renderTimetable(all, today, now) {
    const el = $("timetable");
    if (!isDesktop()) { el.innerHTML = ""; return; }
    const sel = all.filter(inCat).filter((i) => today ? i.status === ST.ON_NOW || i.status === ST.LATER : i.status === ST.SCHEDULED);
    const day = state.look === "day";
    let from = day ? 600 : 960, to = day ? 1320 : 1440;
    if (today && now.mins < from) {
      // Early morning: start the window now if something is on, else at the first deal that starts later
      // (after midnight the next deals are usually lunch, so "now + 8 h" would squash them into slivers).
      const starts = sel.filter((i) => i.status === ST.LATER).map((i) => DS.startOf(i.d)).filter((s) => s != null);
      const anchor = sel.some((i) => i.status === ST.ON_NOW) || !starts.length ? now.mins : Math.min(...starts);
      from = Math.floor(anchor / 60) * 60; to = from + (day ? 720 : 480);
    }
    if (today && now.mins > to) { from = Math.floor(now.mins / 60) * 60 - 120; to = from + 480; }
    const span = to - from, pos = (m) => Math.min(100, Math.max(0, ((m - from) / span) * 100));
    // Where a deal's bar starts and ends, in minutes on the shown day's clock (the end may pass 1440).
    const barOf = (i) => {
      const s0 = DS.startOf(i.d) ?? 0, e0 = DS.toMins(i.d.end);
      // Still on from last night (10 pm to 2 am, and it's 1:30 am): it began yesterday, so the bar runs from the
      // left edge to 2 am, the way endsAt() reads it. On today's clock it would sit a whole day to the right.
      const tail = today && i.status === ST.ON_NOW && e0 != null && e0 <= s0 && now.mins < e0;
      return { s: tail ? s0 - 1440 : s0, e: e0 == null ? to : e0 <= s0 && !tail ? e0 + 1440 : e0, open: e0 == null };
    };
    // Another day keeps the fixed window (4 pm to midnight in Blue Hour), so deals wholly outside it are left out:
    // breakfast and lunch start earliest, and used to fill the ten rows with empty slivers. The list has them all.
    const inWindow = (i) => { const b = barOf(i); return b.s < to && b.e > from; };
    const places = byPlace(today ? sel : sel.filter(inWindow)).map((p) => {
      const on = p.items.some((i) => i.status === ST.ON_NOW);
      const s = Math.min(...p.items.map((i) => DS.startOf(i.d) ?? from));
      return { ...p, on, s };
    }).sort((a, b) => (b.on - a.on) || a.s - b.s || a.dist - b.dist).slice(0, 10);
    if (!places.length) { el.innerHTML = `<p class="tt-empty">${today ? "Nothing on now or later today" : `Nothing timed between ${shortAP(from)} and ${shortAP(to)} on this day`} within ${esc(radiusText(state.radius))}.</p>`; return; }
    let k = 0;
    const rows = places.map((p) => {
      const spans = new Map();
      for (const i of p.items) {
        const { s, e, open } = barOf(i);
        const key = s + "-" + e;
        if (!spans.has(key)) spans.set(key, { s, e, items: [], open, on: i.status === ST.ON_NOW });
        spans.get(key).items.push(i);
      }
      const bars = [...spans.values()].map((b, idx, arr) => {
        const prices = b.items.map((i) => priceValue(i.d.price)).filter((x) => x != null);
        const label = b.items.length > 1
          ? (prices.length > 1 ? `${b.items.find((i) => priceValue(i.d.price) === Math.min(...prices)).d.price} to ${b.items.find((i) => priceValue(i.d.price) === Math.max(...prices)).d.price} · ` : "") + `${b.items.length} deals`
          : b.items[0].d.price ? `${b.items[0].d.price} ${what(b.items[0].d)}` : b.items[0].d.title;
        const h = arr.length > 1 ? 12 : 24, top = arr.length > 1 ? 2 + idx * 14 : 3;
        const left = Math.max(1, (b.e - b.s) / 60 > 0 ? 0 : 0);
        const cls = !b.on ? " is-later" : (b.e - now.mins > 60 ? " glow" : "");
        return `<span class="tt-bar${cls}" style="left:${pos(b.s)}%;width:${Math.max(left, pos(b.e) - pos(b.s))}%;top:${top}px;height:${h}px;${arr.length > 1 ? "font-size:11px;" : ""}animation-delay:${(0.15 + k++ * 0.06).toFixed(2)}s">${esc(label)}${b.open ? " →" : ""}</span>`;
      }).join("");
      // A row is 30 px high, which holds two bars. A place with three or more deal times gets the height its bars
      // need, or the extra bars hang over the next place's row and look like that place's deals.
      const tall = spans.size > 2 ? ` style="height:${4 + spans.size * 14}px"` : "";
      return `<div class="tt-row${p.on ? "" : " is-later"}"${tall}><span class="nm">${esc(p.r.name)}</span><div class="tt-track"${tall}>${bars}</div></div>`;
    }).join("");
    const ticks = [];
    for (let t = from; t <= to; t += 120) ticks.push(`<span style="left:${pos(t)}%">${t === from || t === to ? shortAP(t).toUpperCase() : clock(t).replace(":00", "")}</span>`);
    const sun = sunToday();
    const sunset = today && sun && sun.set > from && sun.set < to ? `<div class="sunset" style="left:${pos(sun.set)}%"></div><span class="sunset-flag" style="left:calc(${pos(sun.set)}% + 6px)">SUNSET ${clock(sun.set)}</span>` : "";
    // The NOW label sits just to the right of its line. Near the right-hand end of the track there is no room for it there
    // (on a laptop "11:55 NOW" ran past the edge of the window and lost its last word), so it sits on the left instead.
    // The SUNSET label always stays on the right: on the left it would be printed over the NOW label on summer evenings.
    // In the last couple of hours before sunset the two lines are close, and "4:30 NOW" on the right of its line was
    // printed on top of "SUNSET 5:17", so then too the NOW label sits on the left. "Close" is 17% of the track: the
    // label is 63 px wide and the narrowest track a computer gets is about 390 px (a window near 1085 px wide), which is 16%.
    // Only in the Daylight look: in Blue Hour the SUNSET label is hidden, so there is nothing to keep clear of.
    const toSunset = day && sunset ?pos(sun.set) - pos(now.mins) : -1;
    const nowAt = pos(now.mins) > 85 || (toSunset >= 0 && toSunset < 17) ? `right:calc(${100 - pos(now.mins)}% + 6px)` : `left:calc(${pos(now.mins)}% + 6px)`;
    const needle = today && now.mins >= from ? `<div class="needle" style="left:${pos(now.mins)}%"></div><span class="flag" style="${nowAt}">${clock(now.mins)} NOW</span>` : "";
    el.innerHTML = `<div class="tt-rows" role="img" aria-label="Timetable of ${places.length} places from ${shortAP(from)} to ${shortAP(to)}">${rows}<div class="tt-marks" aria-hidden="true">${needle}${sunset}</div></div><div class="tt-axis" aria-hidden="true">${ticks.join("")}</div>`;
  }

  // ---------- days ----------
  function dateForDay(d) {
    const now = nowLocal();
    const base = new Date(now.date + "T12:00:00Z");
    return new Date(base.getTime() + (((d - now.day) + 7) % 7) * 864e5);
  }
  const addDays = (iso, n) => new Date(Date.parse(iso + "T12:00:00Z") + n * 864e5).toISOString().slice(0, 10);
  const isoForDay = (d) => dateForDay(d).toISOString().slice(0, 10); // "2026-11-17" for the coming Tuesday
  function buildDays() {
    const { day: today } = nowLocal();
    const html = [];
    for (let i = 0; i < 7; i++) {
      const d = (today + i) % 7, sel = state.day == null ? i === 0 : state.day === d;
      const dt = dateForDay(d);
      html.push(`<button type="button" data-day="${d}" aria-pressed="${sel}" aria-label="${i === 0 ? "Today, " : i === 1 ? "Tomorrow, " : ""}${DAY_LONG[d]} ${dt.getUTCDate()}"><span class="l">${DAY_LONG[d][0]}</span><span class="n">${dt.getUTCDate()}</span></button>`);
    }
    $("days").innerHTML = html.join("");
    $("daysDesk").innerHTML = html.join("");
  }

  // ---------- map ----------
  // The map library (Leaflet, in vendor/) is only fetched when a map is first shown, so a slow
  // connection can never hold up the deals list.
  let leaflet = null;
  function loadLeaflet() {
    if (leaflet) return leaflet;
    leaflet = new Promise((resolve, reject) => {
      const css = document.createElement("link");
      css.rel = "stylesheet"; css.href = "vendor/leaflet/leaflet.css";
      document.head.insertBefore(css, document.querySelector('link[href="styles.css"]')); // ours still win
      const js = document.createElement("script");
      js.src = "vendor/leaflet/leaflet.js"; js.async = true;
      js.onload = () => resolve(); js.onerror = () => { leaflet = null; reject(new Error("map library didn't load")); };
      document.head.appendChild(js);
    });
    return leaflet;
  }
  function renderMap(all, today, now) {
    if (!window.L) {
      loadLeaflet().then(render, () => { $("map").innerHTML = '<p class="map-note">The map couldn\'t load. Check your connection and reload.</p>'; });
      return;
    }
    if (!state.me) return;
    if (!state.map) {
      const note = $("map").querySelector(".map-note"); if (note) note.remove(); // an earlier "couldn't load"
      state.map = L.map("map", { zoomControl: true, attributionControl: true }).setView([state.me.lat, state.me.lng], 14);
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }).addTo(state.map);
      state.layer = L.layerGroup().addTo(state.map);
      state.map.on("click", () => { if (state.sel) { state.sel = null; state.selDismissed = true; render(); } });
    }
    state.layer.clearLayers();
    if (state.meMarker) state.meMarker.remove();
    state.meMarker = L.marker([state.me.lat, state.me.lng], { icon: L.divIcon({ className: "me-dot", iconSize: [14, 14] }), title: "You", keyboard: false, interactive: false }).addTo(state.map);
    if (state.radius < 999) L.circle([state.me.lat, state.me.lng], { radius: state.radius * 1000, color: state.look === "day" ? "#4B5580" : "#8E9AC9", weight: 1.25, dashArray: "4 6", fill: false, interactive: false }).addTo(state.layer);
    const sel = all.filter(inCat);
    const places = byPlace(sel);
    // Desktop opens the card for the first place on now, unless the visitor closed it.
    if (isDesktop() && !state.sel && !state.selDismissed) {
      const firstOn = places.find((p) => p.items.some((i) => i.status === ST.ON_NOW));
      if (firstOn) state.sel = firstOn.r.id;
    }
    const bounds = [[state.me.lat, state.me.lng]];
    for (const p of places) {
      const onN = p.items.filter((i) => i.status === ST.ON_NOW).length;
      const later = p.items.filter((i) => i.status === ST.LATER);
      const kind = !today ? "now" : onN ? "now" : later.length ? "later" : "all";
      const isSel = state.sel === p.r.id;
      const size = kind === "now" ? (isSel ? 38 : 30) : kind === "later" ? (isSel ? 30 : 24) : 12;
      const glyph = kind === "now" ? String(today ? onN : p.items.length) : kind === "later" ? String(((Math.floor(Math.min(...later.map((i) => DS.startOf(i.d))) / 60) + 11) % 12) + 1) : "";
      const icon = L.divIcon({ className: `mk mk-${kind}${isSel ? " mk-sel" : ""}`, html: glyph, iconSize: [size, size] });
      const label = `${p.r.name}, ${kmShort(p.dist)} km: ${kind === "now" ? `${glyph} ${today ? "on now" : "deals"}` : kind === "later" ? "starts later" : "all-day deals"}`;
      const m = L.marker([p.r.lat, p.r.lng], { icon, title: label, alt: label, keyboard: kind === "now" || kind === "later", zIndexOffset: isSel ? 1000 : kind === "now" ? 500 : kind === "later" ? 200 : 0 }).addTo(state.layer);
      m.on("click", (e) => { L.DomEvent.stopPropagation(e); state.sel = p.r.id; state.selDismissed = false; render(); });
      if (kind === "now" || kind === "later") bounds.push([p.r.lat, p.r.lng]);
    }
    const key = `${state.city}|${state.radius}|${state.me.lat.toFixed(3)},${state.me.lng.toFixed(3)}|${state.cat}|${state.day}`;
    if (key !== state.mapKey) {
      state.mapKey = key;
      if (bounds.length > 1) state.map.fitBounds(bounds, { padding: [40, 40], maxZoom: 15 });
      else state.map.setView([state.me.lat, state.me.lng], 14);
    }
    renderSheet(places, today, now);
    setTimeout(() => state.map && state.map.invalidateSize(), 60);
  }
  function renderSheet(places, today, now) {
    const sheet = $("sheet");
    const p = places.find((x) => x.r.id === state.sel);
    if (!p) { sheet.hidden = true; return; }
    const on = p.items.filter((i) => i.status === ST.ON_NOW);
    const show = (today && on.length ? on : p.items).slice(0, 4);
    const ends = on.map((i) => endsAt(i.d, now)).filter((e) => e != null);
    const left = ends.length ? Math.min(...ends) - now.mins : null;
    const later = today && !on.length && p.items.some((i) => i.status === ST.LATER);
    const meta = `${kmCaps(p.dist)} · ` + (today ? (on.length ? (left == null ? "ON UNTIL CLOSE" : left < 180 ? leftText(left) + " LEFT" : "UNTIL " + shortAP(left + now.mins).toUpperCase()) : later ? "STARTS " + shortAP(Math.min(...p.items.filter((i) => i.status === ST.LATER).map((i) => DS.startOf(i.d)))).toUpperCase() : "ALL DAY") : DAY_LONG[state.day].toUpperCase());
    const src = show.map((i) => AS.safeUrl(i.d.source_url)).find(Boolean) || AS.safeUrl(p.r.website);  // http(s) only
    sheet.className = "sheet" + (later ? " is-later" : left != null && left > 60 ? " glow" : "");
    sheet.innerHTML = `<span class="grab" aria-hidden="true"></span><button type="button" class="close" data-closesheet aria-label="Close"><svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
      <h2>${esc(p.r.name)}</h2><p class="meta">${esc(meta)}</p>
      <div class="lines${show.length > 2 ? " many" : ""}">${show.map((i) => `<p class="line">${fig(i.d)}${under(i.d)}</p>`).join("")}</div>
      <p class="when">${esc(daysText(show[0].d))}, ${esc(hoursText(show[0].d))}${show[0].d.dine_in_only ? ". Dine-in only" : ""}${p.items.length > show.length ? `. ${p.items.length - show.length} more here` : ""}.</p>
      <div class="btns"><a class="solid" href="${directions(p.r)}" target="_blank" rel="noopener">${ICON.go}Directions</a>${src ? `<a class="ghost" href="${esc(src)}" target="_blank" rel="noopener">${ICON.web}Website</a>` : ""}</div>
      <p class="fix"><a href="${esc(fixLink(p.r))}">Something wrong? Tell us</a></p>`;
    sheet.hidden = false;
  }

  // ---------- calendar ----------
  function addToCalendar(dealId, placeId) {
    const d = state.data.deals.find((x) => x.id === dealId), r = state.byId.get(placeId);
    if (!d || !r) return;
    const now = nowLocal(), s = DS.startOf(d), e0 = DS.toMins(d.end);
    const e = e0 == null ? s + 120 : e0 <= s ? e0 + 1440 : e0;
    const off = utcOffsetMins();
    const y = +now.date.slice(0, 4), mo = +now.date.slice(5, 7) - 1, da = +now.date.slice(8, 10);
    const stamp = (mins) => new Date(Date.UTC(y, mo, da, 0, mins - off)).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");
    const text = (t) => String(t || "").replace(/[\\,;]/g, (c) => "\\" + c).replace(/[\r\n]+/g, " ");  // a line break would start a new calendar field
    const ics = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Foodish//EN", "BEGIN:VEVENT", `UID:${d.id}-${now.date}@foodish.ca`, `DTSTAMP:${stamp(now.mins)}`,
      `DTSTART:${stamp(s)}`, `DTEND:${stamp(e)}`, `SUMMARY:${text(`${d.title} at ${r.name}`)}`,
      `DESCRIPTION:${text([d.price, d.description, AS.safeUrl(d.source_url)].filter(Boolean).join(" · "))}`, `LOCATION:${text(r.address || r.name)}`,
      "BEGIN:VALARM", "TRIGGER:-PT15M", "ACTION:DISPLAY", `DESCRIPTION:${text(d.title)}`, "END:VALARM", "END:VEVENT", "END:VCALENDAR"].join("\r\n");
    const url = URL.createObjectURL(new Blob([ics], { type: "text/calendar" }));
    const a = document.createElement("a");
    a.href = url; a.download = `foodish-${d.id}.ics`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  // ---------- alerts ----------
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
  const isStandalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone;
  const pushSupported = "serviceWorker" in navigator && "PushManager" in window && CFG.API_URL && CFG.VAPID_PUBLIC_KEY;
  // Alerts state, derived: "on" only if the visitor asked for alerts AND the browser still allows notifications.
  function alertsState() {
    return AS.alertsState({ wanted: store.get("nearbyWatch", false) || store.get("pushDaily", false),
      permission: "Notification" in window ? Notification.permission : "unsupported" });
  }
  function syncAlertsBadge() {
    const st = alertsState();
    $("alertsDot").hidden = st !== "on";
    $("alertsBtn").setAttribute("aria-label", st === "on" ? "Deal alerts: on" : st === "blocked" ? "Deal alerts: blocked in browser settings" : "Deal alerts: off");
    // allowed again in the browser's settings: the nearby watch starts again without a reload
    if (st !== "on") stopWatch(); else if (store.get("nearbyWatch", false)) startWatch();
  }
  function syncAlertsUI() {
    const st = alertsState();
    $("nearbyWatch").setAttribute("aria-pressed", String(store.get("nearbyWatch", false) && st === "on"));
    $("pushDaily").setAttribute("aria-pressed", String(store.get("pushDaily", false) && st === "on"));
    $("pushBlock").hidden = !(pushSupported || (isIOS && !isStandalone && CFG.VAPID_PUBLIC_KEY));
    $("iosHint").hidden = !(isIOS && !isStandalone && CFG.VAPID_PUBLIC_KEY);
    $("pushDaily").disabled = isIOS && !isStandalone;
    const msg = AS.alertsMessage(st, $("alertsMsg").textContent, "Notification" in window ? Notification.permission : "unsupported"); // the "blocked" note comes and goes with the browser setting
    if (msg !== $("alertsMsg").textContent) $("alertsMsg").textContent = msg;
  }
  async function registerSW() {
    if (!("serviceWorker" in navigator)) return null;
    try { return await navigator.serviceWorker.register("sw.js"); } catch { return null; }
  }
  // The daily heads-up, network side: sign this browser up with the alerts service (or take it off).
  // Throws if anything fails; the caller decides whether to say so.
  // A promise that gives up: if `p` hasn't settled after `ms`, it fails with `why`.
  const within = (p, ms, why) => new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error(why)), ms);
    Promise.resolve(p).then((v) => { clearTimeout(t); resolve(v); }, (e) => { clearTimeout(t); reject(e); });
  });
  // radiusKm: the alert's distance. The switch and the kinds box send the distance on screen, as they always
  // have; a quiet re-post (reconcilePush) hands back the one the service already holds.
  async function pushSubscription(on, spot, cats, radiusKm = Math.min(state.radius, 25)) {
    // If the service worker can't install (storage full, blocked, a failed download) "ready" never answers.
    // Waiting forever held both alert switches for the whole visit; now it gives up and the caller says so.
    const reg = await registerSW();
    if (!reg) throw new Error("no service worker");
    await within(navigator.serviceWorker.ready, SW_READY_MS, "service worker not ready");
    let sub = await reg.pushManager.getSubscription();
    if (on) {
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToU8(CFG.VAPID_PUBLIC_KEY) });
      const at = { lat: +spot.lat.toFixed(3), lng: +spot.lng.toFixed(3) };
      const res = await fetch(CFG.API_URL + "/subscribe", { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ subscription: sub, ...at, radius_km: radiusKm, categories: cats }) });
      if (!res.ok) throw new Error(`alerts service said ${res.status}`); // refused: the switch must not show "on"
      unsubList(sub.endpoint, "signed_up"); // this address is current again: never delete it later
      // What the service now holds, noted on the phone ("pushPosted"): reconcilePush reads it to tell when the
      // service's copy is missing or for the wrong spot, and to keep the alert's distance when it posts again.
      // Only written after the service said yes.
      store.set("pushPosted", { endpoint: sub.endpoint, ...at, radius_km: radiusKm });
    } else if (sub) {
      // Remember the address first, stop alerts in this browser straight away, then ask the service to delete
      // the sign-up. If that fails, the next open asks again (retryUnsubscribes) until it's done.
      const endpoint = sub.endpoint;
      store.set("pushPosted", null);
      unsubList(endpoint, "queued");
      try { await sub.unsubscribe(); } finally { await sendUnsubscribe(endpoint); }
    }
  }
  // Sign-ups the service still has to delete: a short list on the phone ("unsubPending"). Rules in app-state.js.
  const unsubList = (endpoint, result) => store.set("unsubPending", AS.nextUnsubscribes(store.get("unsubPending", []), { endpoint, result }));
  async function sendUnsubscribe(endpoint) {
    let ok = false;
    try {
      const res = await fetch(CFG.API_URL + "/unsubscribe", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ endpoint }) });
      ok = res.ok;
    } catch { /* offline or the service is down: try again next time */ }
    unsubList(endpoint, ok ? "deleted" : "failed");
    return ok;
  }
  // On opening: ask again for any sign-up that turning alerts off couldn't delete. Quiet either way.
  async function retryUnsubscribes() {
    if (!CFG.API_URL) return;
    const waiting = AS.nextUnsubscribes(store.get("unsubPending", []), {}); // the saved list, cleaned
    for (const endpoint of waiting) await sendUnsubscribe(endpoint);
  }
  const pushCatsList = () => $("pushCats").value.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
  async function setAlerts(change) {
    if (state.alertsBusy) return; // a double tap doesn't start a second sign-up
    state.alertsBusy = true;
    try { await changeAlerts(change); } finally { state.alertsBusy = false; }
  }
  async function changeAlerts(change) {
    const msg = $("alertsMsg");
    msg.textContent = "";
    const want = { nearbyWatch: store.get("nearbyWatch", false), pushDaily: store.get("pushDaily", false), ...change };
    if ((want.nearbyWatch || want.pushDaily) && "Notification" in window && Notification.permission !== "granted") {
      const p = await Notification.requestPermission();
      if (p !== "granted") { msg.textContent = AS.BLOCKED_TEXT; syncAlertsUI(); return; }
    }
    if (!("Notification" in window) && (want.nearbyWatch || want.pushDaily)) { msg.textContent = "This browser can't show notifications."; return; }
    const cats = pushCatsList();
    const edit = store.get("pushDaily", false) && want.pushDaily; // already on and staying on: the kinds box was changed
    store.set("nearbyWatch", want.nearbyWatch); store.set("pushDaily", want.pushDaily); store.set("pushCats", cats.join(", "));
    want.nearbyWatch ? startWatch() : stopWatch();
    if (pushSupported && "pushDaily" in change) {
      try { await pushSubscription(want.pushDaily, state.me || cityCentre(), cats); }
      catch {
        // A first sign-up that fails has nothing stored, so the switch goes back to off. A change to the kinds
        // that fails leaves the earlier sign-up where it was and its alerts still arrive: the switch stays on
        // (it used to say off while the alerts kept coming). The note of what the service holds is dropped, so
        // the next open sends the new kinds by itself (reconcilePush).
        if (edit) { msg.textContent = "Couldn't save that change right now. Please try again later."; store.set("pushPosted", null); }
        else { msg.textContent = "Couldn't set up daily alerts right now. Please try again later."; store.set("pushDaily", false); }
      }
    }
    syncAlertsBadge(); syncAlertsUI();
  }
  // On opening, and when the phone gives a precise location: the daily heads-up is switched on here, but the
  // alerts service's copy of the sign-up may be missing or out of date (the rule is AS.signUpStale). The browser
  // lost its sign-up (site data cleared, sign-up expired), the last post never reached the service, or the
  // switch was turned on downtown before location was shared and the visitor is really somewhere else.
  // Quietly sign up again; permission is already granted, so nothing is asked.
  // If it fails, say nothing and leave the switch on: the next open tries again.
  async function reconcilePush() {
    if (!pushSupported || alertsState() !== "on" || !store.get("pushDaily", false) || state.alertsBusy) return;
    state.alertsBusy = true;
    try {
      const reg = (await within(navigator.serviceWorker.getRegistration(), SW_READY_MS, "service worker not ready")) || (await registerSW());
      const sub = reg && (await within(reg.pushManager.getSubscription(), SW_READY_MS, "service worker not ready"));
      const posted = store.get("pushPosted", null);
      // only a real fix moves the alerts: a city that is just being looked at (a link, the picker) never does
      if (!AS.signUpStale(posted, sub && sub.endpoint, posted && state.loc === LOC.PRECISE ? km(state.me, posted) : null)) return;
      // The distance stays the one the alert was set up with: a "1 km" chip or a shared ?km=1 link changes what
      // is on screen, not the alerts. Only with nothing noted is the distance on screen all there is to send.
      await pushSubscription(true, state.me || store.get("lastLoc", null) || cityCentre(), pushCatsList(), (posted && posted.radius_km) || undefined);
    } catch { /* quiet */ } finally { state.alertsBusy = false; }
  }
  function b64ToU8(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
  }
  function startWatch() {
    if (state.watchId != null || !("geolocation" in navigator)) return;
    // Every fix goes through applyPosition (so the label, the city and the list stay right), but only when it
    // changes something: the first precise fix, or a move of more than MOVED_KM. Small wobbles just update gps.
    state.watchId = navigator.geolocation.watchPosition((p) => {
      const c = { lat: p.coords.latitude, lng: p.coords.longitude }, prev = state.gps;
      const matters = state.loc === LOC.PRECISE ? km(c, state.me) > MOVED_KM : !(state.loc === LOC.AWAY && prev && km(c, prev) <= MOVED_KM);
      if (matters) applyPosition(c); else state.gps = c;
      if (state.loc === LOC.PRECISE) checkNearby(); // far from the shown city: no "deal nearby" alerts
    }, () => {}, { enableHighAccuracy: false, maximumAge: 60000 });
  }
  function stopWatch() { if (state.watchId != null) navigator.geolocation.clearWatch(state.watchId); state.watchId = null; }
  // Deals on now within 400 m that haven't been announced today: ONE notification for all of them (the wording
  // is AS.nearbyAlert). The visitor's own choices apply: big chains off means no chain alerts, and the "only
  // these kinds" box narrows these alerts as well as the daily one.
  async function checkNearby() {
    if (!state.data || !state.me || !("Notification" in window) || Notification.permission !== "granted") return;
    const now = nowLocal(), todayKey = now.date, kinds = pushCatsList();
    const seen = store.get("seen", {});
    Object.keys(seen).forEach((k) => { if (!k.startsWith(todayKey)) delete seen[k]; });
    const found = [];
    for (const d of state.data.deals) {
      if (seen[`${todayKey}:${d.id}`] || DS.dealState(d, now) !== ST.ON_NOW || !AS.wantedKind(kinds, d.categories)) continue;
      const near = (d.restaurant_ids || []).map((id) => state.byId.get(id)).filter((r) => r && (state.chains || !isChain(r.name)))
        .map((r) => ({ r, dist: km(state.me, r) })).filter((x) => x.dist <= NEARBY_KM).sort((a, b) => a.dist - b.dist)[0];
      if (near) found.push({ d, r: near.r, dist: near.dist });
    }
    found.sort((a, b) => a.dist - b.dist);
    // written down before waiting on anything, so two position fixes in a row can't announce the same deals twice
    for (const f of found) seen[`${todayKey}:${f.d.id}`] = 1;
    store.set("seen", seen);
    const note = AS.nearbyAlert(found.map((f) => ({ title: f.d.title, price: f.d.price, place: f.r.name, metres: Math.round(f.dist * 1000) })));
    if (!note) return;
    let reg = null;
    try { reg = await within(navigator.serviceWorker.getRegistration(), SW_READY_MS, "service worker not ready"); } catch { /* no service worker: a plain notification */ }
    // one tag a day: a later alert takes the earlier one's place instead of piling up
    const opts = { body: note.body, icon: "icon-192.png", tag: `nearby-${todayKey}`, renotify: true };
    if (reg) reg.showNotification(note.title, { ...opts, data: { url: location.href } });
    else new Notification(note.title, opts);
  }

  // ---------- submit ----------
  async function submitDeal(ev) {
    ev.preventDefault();
    const f = $("submitForm");
    if (!f.reportValidity()) return;
    const body = Object.fromEntries(new FormData(f).entries());
    if (CFG.TIPS !== "service" || !CFG.API_URL) {
      location.href = `mailto:${CONTACT}?subject=${encodeURIComponent("Deal for Foodish: " + body.restaurant)}&body=${encodeURIComponent(`${body.deal}\n${body.url || ""}`)}`;
      setSubmit(AS.SUBMIT.EMAIL);
      return;
    }
    if (state.submit === AS.SUBMIT.SENDING) return;
    setSubmit(AS.SUBMIT.SENDING);
    try {
      const r = await fetch(CFG.API_URL + "/submit", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
      if (!r.ok) throw 0;
      setSubmit(AS.SUBMIT.SENT);
      f.reset();
    } catch { setSubmit(AS.SUBMIT.ERROR); }
  }
  // idle → sending → sent | error (or email, when tips go by email). Send is off only while sending.
  function setSubmit(next) {
    state.submit = next;
    const v = AS.submitView(next);
    $("sendSubmit").disabled = v.disabled;
    $("submitMsg").textContent = v.text;
  }

  // ---------- counting visits ----------
  // GoatCounter (index.html) is told not to count by itself ("no_onload"), so the count can leave out what's
  // after the "?" in the address: searches stay private. Its script version is fixed, so this keeps working.
  function countVisit() {
    const gc = window.goatcounter;
    if (!gc || typeof gc.count !== "function" || typeof gc.get_data !== "function") return false;
    if (!gc.foodishPathOnly) { const own = gc.get_data; gc.get_data = (v) => AS.visitData(own(v), location.pathname); gc.foodishPathOnly = true; }
    gc.count();
    return true;
  }

  // ---------- address bar ----------
  //   /?city=vancouver  /?cat=wings  /?day=3 (0 = Sunday)  /?now=1  /?view=map  /?km=2  /?q=tacos  /?look=day (testing)
  // One reader (AS.parseLink) and one writer (AS.buildLink), both in app-state.js, used on opening and on back/forward.
  const linkRules = (today) => ({ cityIds: CITIES.map((c) => c.id), radii: RADII, today });
  let applyingLink = false; // while back/forward puts the filters back, don't write the address
  // Which city an address means, and whether it was chosen (rule: AS.cityFromLink). The app writes the city into
  // the address itself, with a note in the history entry; a city the visitor never chose stays unlocked.
  const linkCity = (f) => AS.cityFromLink(f, history.state, CITIES.map((c) => c.id));
  function readLinkFilters() {
    const f = AS.parseLink(location.search, linkRules());
    const c = linkCity(f);
    if (c.city) { state.city = c.city; state.cityLocked = c.locked; }
    if (f.cat) state.cat = f.cat;
    state.day = AS.normalizeDay(f.day, nowLocal().day);
    if (f.onNow) state.onNow = true;
    state.view = f.view;
    if (f.radius != null) state.radius = f.radius;
    if (f.q) state.q = f.q;
    if (f.look) state.lookForced = f.look;
    return !!c.city; // did the address (or this history entry's note) name a city?
  }
  let linkSearch = null; // location.search as last synced here (onPopState ignores pops that didn't change it)
  function writeLinkFilters() {
    if (applyingLink) return;
    const qs = AS.buildLink({ city: state.city, cityLocked: state.cityLocked, cat: state.cat, day: state.day, onNow: state.onNow,
      view: state.view, radius: state.radius, q: state.q, look: state.lookForced }, { savedRadius: store.get("radius", 5) });
    const url = location.pathname + (qs ? "?" + qs : "") + location.hash;
    // Switching to the map, another day or a category is a step the back button should undo;
    // typing a search or changing the distance just updates the address. The step is remembered even when
    // the address is already right (the page as opened), so the first switch is a step too.
    const step = AS.historyStep(state);
    const note = AS.linkNote({ step, city: state.city, cityLocked: state.cityLocked }); // which city, and was it chosen
    if (url === location.pathname + location.search + location.hash) {
      // The address is already right: only the note may need writing (the page as opened has none yet).
      const n = history.state;
      if (!n || n.city !== note.city || n.chosen !== note.chosen || n.foodish !== note.foodish) history.replaceState(note, "", url);
      state.histStep = step; linkSearch = location.search; return;
    }
    if (state.histStep != null && step !== state.histStep) history.pushState(note, "", url);
    else history.replaceState(note, "", url);
    state.histStep = step;
    linkSearch = location.search;
  }
  // Back / forward inside the app: put everything back the way the address says (city, category, day,
  // on-now-only, search, distance, view).
  function onPopState() {
    if (location.search === linkSearch) return; // an in-page jump (#p-…, #tell) fires popstate too: no filter changed
    const f = AS.parseLink(location.search, linkRules());
    applyingLink = true;
    try {
      // The city this entry showed: named in the address, or in the entry's note (a plain address names none).
      const c = linkCity(f), cityId = c.city || state.city;
      if (cityId !== state.city || c.locked !== state.cityLocked) { setCity(cityId, { locked: c.locked }); relocate(); }
      state.cat = f.cat;
      state.day = AS.normalizeDay(f.day, nowLocal().day);
      state.onNow = f.onNow;
      state.q = f.q; $("search").value = state.q; $("searchDesk").value = state.q;
      if (state.q.trim() && state.panel !== "search") setPanel("search");
      const radius = f.radius ?? store.get("radius", 5); // no km in the address = the visitor's saved distance
      if (radius !== state.radius) { state.radius = radius; state.mapKey = ""; }
      state.sel = null; state.selDismissed = false; resetList();
      state.histStep = AS.historyStep({ view: f.view, day: state.day, cat: state.cat });
    } finally { applyingLink = false; }
    setView(f.view);
  }

  // ---------- list expanders ----------
  // "Show more" / "Details" choices belong to one list: a new city, category or day (or back/forward) starts fresh.
  function resetList() {
    state.open.clear(); state.allDayAll = false; state.nowAll = false; state.laterAll = false; state.schedAll.clear();
  }

  // ---------- panels (city picker, phone search row) ----------
  // At most one is open. Escape closes it and returns to its button; a click elsewhere closes the city picker.
  function setPanel(next) {
    state.panel = next;
    $("cityPanel").hidden = next !== "city"; $("cityBtn").setAttribute("aria-expanded", String(next === "city"));
    $("searchRow").hidden = next !== "search"; $("searchBtn").setAttribute("aria-expanded", String(next === "search"));
  }
  // Closing the city picker brings back the search row if a search is typed, so it's clear why the list is filtered.
  const closeCityPanel = () => setPanel(state.q.trim() ? "search" : null);

  // ---------- view ----------
  function setView(v) {
    state.view = v;
    document.body.classList.toggle("view-map", v === "map");
    document.querySelector(".cats-row").classList.toggle("on-map", v === "map");
    $("listViewBtn").setAttribute("aria-pressed", String(v === "list"));
    $("mapViewBtn").setAttribute("aria-pressed", String(v === "map"));
    document.querySelectorAll("#ctlBar [data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === v)));
    if (v === "list" && !isDesktop()) state.sel = null;
    render();
    if (v === "map") window.scrollTo(0, 0);
  }

  // ---------- wire up ----------
  function init() {
    const lastCity = store.get("city", null);
    if (cityById(lastCity)) state.city = lastCity;
    const cityNamed = readLinkFilters();
    if (!cityById(lastCity) && !cityNamed) state.city = cityFromClock();
    window.addEventListener("popstate", onPopState);
    $("cityName").textContent = city().name;
    setCity(state.city);
    applyLook();
    $("search").value = state.q; $("searchDesk").value = state.q;
    if (state.q) setPanel("search");
    $("chainsToggle").setAttribute("aria-pressed", String(state.chains));
    $("pushCats").value = store.get("pushCats", "");

    $("cityBtn").onclick = () => (state.panel === "city" ? closeCityPanel() : setPanel("city"));
    $("cityPanel").onclick = (e) => {
      const b = e.target.closest("[data-city]"); if (!b) return;
      closeCityPanel();
      setCity(b.dataset.city, { locked: true }); relocate();
    };
    $("searchBtn").onclick = () => { setPanel(state.panel === "search" ? null : "search"); if (state.panel === "search") $("search").focus(); };
    document.addEventListener("click", (e) => { if (state.panel === "city" && !e.target.closest("#cityPanel, #cityBtn")) closeCityPanel(); });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !state.panel) return;
      const btn = state.panel === "city" ? $("cityBtn") : $("searchBtn");
      if (state.panel === "city") closeCityPanel(); else setPanel(null);
      btn.focus();
    });
    const onSearch = (e) => { state.q = e.target.value; ($("search") === e.target ? $("searchDesk") : $("search")).value = state.q; render(); };
    $("search").oninput = onSearch; $("searchDesk").oninput = onSearch;
    $("locBtn").onclick = () => locate();
    $("radiusSel").onchange = (e) => { state.radius = +e.target.value; store.set("radius", state.radius); state.mapKey = ""; state.selDismissed = false; render(); };
    $("ctlBar").querySelector(".seg-view").onclick = (e) => { const b = e.target.closest("[data-view]"); if (b) setView(b.dataset.view); };
    $("radiusGroup").onclick = (e) => { const b = e.target.closest("[data-radius]"); if (!b) return; state.radius = +b.dataset.radius; store.set("radius", state.radius); state.mapKey = ""; state.selDismissed = false; render(); };
    $("cats").onclick = (e) => { const b = e.target.closest("[data-cat]"); if (!b) return; state.cat = b.dataset.cat || null; state.sel = null; state.selDismissed = false; resetList(); render(); };
    const onDay = (e) => { const b = e.target.closest("[data-day]"); if (!b) return; state.day = AS.normalizeDay(+b.dataset.day, nowLocal().day); state.sel = null; state.selDismissed = false; resetList(); render(); };
    $("days").onclick = onDay; $("daysDesk").onclick = onDay;
    $("listViewBtn").onclick = () => setView("list");
    $("mapViewBtn").onclick = () => setView("map");
    $("alertsBtn").onclick = () => { if (state.view === "map") setView("list"); $("alerts").scrollIntoView({ behavior: "smooth", block: "center" }); $("nearbyWatch").focus({ preventScroll: true }); };
    $("nearbyWatch").onclick = () => setAlerts({ nearbyWatch: $("nearbyWatch").getAttribute("aria-pressed") !== "true" });
    $("pushDaily").onclick = () => setAlerts({ pushDaily: $("pushDaily").getAttribute("aria-pressed") !== "true" });
    $("pushCats").onchange = () => { if (store.get("pushDaily", false)) setAlerts({ pushDaily: true }); else store.set("pushCats", $("pushCats").value); };
    $("submitForm").onsubmit = submitDeal;
    $("chainsToggle").onclick = () => { state.chains = !state.chains; store.set("chains", state.chains); $("chainsToggle").setAttribute("aria-pressed", String(state.chains)); render(); };
    $("lookSeg").onclick = (e) => { const b = e.target.closest("[data-look-pick]"); if (!b) return; state.lookPref = b.dataset.lookPick; state.lookForced = null; store.set("look", state.lookPref); applyLook(); render(); };
    // Everything drawn by render() uses data-* buttons, handled here once.
    document.addEventListener("click", (e) => {
      // A street building links to its row (#p-…): open the capped lists first if that row isn't drawn yet.
      const b = e.target.closest(".bldg");
      if (b && !document.getElementById(b.getAttribute("href").slice(1))) {
        state.nowAll = state.laterAll = state.allDayAll = true;
        if (state.day != null) { state.schedAll.add(`${state.day}|Daytime`); state.schedAll.add(`${state.day}|Evening`); }
        render();
      }
      const t = e.target.closest("[data-open],[data-mapsel],[data-allday],[data-nowall],[data-laterall],[data-schedall],[data-cal],[data-closesheet],[data-shownow],.soon [data-day]");
      if (!t) return;
      if (t.dataset.open) { const id = t.dataset.open; state.open.has(id) ? state.open.delete(id) : state.open.add(id); render(); }
      else if (t.dataset.mapsel) { state.sel = t.dataset.mapsel; state.selDismissed = false; if (isDesktop()) { render(); $("mapPane").scrollIntoView({ behavior: "smooth", block: "nearest" }); } else setView("map"); }
      else if ("allday" in t.dataset) { state.allDayAll = true; render(); }
      else if ("nowall" in t.dataset) { state.nowAll = true; render(); }
      else if ("laterall" in t.dataset) { state.laterAll = true; render(); }
      else if (t.dataset.schedall) { state.schedAll.add(t.dataset.schedall); render(); }
      else if (t.dataset.cal) addToCalendar(t.dataset.cal, t.dataset.place);
      else if ("closesheet" in t.dataset) { state.sel = null; state.selDismissed = true; render(); }
      else if ("shownow" in t.dataset) { state.onNow = false; render(); }
      else if (t.dataset.day) { state.day = AS.normalizeDay(+t.dataset.day, nowLocal().day); state.sel = null; state.selDismissed = false; resetList(); window.scrollTo({ top: 0, behavior: "smooth" }); render(); }
    });
    window.addEventListener("scroll", () => { state.lastScroll = Date.now(); }, { passive: true });
    matchMedia("(min-width: 1024px)").addEventListener("change", () => { state.mapKey = ""; render(); });

    if (store.get("nearbyWatch", false)) startWatch();
    syncAlertsBadge();
    registerSW().then(reconcilePush);
    // A first visit asks for its deals before the service worker exists, so the worker never sees that download and
    // has nothing to show if the next open is offline. The same after an app update: the new worker throws away what
    // the old one saved, deals included. When a worker takes charge of this page, ask for the shown city's file once
    // more so it keeps a copy. Not load(): nothing on screen should flash or be redrawn.
    if ("serviceWorker" in navigator)
      navigator.serviceWorker.addEventListener("controllerchange", () => { fetch(city().dataUrl).catch(() => {}); }, { once: true });
    retryUnsubscribes();
    if (!countVisit()) document.querySelector("script[data-goatcounter]")?.addEventListener("load", countVisit, { once: true });
    window.addEventListener("online", () => { if (state.load === LOAD.ERROR) load(); });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState !== "visible") return;
      syncAlertsBadge();
      applyLook();
      const g = state.data && Date.parse(state.data.generated_at);
      // Ask for newer deals when these are old, and redraw for the time it is now either way: on a slow or stalled
      // connection the page otherwise kept yesterday evening's clock and "on now" list until the answer came.
      if (state.load === LOAD.ERROR || (g && Date.now() - g > REFRESH_AFTER_H * 36e5)) load();
      render();
    });
    if (navigator.permissions?.query) {
      // Location already allowed: draw from the last spot straight away, then move when the fix arrives
      // (the page used to stay empty until the phone answered, up to 20 s).
      navigator.permissions.query({ name: "geolocation" }).then((p) => { setFallbackLocation(); if (p.state === "granted") locate({ quiet: true }); }, () => setFallbackLocation());
    } else setFallbackLocation();
    if (state.view === "map") setView("map");
    load();
    // Keep countdowns fresh; switch the look only if the visitor isn't in the middle of scrolling.
    setInterval(() => {
      if (document.hidden) return;
      if (Date.now() - state.lastScroll > 60000 && wantedLook() !== state.look) applyLook();
      keepFresh();
      render();
    }, 60 * 1000);
  }
  window.__foodish = { dealState: DS.dealState, km, state, LOAD, LOC, alertsState, setCity, nearestCity, wantedLook, isChain, priceValue,
    setPanel, statusLine: AS.statusLine, renderStatus, resetList, setSubmit, reconcilePush };
  init();
})();
