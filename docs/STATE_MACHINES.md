# Foodish state machines

Every part of Foodish that moves through stages, with its states named, the one place that
changes it, and the test that pins it down. If you're changing behaviour, change it here first.

| # | Machine | Lives in | Tested by |
|---|---------|----------|-----------|
| 1 | Deal timing (is it on now?) | `spec/deal-states.json` → `pipeline/deal_state.py` + `site/deal-state.js` | `tests/test_deal_state.py`, `tests/deal-state.test.mjs` |
| 2 | Website lifecycle (one site, one daily run) | `pipeline/site_state.py`, used by `pipeline/scrape.py` | `tests/test_site_state.py` |
| 3 | Run plan (what a workflow run does) | `pipeline/plan.py`, used by `.github/workflows/daily.yml` | `tests/test_plan.py` |
| 4 | Robot health (is the robot broken?) | `pipeline/health.py --gate` (last workflow step) | `tests/test_plan.py` |
| 5 | App data loading | `site/app.js` `setLoad()` / `load()`; which records can be drawn: `site/app-state.js` `usableData()` | `tests/app.test.mjs`, `tests/app-state.test.mjs`, browser check (see below) |
| 6 | App location | `site/app.js` `setLocation()` | `tests/app.test.mjs`, browser check |
| 7 | Alerts | rules: `site/app-state.js` `alertsState()`, `alertsMessage()`, `nearbyAlert()`; applied by `site/app.js` `syncAlertsBadge()`, `checkNearby()`; `worker/worker.js` | `tests/app-state.test.mjs`, `tests/app.test.mjs`, browser check |
| 8 | Filters ↔ address bar | `site/app-state.js` `parseLink()` / `buildLink()` / `cityFromLink()`, used by `site/app.js` `readLinkFilters()`, `onPopState()`, `writeLinkFilters()` | `tests/app-state.test.mjs`, `tests/app.test.mjs`, browser check |
| 9 | City (which city's deals are showing) | `site/app.js` `setCity()`; list in `cities.json` | `tests/test_cities.py`, `tests/app.test.mjs`, browser check |
| 10 | Look (Daylight or Blue Hour) | `site/sky.js` `lookAt()`, applied by `site/app.js` `applyLook()` | `tests/sky.test.mjs`, browser check |
| 11 | Status line (the one line under the count) | `site/app-state.js` `statusLine()`, shown by `site/app.js` `renderStatus()` | `tests/app-state.test.mjs`, browser check |
| 12 | Smaller app machines: chosen day, panels, map card, list expanders, submit form, daily-alert sign-up | `site/app-state.js` + `site/app.js` (see below) | `tests/app-state.test.mjs`, browser check |

The app's page-free rules live in `site/app-state.js` (like `deal-state.js` and `sky.js`: a plain script in the
page, and a module for `node --test`). `site/app.js` applies them to the page. `tests/test_app_shell.py` checks that
every script the page loads is also in the offline copy (`SHELL` in `site/sw.js`).

Run everything: `python -m unittest discover -s tests && node --test tests/*.test.mjs`

---

## 1. Deal timing

The rule every screen, page and alert uses to decide whether a deal counts. **The rules are data**:
`spec/deal-states.json` lists the states, 77 worked examples, and 103 examples of how a value is read;
the Python and browser versions must both pass every one, so they can't drift. A third test puts the same
20,000 deals, sensible and nonsense, through both and fails on the first different answer. Any other app that reads `data/deals.json` (such as a
partner app) should follow the same file. `deals.json` links to it under `rules`.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> on_now: last night's late deal still running (e.g. 9 pm–2 am), if last night was inside its dates
    [*] --> expired: valid_until < today
    [*] --> upcoming: valid_from > today
    [*] --> not_today: doesn't run this weekday
    [*] --> scheduled: another day, no time given
    [*] --> all_day: runs today, no start/end time
    [*] --> later: before start
    later --> on_now: start time
    on_now --> ended: end time (or midnight)
```

- A deal with only an end time ("lunch until 4 pm") is taken to start 4 hours before it ends, no later than 11:00 (`start_of()` / `startOf()`). Before that it is `later`, not `on_now`.
- **"Until midnight"** (an end of `00:00` with no start) ends at the end of that day, so it runs from 11:00
  to midnight. It used to be read as ending at the day's first minute, which made it `ended` all day.
- **A night belongs to the date it starts on.** A 9 pm–2 am deal with `valid_until` 31 Dec is still `on_now`
  at 1 am on 1 Jan (it used to turn `expired` at midnight, mid-party: Vancouver's "New Year's Countdown",
  9 pm–12:30 am, was a live example in Dec 2026). One with `valid_from` the 16th is not on at 1 am on the 16th.
- **Odd values are read one way, written down once** (`reading` in the spec). A time is `H:MM` or `HH:MM`
  in plain digits; a date is text beginning `YYYY-MM-DD` (a time after it is left off); `days` is a list
  of whole numbers 0–6. A time or date that isn't in that form is ignored, as if it were missing. A `days`
  value that can't be read at all (`"Wed"`, `3`, `["Wed"]`) means the deal is shown on **no** day: "every
  day" would advertise a Wednesday deal all week. Nothing in either version throws on an odd value.
  Before this the two disagreed on about one odd deal in nine (text instead of a list crashed the app's
  list but ran "every day" for alerts; `true` was Monday in Python only; an invisible character around a
  time was read by one side and not the other). `scrape.py` refuses hand-added deals with these mistakes
  before they are published; this is the second line of defence.
- `all_day` is **never** "on now": we don't know the restaurant's hours. (Before this change the
  app showed all-day deals as "on now" at 2 am.) On a picked day with no time, a deal with no times is also
  `all_day`, so it lands under "All day", not as a blank-time "Daytime" row. An "all day" deal the AI saved as
  "from 00:00" with no end is published with no times (`scrape.site_deals()`), so it is `all_day` as well;
  midnight to a stated time (a midnight–2 am deal) is a real window and is left alone.
- **Each city's clock:** deal times are in the deal's own city. Alberta has stayed on UTC-6 and British
  Columbia on UTC-7 year-round since 2026. Many devices' time-zone data still expect a November clock
  change, which would put every "on now" an hour off, so both versions use the fixed offsets
  (`now_in(zone)` / `zonedNow(zone)`).
- Display order on today's list: `on_now`, `later`, `all_day`, `ended`.

## 2. Website lifecycle

What happens to one restaurant website on a daily run. `site_state.next_step()` decides; `scrape.py`
does it and writes the outcome to `data/cache/report.json` (`sites.<domain>.outcome`, totals in
`outcome_counts`). The health summary shows the totals.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> blocked: robots.txt blocks FoodishBot, or listed in data/removed.json (deals removed at once)
    [*] --> unreachable: can't load
    unreachable --> gone: still unreachable after 14 days (deals removed, fingerprint forgotten)
    [*] --> unchanged: same text, same AI instructions (no AI call)
    [*] --> no_deals: no deal words (deals cleared)
    [*] --> deferred_ai_stopped: AI already failed 3× the same way this run
    [*] --> deferred_budget: AI call limit used up
    [*] --> deferred_ai_backoff: same text got an unreadable AI reply before (pause not over)
    [*] --> deferred_nothing_new: text changed again, but the last 3 AI reads found the same deals (read weekly)
    [*] --> extracted: AI read it (deals replaced)
    [*] --> ai_error: AI call failed
    deferred_budget --> [*]: retried tomorrow
    ai_error --> [*]: retried tomorrow
    ai_error --> deferred_ai_backoff: the reply was unreadable (pause 3 days, then 14)
    deferred_ai_stopped --> [*]: retried tomorrow
    deferred_ai_backoff --> [*]: retried when the pause ends, or at once if the text changes
    deferred_nothing_new --> [*]: read again when the week is over
```

Before the outcome, each site gets a read status (`sites.<domain>.status` in the report): `ok`, `removed by request`,
`blocked by robots.txt`, or an error. The names are `READ_OK`, `READ_REMOVED`, `READ_ROBOTS` and `BLOCKED_READS` in
`site_state.py`; `scrape.py` and `health.py` use them, never the words.

"Retried tomorrow" works because a site's text fingerprint is only saved after the AI has read it.
Deferred and failed sites keep their old deals. A site that is `gone` or `blocked` loses its deals *and* its
fingerprint, so when it comes back it is read afresh; with the fingerprint kept, a site that returned with the
same page was `unchanged` and stayed empty for good.

**A read that is only partly there counts as "couldn't read it today"** (`unreachable`: deals kept, no AI call),
not as a changed page:
- a page that JavaScript draws, on a day with no browser to draw it (the browser step failed, or the page
  wouldn't draw): read status `needs a browser, and there was none today` (`READ_NEEDS_BROWSER`). A short plain
  page that shows its deal words is read as it is.
- a site read in full before, whose home page comes back with next to nothing on it even after the browser drew
  it (a "checking your browser" page: under 300 characters, no deal text): read status `its page came back nearly
  empty today` (`READ_EMPTY_PAGE`). A site whose page has always been that short is `no_deals` as before, and one
  that stays that short for 14 days is then taken at its word.
- a site read before, whose home page loads but one of its other pages fails in passing (500s, 429, too slow,
  can't connect): read status `one of its pages didn't load (...)`. A page that is gone (404) is just skipped.
  If it stays broken for 14 days the site is read with what loads. The same goes for a restaurant listed on its
  own page of a bigger website (a pub on a campus site) when that page fails in passing, or its robots.txt can't
  be read today, and only the website's home page loads: the home page isn't read in its place, as it is for a
  listed page that is gone (404).

**Has the page changed?** The fingerprint (`scrape.fingerprint()`) is of the page's deal lines whatever
their order. Ordering sites show a "Best sellers" list, every line a price, in a new order on each visit;
compared in order, that was a "change" every day and an AI call every day for nothing. Fingerprints saved
the old way (before Dec 2026) are swapped for the new kind the first time the text still matches
(`keep_fingerprint()`), so the switch itself sends nothing to the AI.

**Pages that change without saying anything new** (a date, a rotating banner). After each AI read,
`site_state.nothing_new()` notes on the site's cache entry (`quiet`) how many reads in a row found the same
deals as the read before: same days, hours, prices and dates (`same_deals()`; wording is ignored). After
3 in a row, `next_step()` gives `deferred_nothing_new` for 7 days: the old deals stay, no AI call. Then the
site is read once; still nothing new, another 7 days; something new, and it is back to being read on every
change. New AI instructions are tried at once. A page whose deal words disappear is still cleared the same
day, and one that can't be loaded still counts toward "gone". In Nov and Dec 2026 about 240 such sites
used 40% of the month's AI calls, the budget ran out mid-month, and no changed website was read until the 1st.

**"Last seen on their site".** Each published deal carries `verified_at`, and the app adds "May be out
of date: last seen on their site …" once that is 30 days old. It is the last day the robot *knew* what the
site said (`seen_at` on the cache entry, `site_state.last_seen()`): the outcomes in `SEEN_TODAY`, which are
`unchanged`, `extracted` and `no_deals`. A site that is only waiting (changed but not read yet, paused, or
not loading) keeps its old date. Until Dec 2026 the date moved on whenever the page loaded, read or not,
so the note could never appear for a deal the robot hadn't re-read. Entries saved before `seen_at` existed
start from the last day their page loaded.

**One website, several restaurants.** `scrape.group_sites()` decides what is read and whose deals they are.
A website with one business (a chain included: same name or brand) is read once and filed under its
domain, as always. A website shared by different restaurants (a restaurant group, an airport, a campus) is
read once per restaurant, on that restaurant's own page, and filed under `domain+name`
(`glowbalgroup.com+coastrestaurant`); restaurants that list the very same page stay together. The first time,
the deals saved under the plain domain move to the restaurant whose page they were read from. When
publishing, `branches_for()` picks a deal's places: the places it gives by name or address (`applies_to`,
matched by `place_matches()`: the same street number, or all of its words); else, on a shared website, the
restaurants it names (`names_business()`: "at Boccone", or a link to that restaurant's page), and nowhere if
it names only others; else every place the page is for, unless it is only for towns outside the city.
Two saved deals of one website that say the same (title, days, hours, price) are published once.

**Paying for the AI.** Every request sent to the AI counts toward `MAX_LLM_CALLS` (per run) and the monthly
total (`_usage` in each city's cache), whether it worked or not: one site can take up to 3 requests (a retry
after an unreadable reply, waits when the AI is busy), and requests that were refused or never arrived are
counted too, to be safe (`llm.requests_made`). What each reply says it used, in tokens, is kept as well
(`llm.tokens_used`: plain input, input saved to the provider's cache, input read back from it, output, and how
much of the output was the model's thinking; the same again for tokens bought through a batch): for the run in
the report (`ai_tokens`) and for the month, by model, beside `_usage` (`_tokens` in each city's cache; all
cities together in the report's `ai_month_tokens`). It is information only: no limit depends on it. The Summary
turns it into dollars at list price (`health.py`: `LIST_PRICES`, a cache read at a tenth, a cache write a quarter
dearer, a batch at half). Three GitHub variables make a read cheaper without reading any site less often, and
each changes nothing until it is set (`llm.switches()`, `llm.request_body()`): `LLM_EFFORT` (low, medium or
high), `LLM_THINKING` (off) and `LLM_CACHE` (1: the fixed instructions are sent apart from the restaurant, so
the provider bills them at the cache price).

**Sending a city's reads together** (`LLM_BATCH` = 1; Anthropic only; changes nothing until it is set). The
provider charges half for requests handed over as a batch and answered some minutes later. `next_step()` still
decides each site where it always did. A site it sends to the AI (`call_ai`) is set aside instead of asked on
the spot, and counted against `MAX_LLM_CALLS` and the month at that moment, so the limits stop the same sites.
After the loop the sites set aside go as one batch (`llm.run_batch()`; each request is built by
`llm.request_body()`, so the three switches above apply). The robot asks every 20 seconds whether the batch has
ended, for at most `LLM_BATCH_WAIT_MIN` minutes per city (15 when not set, 20 at most); when the wait runs out
it tells the batch to stop (and again at each check, if the provider couldn't be told), gives it 3 more minutes
to end, and takes the answers it has. Each answer goes
through the same code as a normal reply (`ai_answered()` in `run_city`: the checks, `quiet`, the report, the
fingerprint), and its tokens are counted as batch tokens. A site with no usable answer (refused, stopped, never
reached, or a reply that can't be read) is asked again with a normal request the same morning, so no site waits
for tomorrow because of the batch; those requests count like any other. The one counted when the site was set
aside is taken back when the provider says the request was refused, stopped or timed out (`errored`,
`canceled`, `expired`: it does not bill those), so such a site counts once, as without the switch. It stays
counted when the request was or may have been billed (a reply that can't be read, no result, a batch that
never ended). The limits hold for these reads too: a site is asked again only while `MAX_LLM_CALLS` and the
month's limit allow, not holding its own batch request against it, and otherwise ends `deferred_budget`; so a
run goes over a limit by one site's tries at most. If the AI then fails 3 times in a row the same way, the
breaker stops the rest as on any day (`deferred_ai_stopped`). If the batch can't be handed over at all, every site is read one at a time; when the
provider said no (so nothing was sent) the set-aside counts are taken back and the day counts exactly as it
would without the switch. The report says how it went (`ai_batch`: `sites`, `sent`, `answered`, `fell_back`,
`seconds`, `gave_up`, and `not_sent` with the reason; a site that was asked again has `batch` on its own line),
and the Summary has a line for it. The default wait is 15 minutes because the reading step has 160
minutes for all cities: on a day when every batch is slow, three cities each wait 18 minutes and are then read
as they are today (87 minutes at the longest so far). 20 is the most that is taken, because from 22 minutes
that sum no longer fits and the step would be stopped partway through a city.

A batch is never left unrecorded. Before the wait, the month's count and the batch's name are written to the
city's cache (`_batches_left`: name and day), and if the run is stopped during the wait the batch is told to
stop on the way out. A batch that still hasn't ended when the robot stops waiting, or whose results can't be
fetched, stays in `_batches_left` (the report's `ai_batch` has `left`). The next run asks about it first
(`scrape.settle_batches_left()`, `llm.settle_batch()`): once it has ended, the tokens it used are added to
that run's and the month's, at the batch price; if it is still going it is told to stop again. Its answers
are not used, because its sites have been read since.

With `LLM_CACHE` as well: in a batch the provider works on many reads at once, so fewer of them find the saved
instructions than when they are read one after another (the provider says 30 to 98 in 100). A read that
doesn't find them pays a quarter more for the instructions instead of a tenth; below about 22 in 100 the
instructions cost more than with `LLM_CACHE` not set. The AI settings test sends one request at a time, so its
figure for the cache settings is not what a batch gets; the Summary's cache figures are what a run really got.

A site whose text gets an **unreadable AI reply** (twice in one
call) is remembered on its cache entry (`ai_fail`: fingerprint, AI instructions version, date, how many times
in a row, `until`), and `next_step()` gives `deferred_ai_backoff` for that same text until `until`: 3 days
after the first failure, 14 after the next ones. New text, or new AI instructions, are tried at once; a
success clears `ai_fail`. AI outages and credit problems are not paused (not the site's fault): those sites
are `ai_error` and retried tomorrow. The health summary lists paused sites; they don't turn the run red.

**The AI breaker** (`AIBreaker`) stops AI calls for the rest of the run after 3 AI calls *in a row* failed the
same way. Unreadable replies count as the same error whatever the reply said (`error_kind()`). A call that
works starts the count again, so a few odd sites spread through a run can't stop it for everyone.

**Too much text.** The AI gets at most 14,000 characters per site. `scrape.fit()` shares that between the
site's pages: a short page (the specials page) is sent whole and the long ones (a priced menu on the home
page) share what is left, cut at the end of a line. Text that fits is joined exactly as before.

**Hand-added deals** (`data/manual_deals.json`, `data/<city>/manual_deals.json`) are checked one by one
(`scrape.manual_problem()`): days as numbers 0-6 in a list, times as "HH:MM", dates as "YYYY-MM-DD", a place
to show it. A bad entry is left out and the rest are published; a file that can't be read at all leaves out
its deals but not the city's. Either way the scrape step ends red, after everything is saved, with the
entry and what to fix.

**Saving files.** `scrape.write_whole()` writes a temporary file and puts it in place of the old one, so a
published file is never empty or half-written. The cache (AI answers and the month's AI count) is saved
before the deals file is built, so a failure while publishing can't throw away paid AI work.

**Limits on reading a site** (`scrape.py`): each download stops after 30 s or 8 MB (a robots.txt is read up to 500 KB, the rest ignored);
such a page's read status is `too slow` or `too large`. No more pages of a site are opened after 90 s on it.
Only public web addresses are opened: a link or redirect to a private or local address (127.0.0.1, 10.x, 169.254.169.254, `localhost`)
is `address not allowed`; redirects are followed one at a time, at most 5 (`too many redirects`), each checked and its robots.txt asked.
A cookie a site sets while redirecting is sent back on the next step, as a browser does, and forgotten when that download ends.
A local address in disguise counts too (`2130706433` and `0x7f.1` both mean 127.0.0.1: `numeric_host()`), and after
connecting, the address the answer really came from is checked again, because a name can be made to answer "public"
when it is checked and "local" a moment later when it is used.
**robots.txt** is read the way the standard (RFC 9309) says, by `pipeline/robots.py`: `*` and `$` in rules are
understood, the most specific rule wins (Allow on a tie), only rules for FoodishBot or for everyone apply, and a file
saved from Windows Notepad (which starts with an invisible mark) is read whole. Python's built-in reader, used until
Dec 2026, did none of that. On 400 live sites with deals, 159 use `*` or `$`; the change altered the answer for one
address (a PDF menu its site asks robots not to open).
A robots.txt that answers with a server error or is too slow, twice in a row, means "don't read this site today" (`robots.txt unavailable`,
the internet's standard RFC 9309); none at all (an answer in the 400s) or more than 5 redirects allows everything. These sites are `unreachable`, not `blocked`:
their deals are kept, and go after 14 days as usual.
A PDF menu is read by a separate copy of the script that gets no secrets and is stopped after 30 s (reading a PDF is
pure computing, which a time limit inside the same program can't interrupt).
A site that has moved to a new name has its deal pages opened at the new name (`moved_to` in the report); one that only sends us from
http to https, or to www, hasn't moved, and its pages keep the addresses they are listed under; a link to
a part of the page already open (`#specials` on a one-page site) isn't opened again.
JavaScript-only pages open in a separate, sandboxed browser that gets no secrets and is stopped after 60 s. The browser waits up to 25 s for the page
to stop talking to its server; one that never does (tracking, chat widgets) is read as it stands if it shows at least 300 characters, and otherwise
couldn't be drawn today. A website or an AI deal the robot can't make sense of is
skipped for the day (the site counts as unreachable, the deal is dropped); it doesn't stop the city. Cached deals whose `valid_until` has passed are now
dropped when publishing; they used to linger until the website changed.

## 3. Run plan

`pipeline/plan.py` turns *(event, cron, manual task, is the restaurant list empty, how old are the
deals, how long since 4:00 am, when did alerts last go out, how late did GitHub start this run)* into three yes/no jobs: `discover`, `scrape`, `notify`. Workflow steps only read
`steps.plan.outputs.*`; no cron strings are repeated in `if:` lines.

| Trigger | discover | scrape | notify |
|---|---|---|---|
| Manual `scrape` from the exact 4 am trigger (`worker/cron`) | if list empty | yes | no |
| `17 10 * * *` daily (4:17 am) | if list empty | yes, unless refreshed in the last 12 h or since the last 4:00 am (10:00 UTC) (the 4 am trigger ran; GitHub starts this schedule hours late, sometimes the next night) | no |
| `47 11 * * *`, `23 13 * * *` backups | if list empty | only if deals are 12 h+ old and from before the last 4:00 am (10:00 UTC) | no |
| Manual `notify` from the exact 3:45 pm trigger (`worker/cron`) | no | no | yes |
| `15 22 * * *` alerts backup (4:15 pm) | if list empty | no | only if no alerts went out in the last 12 h **and** GitHub started it at most 3.5 h late |
| `5 9 * * 0` weekly (Sun 3:05 am) | yes | yes, unless refreshed in the last 12 h or since the last 4:00 am (10:00 UTC) (GitHub starts it hours after the 4 am read; newly found restaurants are read at the next 4 am run) | no |
| Manual `all` | yes | yes | yes |
| Manual `discover` / `scrape` / `notify` / `pages` | that job only (`scrape` also discovers if the list is empty) | | |

**Alerts go out once a day.** When a send finishes, `notify.py` writes the time to
`data/alerts_sent.json` (one file for all cities) and the workflow saves it straight away
(`pipeline/save.sh`, the same script that saves the deals). The backup reads that note. No note is
written when nothing could be sent, so the backup tries again. Until Dec 2026 the backup had no
such check and ran at the same minute as the exact trigger: everyone got a second alert each day,
and because GitHub starts its schedules hours late, on 10 days of 30 it went out between midnight
and 6 am Edmonton time. The 3.5-hour limit is for days the exact trigger misses: the backup's
latest send is 7:45 pm in Edmonton (6:45 pm Vancouver, 8:45 or 9:45 pm Toronto); later than that,
the day is skipped. A manual `notify` or `all` always sends, whatever the note says.

Search pages and the health summary run on every run. An unknown cron, task or event is an error, not a
silent no-op or a full run (only `schedule` and `workflow_dispatch` are planned) (a time `daily.yml` used to list, `RETIRED` in `plan.py`, does nothing). `tests/test_plan.py` checks the table against a copy of the old workflow logic and that
`daily.yml` and `SCHEDULES` list the same crons.

## 4. Robot health

`healthy` → `broken`. After everything has saved and published, the last workflow step runs
`health.py --gate`. If today's refresh didn't finish, or the AI step stopped (bad key, no credit), the
run turns red and GitHub emails the owner, with the fix in the error. Before this, a run with a dead
AI key still showed a green tick (that happened every day from 22 Oct to 8 Nov 2026).

Two more ways a run could read nothing and stay green are now red too: almost no website loading
(under a quarter of a city's 20+ sites, when about 80% is normal: the robot's own connection), and the AI
failing 10 times in a row with differently worded errors (`AIBreaker`, `ANY_ERROR_LIMIT`; before, only
3 identical errors in a row stopped it, and a failed connection words itself differently each time).

`healthy` → `budget used up` → `healthy` on the 1st. The month's AI budget (`MONTHLY_LLM_CALLS`, one for
all cities) is written into each report (`ai_month`). The run that uses the last of it turns red **once**,
saying nothing new is read until the 1st and how to raise the limit. Later runs that month make no AI
calls, so they are green with a yellow warning instead of a daily email. The Summary says the same at
the top of each city (the same total under each: the newest figure of that run), warns from the 5th of the month if the pace so far would use the budget up early,
and counts the deals that come from websites not confirmed today. In Nov and Dec 2026 the budget ran out
mid-month and every run stayed green for two weeks. Today's own limit (`MAX_LLM_CALLS` per city per run)
is not this: a new city waits on it for a few days, and that isn't a broken robot.

## 5–8, 11–12. The app (`site/app.js`, rules in `site/app-state.js`)

| Machine | States | Changes via | Notes |
|---|---|---|---|
| Data | `loading` → `ready` \| `error`; `error` → `loading` | `setLoad()` | Retry button; retries when back online or when the tab reopens; a failed refresh keeps the deals already shown, and a tab that comes back redraws them for the time it is now without waiting for the refresh; "last checked … over a day ago" when deals are 36 h+ old. Each `load()` is numbered and only the newest may show its result. While there are no deals for the shown city (switching city, or a failed first load) the list, street, categories and map card are empty: another city's deals are never shown. A download that hasn't finished after 20 s has stalled: it ends as a failed load ("it took too long", with Try again), so later refreshes aren't refused while it hangs. Records the app can't draw (a deal whose `days` isn't a list, a place with no position…) are left out by `AS.usableData()` and the rest are shown; if drawing still fails, the deals already on screen stay (or the failed-load message shows), never a blank page. The reason shown is always one of our own ("error 503", "unexpected reply", "network error"), never the browser's error text. A tab left open and in view asks again once the deals are 20 h old, at most hourly, and shows the "over a day ago" note when it becomes true |
| Location | `locating` → `precise` \| `last_known` \| `default` \| `away` | `setLocation()` | The location label is derived from the state. `away` = we know where the visitor is, but it's far from the shown city, so distances are from its centre. A second tap while `locating` does nothing; if the browser never answers, it falls back after 20 s (a position that arrives later still counts). The nearby-watch goes through `applyPosition()` too, but only for the first precise fix or a move of more than 150 m. On opening with location already allowed, the list is drawn from the last spot (or the city centre) straight away and moves when the fix arrives |
| Alerts | `off` \| `on` \| `blocked` (derived, never stored twice) | `AS.alertsState()` → `syncAlertsBadge()` | `blocked` = the visitor asked for alerts but the browser now refuses; nearby-watch stops. The "blocked" note under the switches comes and goes with the browser setting (`AS.alertsMessage()`); other notes stay. One change at a time: a double tap doesn't start a second sign-up. The "blocked" note also stays for a visitor refused on their very first tap (nothing is switched on yet, so the state is `off`): it goes when the browser allows notifications. When notifications are allowed again, the nearby-watch restarts without a reload. "Near a deal" sends ONE notification per position fix for every deal newly within 400 m (`AS.nearbyAlert()`), follows the "Include big chains" switch and the "only these kinds" box, and never announces a deal twice in a day. The box is free text, so a typed kind counts when a deal's kind starts with it or it starts with a deal's kind, punctuation at its ends aside: "burger" finds `burgers`, "happy hour." finds `happy hour`, but "tea" doesn't find `steak` (they used to need the exact word, and anything else meant no alerts from a switch that showed on). One rule in two places, with the same test cases: `AS.wantedKind()` for "near a deal", `wanted_kind()` in `pipeline/notify.py` for the daily alert |
| Submit | `idle` → `sending` → `sent` \| `error`; or `email` (tips go by email) | `setSubmit()` | Send is off only while `sending`; the words are in `AS.submitView()` |
| Filters | in the address bar | `AS.parseLink()` (one reader, used on opening and on back/forward) / `AS.buildLink()` (one writer) | `?city=toronto&cat=wings&day=3&now=1&view=map&km=1&q=tacos`: shareable, and opens the app in that state. Back/forward puts all of it back (city, category, day, on-now-only, search, distance, view). Map, day and category are back-button steps; search and distance just update the address. `?look=day` / `?look=night` previews a look and is never saved. Unknown values are ignored. The city is written when it was chosen (link or picker) and whenever the address says anything else, in every city alike, so a copied "wings" link opens the same city for whoever gets it; the plain address with nothing chosen stays plain ("Foodish, wherever you are"). Because the app writes the city itself, each address it writes carries a note in the browser's history entry (`AS.linkNote()`: which city, and whether it was chosen); reload, a restored tab and back/forward read it (`AS.cityFromLink()`), so a city nobody chose is never mistaken for a link. A city in an address with no note (a link opened fresh, a bookmark) is a choice |
| Status line | `error` > `loading` > `note` > `stale` > `none` | `AS.statusLine()` → `renderStatus()` (the only writer of `#status`) | Most important wins: a failed load with nothing to show (with Try again), then "Loading…" with nothing to show, then a location note ("Location is off, so…"), then "last checked over a day ago". A location note lasts until the next locate or a precise fix |
| Chosen day | `null` (today, live) \| 0–6 (a schedule) | `AS.normalizeDay()`, at the top of `render()` | A chosen day that has become today (open past midnight, or another city's clock) turns back into the live today view |
| On now only | `?now=1` hides later and all-day deals | `state.onNow` | A "Showing only what's on now. Show everything" button turns it off |
| Panels | `null` \| `city` \| `search` | `setPanel()` | One open at a time. Escape closes it and returns to its button; a click elsewhere closes the city picker. The search row opens when a search is in the address |
| Map card | a place selected \| none \| dismissed | `state.sel`, `state.selDismissed` | Desktop opens the card for the first place on now, unless the visitor closed it (close button or a click on the map). Choosing a place, or changing city, category, day or distance, lets it open again |
| List expanders | "Details" and "Show more" choices | `resetList()` | Reset together on a new city, category or day, and on back/forward (not on an in-page jump such as a street building). Tapping a building whose row isn't shown yet opens the shortened lists first |
| Daily-alert sign-up | switch on + the service's copy is current \| switch on + the service's copy is missing or out of date | `AS.signUpStale()` → `reconcilePush()` on opening and on a precise location fix | The app notes on the phone what the alerts service last accepted: the browser's notification address, the rounded spot and the alert's distance. On opening, if the browser lost its sign-up (site data cleared, expired) or its address isn't the noted one (the last post never reached the service), it signs up again quietly; if that fails nothing is shown and the next open tries again (it used to stop trying once the browser had an address, even one the service had never received). When the phone gives a precise location more than about 1 km from the noted spot, the sign-up is posted again from there: alerts switched on before location was shared used to stay "downtown, 5 km" for good. The city and distance on screen never start this: opening a Toronto link or tapping "1 km" is not a request to move the alerts. A quiet re-post also keeps the distance the alert already has (the noted one), not the one on screen, so a "1 km" chip or a shared `?km=1` link never shrinks the alerts; only with nothing noted does it send the distance on screen. The switch itself and a change to "only these kinds" send the distance on screen, as they always have. Waiting for the service worker is limited to 10 s: if it never becomes ready, the switch goes back to off with "Couldn't set up daily alerts", and both switches work again (they used to stay dead for the visit). A change to "only these kinds" that can't be saved (the service can't be reached, or refuses) leaves the switch on with "Couldn't save that change right now": the earlier sign-up is still stored and its alerts still arrive, so off would be untrue (it used to say off). The note of what the service holds is dropped, so the next open sends the change again. Only a first sign-up that fails puts the switch back to off |

**Map view on a wide screen.** On phones and tablets (under 1024 px) the map view takes the page and
hides the list, count and footer. A wide screen always shows the list beside the map, whatever the
address says: a shared `?view=map` link opened on a laptop, or a tablet turned sideways, keeps
everything (the hiding rule in `styles.css` is inside `@media (max-width: 1023px)`).

**Offline copy.** `sw.js` asks the network first and uses the saved copy when there is no connection,
and also when the host answers "try later" (429) or with a server error (500 and up). Other answers
(a 404, a map tile from another site) are passed on as they are. A first visit downloads its deals
before the worker exists, so when the worker takes charge of that page `app.js` asks for the shown
city's file once more, quietly, and the worker saves it: one visit is enough for the deals to show offline.
It does the same when an updated worker takes over from an old one (a new `CACHE` name throws the old
saved copy away), so the deals also show offline right after an app update.

**The app in tests.** `tests/app.test.mjs` runs the real `app.js` in a pretend browser
(`tests/pretend-browser.mjs`: blank elements, a clock and timers the test controls, a fetch the test
answers). It has no layout or CSS, so how things look still needs the browser check.

Debug in the browser console: `__foodish.state`, `__foodish.alertsState()`, `__foodish.statusLine({...})`, `__foodish.setPanel("city")`.

Alert subscriptions (worker): `subscribed` → `unsubscribed` (visitor turns it off) or `expired`
(`notify.py` removes it when the push service answers 404/410). Admin endpoints stay locked unless
`ADMIN_TOKEN` is set.

A sign-up is `refused` (nothing stored) when it doesn't come from the app's own address (403), when
that sender has had 30 tries this hour (429), when 5,000 are already stored (503), or when it isn't a
real browser sign-up (400). Signing up again with nothing changed is accepted without a new write.
What the service answers says whose problem it is: 4xx for the sender's, 503 for its own (storage
trouble); it used to say "400 bad request" for both. `notify.py` reads the list in pages
(`GET /subscriptions?paged=1`, then `&cursor=…` until the cursor is empty), tries a page three times,
and also accepts the one plain list an older copy of the service sends. If a later page can't be
read, the people already read still get their alert; with nothing sent, the day doesn't count as
done and the backup run tries again (section 3).

## 9. City

Which city's deals are showing. One value (`state.city`), changed only by `setCity()`, which swaps the
data file, the centre, the clock and the labels together. The cities are data: `cities.json`.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> from_link: ?city=vancouver opened fresh (locked)
    [*] --> last_used: the city used last time
    [*] --> default_city: first visit
    last_used --> by_location: visitor is within 100 km of another city
    default_city --> by_location: visitor is within 100 km of another city
    from_link --> picked: picker
    last_used --> picked: picker (locked)
    by_location --> picked: picker (locked)
```

- **Locked** (link or picker): the visitor's location no longer switches the city. If they're far from
  it, the location state is `away` and distances are measured from that city's centre.
- **A link, or just the address the app wrote?** The app puts the city in the address whenever a filter
  is there (machine 8). Reloading that address, or coming back to it with Back, is not `from_link`:
  the history entry's note says whether the city was chosen, and an unchosen city goes on following
  the visitor (`last_used --> by_location`). Before, Vancouver and Toronto regulars who had never
  picked a city were locked to it on the next reload.
- Visitors more than 100 km from every city stay on the current one and are told Foodish isn't in
  their area yet.
- The robot treats cities independently: the run plan (machine 3) is decided per city from that city's
  own files, each city has its own website lifecycle cache (machine 2), and the health gate
  (machine 4) checks every city that was refreshed. One city failing never blocks another.

## 10. Look

`day` (Daylight) or `night` (Blue Hour), on `<html data-look>`. One function decides it (`wantedLook()`), one applies it (`applyLook()`).

```mermaid
stateDiagram-v2
    direction LR
    night --> day: sunrise in the shown city
    day --> night: 30 minutes before sunset
    note right of day: Settings can fix either look; ?look= previews one without saving
```

- Sun times come from `sky.js` for the shown city's centre, on that city's clock (`deal_state` fixed offsets for Alberta and B.C.).
- Checked when the page opens, when the city changes, when the tab comes back, and each minute, but never applied within a minute of the visitor scrolling. Colours fade over one second (off with reduced motion).
- `index.html` sets the last look before anything draws, so the page doesn't flash the wrong colours.
- The look never changes what a deal *is*: lit = on now, outline = later today, blue band = all day, in both looks. Deals that have ended aren't shown.
