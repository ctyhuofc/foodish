# Foodish — restaurant deals near you (Edmonton, Vancouver and Toronto)

A location-aware web app for **www.foodish.ca**. Open it on a Wednesday downtown and it shows the wing night 1.6 km away that's on right now, with directions. Deals refresh automatically every day.

```
foodish/
├── site/                  ← the web app, published free on GitHub Pages (pages.yml)
│   ├── index.html, app.js, styles.css, config.js
│   ├── deal-state.js      when a deal is "on" (same rules as the robot)
│   ├── sky.js             Daylight or Blue Hour look, from the sun in each city
│   ├── app-state.js       the app's own rules: address bar, status line, alerts, chosen day
│   ├── sw.js, manifest.webmanifest, icons  (installable app + notifications)
│   └── data/deals.json    (starter data; replaced daily)
├── pipeline/              ← the daily robot (runs free on GitHub)
│   ├── discover.py        weekly: finds every restaurant/bar/café in each city (OpenStreetMap),
│   │                      fills missing websites from chain branches, brand_sites.json and Overture Maps
│   ├── overture.py        Overture Maps places: websites OpenStreetMap is missing (needs duckdb)
│   ├── scrape.py          daily: reads their websites, extracts deals, publishes deals.json
│   ├── robots.py          reads each site's robots.txt (which pages robots may open)
│   ├── llm.py             the AI step (Claude or Grok API — your choice)
│   ├── ai_settings_test.py  by hand only: tries cheaper AI settings on real pages and shows what changes (saves nothing)
│   ├── pages.py           daily: search-friendly deal pages + sitemap.xml
│   ├── health.py          daily: health check shown on each GitHub run's Summary
│   ├── notify.py          daily ~3:45 pm: sends "deals near you today" alerts (once a day)
│   └── save.sh            saves what a run changed (data/ and site/) to GitHub
├── worker/                ← tiny free Cloudflare service that stores alert sign-ups + submissions
├── data/
│   ├── manual_deals.json  deals you add by hand (seeded with real Edmonton wing nights)
│   ├── extra_restaurants.json (optional) places missing from OpenStreetMap
│   └── brand_sites.json   (optional) "Brand name": "https://website" fixes for chains
└── .github/workflows/daily.yml   the schedule
```

## Cities
Foodish covers the cities listed in [`cities.json`](cities.json): **Edmonton**, **Vancouver** and **Toronto**. Each city has its own restaurant list, its own deals file and its own clock, and the robot reads them one after another on every run.

| City | Area covered | Deals file | Clock |
|---|---|---|---|
| Edmonton | Edmonton plus St. Albert, Sherwood Park and Windermere | `data/deals.json` | UTC-6 all year |
| Vancouver | Vancouver plus Burnaby, Richmond, New Westminster, North and West Vancouver | `data/vancouver/deals.json` | UTC-7 all year |
| Toronto | The City of Toronto: downtown, North York, Scarborough, Etobicoke and East York | `data/toronto/deals.json` | UTC-5 winter, UTC-4 summer (Ontario still changes clocks) |

The app opens the city the visitor is in (within 100 km of its centre), a link like `/?city=vancouver` opens that city, and the picker beside the logo switches by hand.

**A new city's first days:** the next run finds its restaurants, then reads up to `MAX_LLM_CALLS` (400) changed websites per city per run, biggest chains first. A large city can take two or three daily runs to be fully read; after that only changed sites are re-read. `MONTHLY_LLM_CALLS` is one budget shared by all cities.

**To add another city:** add it to `cities.json` (the search box, centre and time zone), to `CITIES` in `site/config.js`, to `CITY_AREAS` in `worker/worker.js`, and, if its province has stopped changing clocks, to the fixed offsets in `pipeline/deal_state.py` and `site/deal-state.js` (if it still changes clocks, set `"observes_dst": true` in `cities.json` instead). `tests/test_cities.py` fails until they all agree. Hand-added deals for a city go in `data/<city>/manual_deals.json`.

## How it stays cheap and current

| Step | How | Cost |
|---|---|---|
| Find restaurants | OpenStreetMap, re-checked every Sunday. Chains are tagged with a brand, so every Boston Pizza / Ricky's / Brewhouse branch is found and linked to one website. | $0 |
| Read websites | One visit per **website**, not per location (a website shared by different restaurants is read once per restaurant). Robots.txt is respected; the bot identifies itself. | $0 (GitHub Actions) |
| Spot changes | Each site's deal text is fingerprinted. Most deals ("Wing Wednesday") don't change, so most days a site costs nothing. Pages with no prices or deal words are skipped. The same lines in a new order are not a change, and a page that changes every day without anything new is read once a week. | $0 |
| Understand deals | Only *changed* sites go to a small AI model, which turns the text into days, times, prices and categories. Hard caps: `MAX_LLM_CALLS` per run (400) and `MONTHLY_LLM_CALLS` (12,000, all cities together). | Usually a few dollars/month* |
| Alerts + submissions | Cloudflare Worker + KV free plan | $0 |
| Map | Leaflet + OpenStreetMap tiles | $0 at pilot traffic** |

\* The first full run is the biggest (every site is new). After that, only changed sites are sent. Set a monthly spending limit in your AI account's console as a backstop, and the caps above stop the robot before it overspends. Note: a Grok/X subscription doesn't include API usage — the API is billed separately at console.x.ai.
\** If Foodish takes off, check the tile provider's usage terms; paid tile plans are cheap and fit the budget.

**Realistic total: well under your $50/month**, with nearly all of it being AI usage.

## What "every restaurant" really means

- ✅ Restaurants with their own website that posts specials (most chains and many independents).
- ✅ Chain deals are applied to every Edmonton branch automatically; location-only deals stay at that location.
- ⚠️ OpenStreetMap doesn't list a website for every place. After the first run, open `data/restaurants.json` to see coverage, and add fixes in `data/brand_sites.json` or `data/extra_restaurants.json`.
- ❌ Deals posted **only** on Instagram/Facebook can't be collected automatically (login walls and their terms forbid scraping). That's what the in-app **"A deal we missed?"** form (it opens an email to us) is for — and later, a free "list your deals" page for restaurants is the strongest way to close the gap.
- Sites built entirely in JavaScript show little text to a simple reader, so the robot opens those in a real browser (about 450 sites, including Tim Hortons, Starbucks and Pizza Pizza). It's on by default; set the GitHub variable `RENDER_JS` = `0` to turn it off.

---

## Setup (about an hour, once)

### 1. Put the code on GitHub (free)
1. Create a free account at github.com → **New repository** → name it `foodish` → **Public** (public repos get unlimited free Action minutes; private gets 2,000 min/month, which is also enough).
2. **Add file → Upload files** → drag in everything from this folder (including the hidden `.github` folder — on a Mac press ⌘⇧. to show it). Don't drag in any `.wrangler` folder (for example `worker/cron/.wrangler`) or `.env` / `.dev.vars` file if you have one: they can hold your account details, and uploading in the browser ignores `.gitignore`.

### 2. Connect an AI key
Pick one:
- **Claude (default):** create a key at console.anthropic.com, set a monthly limit.
- **Grok API:** create a key at console.x.ai. Then in GitHub → Settings → Secrets and variables → Actions → **Variables**, add `LLM_PROVIDER` = `openai-compatible`, `LLM_BASE_URL` = `https://api.x.ai/v1`, and `LLM_MODEL` = the cheapest/fastest model listed in your xAI console.

Either way, add the key under **Secrets** as `LLM_API_KEY`.

### 3. Run it the first time
GitHub → **Actions** → *Foodish daily update* → **Run workflow** → task `all` (now the default). The log ends with lines like `2,400 places found…` and `Published 310 deals at 780 locations`. It then runs by itself every morning.

Tip: for a cheap trial, run `python pipeline/scrape.py --limit 30` on your computer first.

### 4. Point the app at the live data
In `site/config.js` set:
```js
// one dataUrl per city, inside CITIES:
dataUrl: "https://raw.githubusercontent.com/YOUR-GITHUB-NAME/foodish/main/data/deals.json",            // Edmonton
dataUrl: "https://raw.githubusercontent.com/YOUR-GITHUB-NAME/foodish/main/data/vancouver/deals.json",  // Vancouver
dataUrl: "https://raw.githubusercontent.com/YOUR-GITHUB-NAME/foodish/main/data/toronto/deals.json",    // Toronto
```

### 5. Put the app on foodish.ca (free, GitHub Pages)
The app is plain files, no server needed. `.github/workflows/pages.yml` publishes the `site/` folder to **GitHub Pages** whenever the app changes and after every daily update.
1. Repo **Settings → Pages → Build and deployment → Source: GitHub Actions**. Then Actions → *Publish the app (GitHub Pages)* → **Run workflow**. The app appears at `https://YOUR-GITHUB-NAME.github.io/foodish/`.
2. **Use your domain:** Settings → Pages → **Custom domain** → `www.foodish.ca` → Save, then tick **Enforce HTTPS** once it's offered. At the company you bought the domain from, set these DNS records (delete the old ones for the same names first):
   - `www` → **CNAME** → `YOUR-GITHUB-NAME.github.io`
   - `@` (the bare domain) → four **A** records: `185.199.108.153`, `185.199.109.153`, `185.199.110.153`, `185.199.111.153`
   It usually works within an hour (up to a day). Your old host keeps serving until the DNS change reaches visitors, so there's no downtime, and you can point the records back to undo it.
3. **Verify the domain** so only your GitHub account can use it: github.com → your photo → **Settings → Pages → Add a domain** → `foodish.ca`. GitHub shows a **TXT** record; add it at the domain company, then press **Verify**. Keep that record.
   If you ever turn Pages off or delete the repo, delete the `www` and `@` records above **first**: a domain still pointing at GitHub with no site behind it can be claimed by someone else, who could then show their own pages at your address.

Location needs **https** (all the options above provide it).

### 6. Turn on push alerts and deal tips (optional, ~15 min, no terminal)
1. Free account at cloudflare.com. Open **Workers & Pages** once so Cloudflare gives the account its `workers.dev` address.
2. Cloudflare → your profile → **API Tokens** → Create Token → template **Edit Cloudflare Workers**. Before going on, narrow it: **Account Resources** → *Include* → your own account (not *All accounts*); **Zone Resources** → include no zones if Cloudflare lets you (the service only uses a `workers.dev` address), otherwise the narrowest choice it offers (*Specific zone* → one domain); **TTL** → an end date, for example a year from today (when it ends, only re-running step 4 stops working: make a new token then). → Continue → Create. Copy the token. Also copy your **Account ID** (Workers & Pages page, right-hand side).
3. GitHub → Settings → Secrets and variables → Actions → **Secrets**, add:
   `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `ADMIN_TOKEN` (any long random password), and
   `VAPID_PRIVATE_KEY` (the private half of a key pair from `npx web-push generate-vapid-keys`).
4. GitHub → Actions → **Set up alerts service** → Run workflow. Its summary shows the service address.
5. In `site/config.js`: `API_URL` = that address, `VAPID_PUBLIC_KEY` = the public half of the key pair.
   The daily robot reads `API_URL` from there too (a GitHub variable `API_URL` overrides it).

Re-run step 4 whenever `worker/worker.js` changes.

**Deal tips by the service instead of email (optional):** the app's "A deal we missed?" form opens the visitor's email app (`TIPS: "email"` in `site/config.js`). To collect tips in the service instead, set `TIPS: "service"` there **and** turn the service's tip box on: Cloudflare → Workers & Pages → **foodish-api** → Settings → Variables and Secrets → Add → type **Secret**, name `TIPS_ENABLED`, value `1` → Deploy. (Pick *Secret*, not *Text*: re-running step 4 keeps secrets but clears text variables.) Until then the service answers "not found" to tips, so nobody can fill its free daily storage allowance with junk.

**How alerts work:** the bell button and the "Get deal alerts" section offer (a) "while Foodish is open, ping me when I walk near a deal that's on now" (one notification for everything newly within 400 m, following the "Include big chains" switch and the "only these kinds" box) and (b) a daily ~4 pm "deals near you today" push. On iPhone, push only works after the visitor taps Share → **Add to Home Screen** (an Apple rule); the app tells them this.

The service only stores sign-ups that point at a real browser push service (Google for Chrome, Android, Samsung Internet and other Chromium browsers; Mozilla for Firefox; Microsoft for Edge on Windows; Apple for Safari and iPhone) with proper keys, so a fake sign-up can't hold up everyone else's alert. The daily send also tries each subscriber on its own (10 seconds each, 10 minutes in all), removes junk and expired sign-ups, and ends its log with a line like `120 subscribers · 95 alerts sent · 2 expired removed · 1 skipped (bad sign-up) · 1 failed (Timeout 1)`. The step only turns red when there were alerts to send and none got through (usually a wrong `VAPID_PRIVATE_KEY`).

**Limits that keep the service inside Cloudflare's free plan** (50 storage calls per request, 1,000 new or changed stored items a day; checked against Cloudflare's documentation in Dec 2026):
- The robot reads the sign-up list in pages of 500, so the list works at any length. (It used to take one storage call per sign-up. By Cloudflare's documented limit that stops working at about the 50th sign-up, and then nobody gets an alert.)
- Sign-ups are only accepted from the Foodish app's own address, one sender gets 30 tries an hour, and at most 5,000 sign-ups are stored (`MAX_SIGNUPS` in `worker/worker.js`: raise it when the real number gets near). Someone refused sees the app's usual "Couldn't set up daily alerts right now. Please try again later." (or "Couldn't save that change right now. Please try again later." when alerts were already on and they were changing their kinds: the switch then stays on)
- The hourly count lives in the service's memory, not in storage: nothing about a visitor's address is kept, and it stops one computer looping, not a determined attacker with many addresses. Cloudflare's own limit of 1,000 new items a day still applies on a day like that.
- If the robot can't read the list, its message says whose problem it is: "check ADMIN_TOKEN and API_URL" for a wrong password or address, "a problem of its own" when the service or its storage is having trouble (it tries three times first).

### Reviewing submitted deals
Only when deal tips go to the service (`TIPS_ENABLED` above):
```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" https://foodish-api.YOURNAME.workers.dev/submissions
```
Add the good ones to `data/manual_deals.json` (copy an existing entry). Use `"brand"` to match all of a chain's branches, or `"locations"` with coordinates for a single spot. Days are numbers in a list (`[3]` is Wednesday; 0 is Sunday, 6 is Saturday) and times look like `"17:00"`. If an entry has a slip in it, the robot leaves that one deal out, publishes the rest, and the run turns red with the entry's name and what to fix.

## Testing on your computer
```bash
cd site && python3 -m http.server 8000      # open http://localhost:8000
```

## Exact 4 am updates and 3:45 pm alerts (recommended, free, ~15 minutes)
GitHub's built-in scheduler runs hours late (in Nov 2026 the 4 am read started around 10 am–noon and the 3:45 pm alerts went out at 7–10 pm). `worker/cron` is a tiny free Cloudflare Worker that asks GitHub to run the update at exactly 4:00 am Edmonton time (10:00 UTC) and the daily alerts at 3:45 pm (21:45 UTC); Alberta stays on UTC-6 all year. GitHub's own schedules stay on as backups and skip themselves when the job was already done: the morning ones when the update already ran, the 4:15 pm one when the alerts already went out (the robot notes the time in `data/alerts_sent.json`). If the 3:45 pm trigger ever misses a day, the backup sends the alerts instead, unless GitHub starts it after about 7:45 pm Edmonton time: then that day's alerts are skipped rather than sent at night.

1. **GitHub token (limited to this one repo):** github.com → your photo → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token. Name: `foodish-4am`. Expiration: 1 year. Repository access: *Only select repositories* → `foodish`. Permissions → Repository permissions → **Actions: Read and write** (nothing else). Generate, then copy the token.
2. **Cloudflare (free account at cloudflare.com):** download this repo (GitHub → Code → Download ZIP), unzip it, open Terminal in the `worker/cron` folder and run:
   ```bash
   npx wrangler login                     # opens Cloudflare in your browser: click Allow
   npx wrangler deploy                    # prints the worker's web address
   npx wrangler secret put GITHUB_TOKEN   # paste the token from step 1, press Enter
   npx wrangler logout                    # when finished: this computer no longer holds your Cloudflare login
   ```
3. Open the web address `deploy` printed. It should say *"Foodish trigger is set up."* The next morning, GitHub → Actions should show a run started by **workflow_dispatch** at about 4:00 am, and the 4:17 run should say it skipped because deals were just refreshed. Another **workflow_dispatch** run should appear at about 3:45 pm: the alerts.

The token can only start this repo's workflows; it can't read or change your code. If it expires or you revoke it, GitHub's own schedules keep things running (just less punctually).

## The look: Blue Hour and Daylight
The app has two looks and picks one from the sky in the city being shown: **Daylight** (stone-grey ground, navy buildings) from sunrise until 30 minutes before sunset, then **Blue Hour** (night blue) until the next sunrise. Visitors can fix one in Settings (Auto / Daylight / Blue Hour). Add `?look=day` or `?look=night` to any link to preview a look. The rule everywhere: a deal that's **on now is lit yellow**, **later today is an outline**, **all day sits on the blue band**, and deals that have **ended aren't shown**. The "on now" blocks are drawn in different ways depending on the deal (a countdown for the first place, a price chart when a place has many prices, a cut-away block for a percentage off, and so on), so the list never becomes a stack of identical cards.

## How it works inside
Everything that moves through stages (whether a deal is on now, what happens to each website on a run, what each scheduled run does, the app's loading/location/alerts states) is written down once in [`docs/STATE_MACHINES.md`](docs/STATE_MACHINES.md), with tests. The deal-timing rules are in [`spec/deal-states.json`](spec/deal-states.json), which any app reading the deals can follow. Working with an AI coding agent? Point it at [`AGENTS.md`](AGENTS.md).

Run the tests: `python -m unittest discover -s tests && node --test tests/*.test.mjs` (they also run on GitHub for every change).

## Search pages and the daily health check
- Every run also writes plain HTML pages Google can read: **foodish.ca/deals/** (one page per day and per deal type, e.g. `/deals/wings.html`, `/deals/wednesday.html`) plus `sitemap.xml` and `robots.txt`. The app itself draws deals with JavaScript, so search engines would otherwise see only "Loading today's deals…". Each page links into the app pre-filtered, in its own city (`/?city=edmonton&cat=wings`, `/?city=edmonton&day=3`).
- **Getting them onto foodish.ca:** nothing to do. www.foodish.ca is this repo's `site/` folder, published by GitHub Pages (`.github/workflows/pages.yml`) after every daily run, so the pages, `sitemap.xml` and `robots.txt` go live with the deals.
- After they're live, add the site in [Google Search Console](https://search.google.com/search-console) and submit `https://www.foodish.ca/sitemap.xml`.
- Need to rebuild just the pages? Actions → *Foodish daily update* → Run workflow → task `pages`.
- Each run's **Summary** page on GitHub (Actions → the run) shows a short health check: deals published, % of websites read, the big chains we can't read, AI usage this month (with a warning if the month's budget is used up, or will be at the pace so far), what the AI cost in tokens and dollars (this run, and the month so far for all cities, at the provider's list price), how many deals come from websites the robot couldn't confirm today, and hand-added deals the robot now finds itself.
- Hosting somewhere other than foodish.ca? Set the GitHub variable `SITE_URL`.

## Notes
- Times are Edmonton time. Alberta has stayed on UTC-6 year-round since November 2026, so the UTC times in `daily.yml` now land at the same local time all year. The app and the robot use that fixed offset, because many phones' time-zone data still expect a November clock change.
- If the AI step stops working (a bad or replaced key, no credit), the daily run now turns **red** and GitHub emails you, with the fix in the error message. Deals already on the site are kept.
- If the month's AI budget (`MONTHLY_LLM_CALLS`) is used up, the run that used the last of it turns **red** once, so you hear about it. Until the 1st, websites that change keep their old deals; the runs are green again with a yellow warning. To keep reading that month, raise the variable (Settings → Secrets and variables → Actions → Variables).
- A deal's "last seen on their site" date only moves on when the robot has read the site or found its page unchanged. The app adds "May be out of date" to a deal after 30 days without that.
- Deals the robot can't re-confirm for 14 days (site down/changed) are dropped automatically. Hand-added deals with a `valid_until` date expire on their own.
- The starter data is 4 real Edmonton wing nights reported in August 2026; the Canadian Brewhouse and Brewsters ones appear once step 3 has located their branches.
