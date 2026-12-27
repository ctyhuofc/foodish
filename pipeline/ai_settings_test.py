"""Test (changes no data): would a cheaper AI setting still find the same deals?

Started by hand (Actions → "AI settings test" → Run workflow). It picks some restaurant websites the robot
already knows in each city, reads each one ONCE the way the daily robot does, and sends that same text to the
AI once per setting. The run's Summary page then shows, setting by setting, what a read cost and whether the
deals came out the same as with today's setting ("base"). "base2" is today's setting sent a second time: the
AI never answers exactly the same twice, and that row shows by how much.

It only reads. It saves nothing under data/, commits nothing, and does not count toward the robot's monthly
AI limit (that count lives in each city's cache file, which is never written here). Its AI requests go one at
a time, and it refuses to start if it would send more than MAX_REQUESTS.

    python pipeline/ai_settings_test.py                                  every city, 50 sites each, the usual settings
    python pipeline/ai_settings_test.py edmonton --sites 10 --settings base,base2,low

A setting's name says which of llm.py's three switches it turns on, joined with "-":
    base, base2 ...   nothing: the request as the robot sends it today
    low, medium, high LLM_EFFORT
    off               LLM_THINKING=off
    cache             LLM_CACHE=1
so "cache-low" is the cache layout with effort low, and "cache-off" the cache layout with thinking off.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cities  # noqa: E402
import deal_state as ds  # noqa: E402  each city's own date, for "has this deal's last day passed?"
import health  # noqa: E402  list prices, and tokens into dollars
import llm  # noqa: E402
import scrape  # noqa: E402  the robot's own reading and checking, so the test sees what the robot sees
import site_state as ss  # noqa: E402

DEFAULT_SITES, MAX_SITES = 50, 80  # websites per city
DEFAULT_SETTINGS = "base,base2,low,off,cache-low,cache-off"
MAX_REQUESTS = 1500   # the most AI requests one test may send; it doesn't start if sites x settings is more
WITH_DEALS_SHARE = 0.6  # of the sites picked: this share has saved deals, the rest were read by the AI and have none
READ_AT_MOST = 3      # a city's websites opened, at most this many times the number wanted (some can't be used today)
DEFAULT_MINUTES = 150  # stop asking the AI after this long and write up what there is (the workflow allows 180)
MAX_DEALS = 6         # the robot keeps at most this many deals per site (run_city)
MAX_DIFFERENCES = 40  # sites listed under the table
OUT = "ai_settings_test.json"

SWITCH_VARS = ("LLM_EFFORT", "LLM_THINKING", "LLM_CACHE")
PLAIN = {"effort": None, "thinking_off": False, "cache": False}  # today's request: the shape of llm.switches()

# why a picked site wasn't used (counted in the Summary)
NOT_READ = "couldn't be read today"
SAID_NO = "its robots.txt or a removal request says no"
PAGE_MISSING = "one of its pages didn't load today"
NOT_CONFIRMED = "the page doesn't look like this restaurant's own website"
NOTHING_DEAL_LIKE = "nothing deal-like on the page today (the robot wouldn't ask the AI)"


class CantStart(Exception):
    """The test was asked for something it won't do. Raised before any website is opened or anything is sent."""


# ---------------- what was asked for ----------------
def parse_setting(name: str) -> dict:
    """One setting's name as switch values: {"effort", "thinking_off", "cache"} (see the top of this file)."""
    name = name.strip().lower()
    if re.fullmatch(r"base\d*", name):
        return dict(PLAIN)
    setting = dict(PLAIN)
    for part in name.split("-"):
        if part in ("low", "medium", "high") and not setting["effort"]:
            setting["effort"] = part
        elif part == "off" and not setting["thinking_off"]:
            setting["thinking_off"] = True
        elif part == "cache" and not setting["cache"]:
            setting["cache"] = True
        else:
            raise CantStart(f"Unknown setting {name!r}. Use base, base2, low, medium, high, off or cache, or join them "
                            f"with '-' (cache-low, cache-off, low-off). Nothing was sent.")
    return setting


def parse_settings(text: str) -> dict:
    """The list of settings to compare, in the order given: {name: switch values}."""
    names = [n.strip().lower() for n in (text or "").split(",") if n.strip()]
    if not names:
        raise CantStart("No settings to compare. Nothing was sent.")
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise CantStart(f"Setting {twice[0]!r} is listed twice. To send today's request twice, use base and base2. Nothing was sent.")
    return {n: parse_setting(n) for n in names}


def parse_sites(text) -> int:
    try:
        n = int(str(text).strip() or DEFAULT_SITES)
    except ValueError:
        raise CantStart(f"Sites per city must be a number, not {str(text)[:20]!r}. Nothing was sent.") from None
    if not 1 <= n <= MAX_SITES:
        raise CantStart(f"Sites per city must be between 1 and {MAX_SITES} (asked for {n}). Nothing was sent.")
    return n


def check_ceiling(per_city: int, n_cities: int, n_settings: int) -> int:
    """The number of AI requests the test plans to send; CantStart if that is over MAX_REQUESTS."""
    planned = per_city * n_cities * n_settings
    if planned > MAX_REQUESTS:
        raise CantStart(f"That would be {planned:,} AI requests ({per_city} sites x {n_cities} cities x {n_settings} settings), "
                        f"and this test never sends more than {MAX_REQUESTS:,}. Ask for fewer sites or fewer settings. Nothing was sent.")
    return planned


def what_it_sends(setting: dict) -> str:
    parts = ([f"effort {setting['effort']}"] if setting["effort"] else []) + (["thinking off"] if setting["thinking_off"] else []) \
        + (["cache layout"] if setting["cache"] else [])
    return ", ".join(parts) or "today's request"


@contextlib.contextmanager
def switched(setting: dict):
    """llm.py's three switches set to this setting while one request is made, then put back as they were.
    Whatever the GitHub variables say is overridden: "base" is always the request with nothing set."""
    before = {n: os.environ.get(n) for n in SWITCH_VARS}
    want = {"LLM_EFFORT": setting["effort"], "LLM_THINKING": "off" if setting["thinking_off"] else None,
            "LLM_CACHE": "1" if setting["cache"] else None}
    def put(values):
        for n, v in values.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
    try:
        put(want)
        yield
    finally:
        put(before)


# ---------------- which sites ----------------
def _order(key: str) -> str:
    """Sites are taken in the order of this: fixed, so two tests pick the same sites, and unrelated to the
    alphabet or to how big a chain is."""
    return hashlib.sha256(key.encode("utf-8", "backslashreplace")).hexdigest()


def candidates(cache: dict, sites: dict, removed: set, last_report: dict | None = None) -> tuple[list, list]:
    """A city's sites the test may use, in a fixed order: (those with saved deals, those the AI read and found
    none on). `cache` is the city's saved sites.json, `sites` what scrape.group_sites() says the robot reads.
    Left out: sites the robot no longer reads, sites in data/removed.json, sites never sent to the AI, and
    sites whose page had no deal-looking text on the robot's last run (those never reach the AI)."""
    with_deals, without = [], []
    nothing = (scrape.fingerprint(""), hashlib.sha256(b"").hexdigest())
    for k in sorted(sites, key=_order):
        entry = cache.get(k)
        if k.startswith("_") or not isinstance(entry, dict) or scrape.site_host(sites[k]["url"]) in removed:
            continue
        if entry.get("deals"):
            with_deals.append(k)
            continue
        seen = (last_report or {}).get(k) or {}
        if not entry.get("checked_at") or not entry.get("hash") or entry["hash"] in nothing:
            continue  # never read, or its deals were cleared (blocked, gone), or a page with no deal text at all
        if seen and (seen.get("unconfirmed") or (seen.get("status") == ss.READ_OK and not seen.get("deal_chars"))):
            continue  # last run: not this restaurant's site, or no deal text on it
        without.append(k)
    return with_deals, without


def choose(with_deals: list, without: list, per_city: int, read_many) -> tuple[list, collections.Counter]:
    """Pick `per_city` sites that can be used today, about WITH_DEALS_SHARE of them with saved deals.
    `read_many(keys)` reads those sites and gives {key: (text, None)} or {key: (None, why not)}. A site that
    can't be used is counted and the next one in line takes its place; when one kind runs out, the other
    fills in. Gives ([(key, text, had_deals)], Counter of why-nots)."""
    queues = {True: list(with_deals), False: list(without)}
    want = {True: round(per_city * WITH_DEALS_SHARE)}
    want[False] = per_city - want[True]
    got, skipped, opened = {True: [], False: []}, collections.Counter(), 0
    while True:
        short = per_city - len(got[True]) - len(got[False])
        allowance = READ_AT_MOST * per_city - opened
        batch = []
        for kind in (True, False):
            take = max(0, want[kind] - len(got[kind]))
            batch += [(k, kind) for k in queues[kind][:take]]
            del queues[kind][:take]
        for kind in (True, False):  # one kind ran out: the other fills its places
            spare = short - len(batch)
            batch += [(k, kind) for k in queues[kind][:max(0, spare)]]
            del queues[kind][:max(0, spare)]
        batch = batch[:max(0, allowance)]
        if short <= 0 or not batch:
            break
        opened += len(batch)
        answers = read_many([k for k, _ in batch])
        for k, kind in batch:
            text, why = answers.get(k) or (None, NOT_READ)
            if why or not text:
                skipped[why or NOT_READ] += 1
            elif len(got[True]) + len(got[False]) < per_city:
                got[kind].append((k, text, kind))
    return got[True] + got[False], skipped


def read_one(site: dict, places: list) -> tuple:
    """Read one website as run_city does (scrape.read_site_once: the same robots.txt rules, pauses and choice
    of text), then apply run_city's own reasons for not sending it to the AI. (text, None) or (None, why not)."""
    info = {}
    try:
        text = scrape.read_site_once(site["url"], info)
    except Exception:  # noqa: BLE001  one odd website is unreadable today, as in run_city
        return None, NOT_READ
    if text is None:
        return None, SAID_NO if info.get("status") in ss.BLOCKED_READS else NOT_READ
    if info.get("partial"):
        return None, PAGE_MISSING  # run_city keeps a known site's deals on such a day instead of reading half of it
    if not scrape.confirmed_site(scrape._full_text.get(site["url"], text), site["branches"], places):
        return None, NOT_CONFIRMED
    if not scrape.looks_like_deal(text):
        return None, NOTHING_DEAL_LIKE
    return text, None


def gather(city, per_city: int, read=read_one, workers: int = 6) -> tuple[list, dict]:
    """The sites to test in one city, each already read: ([site record + "text"], notes for the Summary)."""
    restaurants = json.loads(city.restaurants.read_text())
    cache = json.loads(city.cache.read_text())
    try:
        last = json.loads(city.report.read_text()).get("sites") or {}
    except (OSError, ValueError, AttributeError):
        last = {}
    sites = scrape.group_sites(restaurants)
    places = scrape.place_words(city)
    # the businesses sharing one website are read one after the other, as in run_city: be polite
    one_at_a_time = {info["domain"]: threading.Lock() for info in sites.values() if info.get("domain")}

    def one(k):
        with one_at_a_time.get(sites[k].get("domain")) or contextlib.nullcontext():
            return read(sites[k], places)

    def read_many(keys):
        with cf.ThreadPoolExecutor(workers) as ex:
            return dict(zip(keys, ex.map(one, keys)))

    with_deals, without = candidates(cache, sites, scrape.removed_sites(), last)
    picked, skipped = choose(with_deals, without, per_city, read_many)
    out = []
    for k, text, had_deals in picked:
        names = sorted({b["name"] for b in sites[k]["branches"]})
        out.append({"city": city.id, "site": k, "url": sites[k]["url"], "name": names[0], "had_deals": had_deals,
                    "saved_deals": len(cache[k].get("deals") or []), "chars": len(text), "text": text, "results": {}})
    notes = {"wanted": per_city, "read": len(out), "with_saved_deals": sum(1 for s in out if s["had_deals"]),
             "with_none": sum(1 for s in out if not s["had_deals"]), "not_used": dict(skipped)}
    return out, notes


# ---------------- asking the AI ----------------
def stops_everything(message: str) -> bool:
    """True if an AI error is about the account or the service, not about one setting: a bad key, no credit,
    over a limit, or too busy. (The same words health.py looks for.) Asking again with another setting
    would only fail the same way."""
    low = str(message).lower()
    return any(w in low for w in ("401", "403", "x-api-key", "authentication", "permission", "llm_api_key", "credit", "billing",
                                  "quota", "ai busy"))


def ask(site: dict, setting: dict, city, city_today: str) -> dict:
    """Send one site's text to the AI with one setting, exactly as the robot would (llm.extract_deals, its
    second try after an unreadable reply included), and apply the robot's checks to the answer."""
    tokens_before, sent_before = dict(llm.tokens_used), llm.requests_made
    res = {"requests": 0, "tokens": {}, "returned": None, "kept": None, "dropped": 0, "dropped_deals": [],
           "unreadable": False, "error": None}
    try:
        with switched(setting):
            raw = llm.extract_deals(site["name"], site["url"], site["text"], city=city.name, region=city.region)
    except llm.UnreadableReply as e:
        res.update(unreadable=True, error=str(e)[:300])
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)[:300] or type(e).__name__
    else:
        kept = []
        for d in raw:
            good = scrape.clean_or_drop(d, site["url"], site["text"], city_today)
            (kept if good else res["dropped_deals"]).append(good or d)
        res.update(returned=len(raw), kept=kept[:MAX_DEALS], dropped=len(raw) - len(kept))
    res["requests"] = llm.requests_made - sent_before
    res["tokens"] = {k: n - tokens_before.get(k, 0) for k, n in llm.tokens_used.items() if n - tokens_before.get(k, 0)}
    return res


def run_test(per_city: int, settings: dict, city_list: list, minutes: float = DEFAULT_MINUTES, read=read_one,
             clock=time.monotonic) -> dict:
    """The whole test. Gives everything gathered, also when it had to stop early ("stopped" says why)."""
    planned = check_ceiling(per_city, len(city_list), len(settings))
    started, sent_at_start = clock(), llm.requests_made
    run = {"date": dt.date.today().isoformat(), "provider": os.environ.get("LLM_PROVIDER", "anthropic") or "anthropic", "model": llm.model(),
           "sites_per_city": per_city, "settings": settings, "planned_requests": planned, "requests": 0,
           "cities": {}, "stopped": None, "setting_stopped": {}, "sites": []}
    breakers = {name: ss.AIBreaker() for name in settings}
    for city in city_list:
        if run["stopped"]:
            break
        if not (city.restaurants.exists() and city.cache.exists()):
            run["cities"][city.id] = {"wanted": per_city, "read": 0, "with_saved_deals": 0, "with_none": 0,
                                      "not_used": {"the robot hasn't read this city yet": 1}}
            continue
        print(f"{city.name}: reading up to {per_city} websites…", flush=True)
        picked, run["cities"][city.id] = gather(city, per_city, read)
        run["sites"] += picked
        city_today = ds.now_in(city.timezone).date
        # One setting at a time through the city's sites, as the robot goes through them with its one setting:
        # the cache settings then find the instructions saved by the read before, as they would on a real run.
        # (Not so with LLM_BATCH=1: a batch is worked on many reads at once, and fewer of them find the saved
        # instructions, so a batched run saves less from the cache than this test shows.)
        for name, setting in settings.items():
            print(f"{city.name}: {len(picked)} sites with setting {name} ({what_it_sends(setting)})", flush=True)
            for site in picked:
                if run["stopped"] or name in run["setting_stopped"]:
                    break
                if (clock() - started) / 60 > minutes:
                    run["stopped"] = f"The test's time limit ({minutes:g} minutes) was reached."
                    break
                if llm.requests_made - sent_at_start + 3 > MAX_REQUESTS:  # one site can take up to 3 requests
                    run["stopped"] = f"The test's limit of {MAX_REQUESTS:,} AI requests was reached."
                    break
                res = site["results"][name] = ask(site, setting, city, city_today)
                if res["error"] and not res["unreadable"]:
                    breakers[name].failure(res["error"])
                    if breakers[name].stopped:
                        run["setting_stopped"][name] = res["error"]
                        if setting == PLAIN or stops_everything(res["error"]) or len(run["setting_stopped"]) == len(settings):
                            run["stopped"] = f"The AI refused {ss.SAME_ERROR_LIMIT} requests in a row: {res['error']}"
                else:
                    breakers[name].success()  # an answer, even one that can't be read, means the AI is taking requests
    run["requests"] = llm.requests_made - sent_at_start
    for site in run["sites"]:
        del site["text"]  # the websites' words were only needed for the asking; the results file doesn't keep them
    return run


# ---------------- the Summary ----------------
def _md(v) -> str:
    """Text from a website or the AI, safe inside a Summary line or table cell."""
    return re.sub(r"\s+", " ", str(v)).replace("|", "/").replace("<", "‹").replace(">", "›").replace("`", "'").replace("*", "·").strip()


DAY_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")  # scrape.DAYS: 0 is Sunday


def short(deal: dict) -> str:
    """One kept deal in a few words: title, price, days, start to end."""
    days = [d for d in deal.get("days") or [] if isinstance(d, int) and 0 <= d <= 6]
    when = "every day" if len(set(days)) == 7 else " ".join(DAY_NAMES[d] for d in days) if days else "no days given"
    start, end = deal.get("start"), deal.get("end")
    hours = f"{start} to {end or 'close'}" if start else f"until {end}" if end else ""
    dates = " ".join(f"{word} {deal[k]}" for word, k in (("from", "valid_from"), ("until", "valid_until")) if deal.get(k))
    return _md(" · ".join(x for x in (str(deal.get("title") or "")[:40], deal.get("price") or "no price", when, hours, dates) if x))


def short_list(deals: list) -> str:
    return "; ".join(short(d) for d in deals) if deals else "no deals"


def baseline(settings: dict) -> str:
    """The setting the others are compared with: "base", or the first one listed if there is no "base"."""
    return "base" if "base" in settings else next(iter(settings))


def rows(run: dict) -> list[dict]:
    """One row of figures per setting, in the order the settings were given."""
    base = baseline(run["settings"])
    prices = health.LIST_PRICES.get(run["model"]) if run["provider"] == "anthropic" else None
    out = []
    for name, setting in run["settings"].items():
        got = [(s, s["results"][name]) for s in run["sites"] if name in s["results"]]
        answered = [(s, r) for s, r in got if r["kept"] is not None]
        billed = [r for _, r in got if r["tokens"]]
        total = collections.Counter()
        for r in billed:
            total.update(r["tokens"])
        tokens_in = sum(total[k] for k in health.INPUT_KINDS)
        both = [(s["results"][base]["kept"], r["kept"]) for s, r in answered
                if name != base and (s["results"].get(base) or {}).get("kept") is not None]
        n = len(billed)
        out.append({
            "setting": name, "sends": what_it_sends(setting), "sites": len(got), "answered": len(answered),
            "per_1000": health.dollars(total, *prices) / n * 1000 if prices and n else None,
            "in": tokens_in / n if n else None, "in_from_cache": total["cache_read"] / n if n else None,
            "out": total["output"] / n if n else None, "thinking": total["thinking"] / n if n else None,
            "kept_per_site": sum(len(r["kept"]) for _, r in answered) / len(answered) if answered else None,
            "dropped": sum(r["dropped"] for _, r in answered),
            "unreadable": sum(1 for _, r in got if r["unreadable"]),
            "errors": sum(1 for _, r in got if r["error"] and not r["unreadable"]),
            "compared": len(both), "same": sum(1 for a, b in both if ss.same_deals(a, b)),
        })
    return out


def differences(run: dict, limit: int = MAX_DIFFERENCES) -> tuple[list, int]:
    """Sites where a setting kept other deals than base did: ([(site, setting, base's deals, its deals)] up to
    `limit`, how many there are in all). "Other" as the robot judges it (site_state.same_deals): days, hours,
    price and dates, not wording."""
    base, found = baseline(run["settings"]), []
    for s in run["sites"]:
        mine = (s["results"].get(base) or {}).get("kept")
        if mine is None:
            continue
        for name in run["settings"]:
            theirs = (s["results"].get(name) or {}).get("kept")
            if name != base and theirs is not None and not ss.same_deals(mine, theirs):
                found.append((s, name, mine, theirs))
    return found[:limit], len(found)


def summary_md(run: dict) -> str:
    num = lambda v, f="{:,.0f}": "–" if v is None else f.format(v)  # noqa: E731
    base = baseline(run["settings"])
    table = rows(run)
    lines = [f"## AI settings test · {run['date']} · {_md(run['model'])}", ""]
    if run["stopped"]:
        lines += [f"**Stopped early.** {_md(run['stopped'])} What was gathered before that is below.", ""]
    for name, why in run["setting_stopped"].items():
        if not run["stopped"] or why not in run["stopped"]:
            lines += [f"**Setting `{name}` was given up on:** the AI refused it {ss.SAME_ERROR_LIMIT} times in a row ({_md(why)}).", ""]
    if run["provider"] != "anthropic":
        lines += ["**The settings did nothing in this test:** they only work with the Anthropic provider, and LLM_PROVIDER is "
                  f"`{_md(run['provider'])}`. Every row is the same request.", ""]
    lines += [f"Each website was read once, then its text was sent to the AI once per setting: {run['requests']:,} AI requests in all "
              f"(the test never sends more than {MAX_REQUESTS:,}). Nothing was saved, and the robot's monthly count is untouched.", ""]
    for cid, c in run["cities"].items():
        skipped = "; ".join(f"{n} {_md(why)}" for why, n in sorted(c["not_used"].items()))
        lines.append(f"- **{_md(cid)}**: {c['read']} of {c['wanted']} sites read ({c['with_saved_deals']} with saved deals, "
                     f"{c['with_none']} where the AI found none before)" + (f". Not used: {skipped}" if skipped else ""))
    lines += ["",
              "| Setting | What it sends | Sites read | $ per 1,000 reads (list price) | Tokens in per read | Tokens out per read | "
              "Deals kept per site | Deals dropped by checks | Unreadable replies | Errors | Same deals as " + base + " |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in table:
        tin = num(r["in"]) + (f" ({num(r['in_from_cache'])} at the cache price)" if r["in_from_cache"] else "")
        tout = num(r["out"]) + (f" ({num(r['thinking'])} of it thinking)" if r["out"] is not None else "")
        same = "this is the one the others are compared with" if r["setting"] == base else \
            "–" if not r["compared"] else f"{100 * r['same'] / r['compared']:.0f}% ({r['same']} of {r['compared']} sites)"
        lines.append(f"| `{r['setting']}` | {r['sends']} | {r['sites']} | {num(r['per_1000'], '${:,.2f}')} | {tin} | {tout} | "
                     f"{num(r['kept_per_site'], '{:.2f}')} | {r['dropped']} | {r['unreadable']} | {r['errors']} | {same} |")
    lines += ["",
              "How to read it: a \"read\" is one website sent to the AI (a second try after an unreadable reply is part of it). "
              "\"Same deals\" means the same days, hours, price and dates as the robot compares them; the wording of titles is ignored."]
    if "base2" in run["settings"] and base == "base":
        lines.append("`base2` is today's request sent a second time, so its row shows how much the AI differs from itself. "
                     "A cheaper setting that scores about as well as `base2` is as good as today's.")
    if any(s["cache"] for s in run["settings"].values()):
        lines.append("The cache settings pay a little more for the first read in each city and much less for the ones after it; "
                     "here that first read is shared by fewer sites than on a real run, so a real run is a little cheaper still.")
    if any(r["per_1000"] is None and r["sites"] for r in table):
        lines.append(f"No dollar figure: there is no list price here for `{_md(run['model'])}` (health.py, LIST_PRICES).")
    shown, total = differences(run)
    lines += ["", f"### Sites where a setting kept other deals than `{base}`"
              + (f" (the first {len(shown)} of {total})" if total > len(shown) else f" ({total})"), ""]
    for s, name, mine, theirs in shown:
        lines += [f"- **{_md(s['site'])}** ({_md(s['city'])}) · `{name}`", f"  - `{base}`: {short_list(mine)}", f"  - `{name}`: {short_list(theirs)}"]
    if not shown:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def say(md: str) -> None:
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(md)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Compare AI settings on real restaurant pages. Changes no data.")
    ap.add_argument("cities", nargs="*", help="city ids from cities.json (default: every city)")
    ap.add_argument("--sites", default=str(DEFAULT_SITES), help=f"websites per city (default {DEFAULT_SITES}, at most {MAX_SITES})")
    ap.add_argument("--settings", default=DEFAULT_SETTINGS, help=f"settings to compare, comma-separated (default {DEFAULT_SETTINGS})")
    ap.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help="stop asking the AI after this long and write up what there is")
    ap.add_argument("--out", default=OUT, help="where the full per-site results go (a JSON file; never under data/)")
    args = ap.parse_args(argv)
    try:
        per_city = parse_sites(args.sites)
        settings = parse_settings(args.settings or DEFAULT_SETTINGS)
        city_list = cities.pick(args.cities)
        check_ceiling(per_city, len(city_list), len(settings))
        if not os.environ.get("LLM_API_KEY"):
            raise CantStart("There is no AI key here (LLM_API_KEY). This test is meant to be started from GitHub: "
                            "Actions → AI settings test → Run workflow. Nothing was sent.")
    except CantStart as e:
        say(f"## AI settings test\n\n**Not started.** {e}\n")
        sys.exit(1)
    run = run_test(per_city, settings, city_list, minutes=args.minutes)
    Path(args.out).write_text(json.dumps(run, indent=1, ensure_ascii=False), encoding="utf-8", errors="backslashreplace")
    say(summary_md(run))
    if run["stopped"]:
        print(f"::warning title=AI settings test stopped early::{run['stopped']}")


if __name__ == "__main__":
    main()
