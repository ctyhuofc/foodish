"""Daily health check: a one-screen summary of how the robot did.

On GitHub it appears on the run's page (Actions → the run → Summary). Locally it prints to the terminal.
Reads each city's cache/report.json (written by scrape.py) and deals.json. No extra packages.

    python pipeline/health.py                  summary for every city
    python pipeline/health.py --gate [cities]  exit 1 if the robot is broken (last workflow step)

It answers: how many deals went out, which big chains we can't read (most locations lost),
how much AI was used (and whether the month's budget is used up, or about to be), how many deals come
from websites nobody has re-read since they changed, and which hand-added deals are now duplicated by the robot.
"""
from __future__ import annotations

import collections
import difflib
import json
import os
import re
import datetime as dt
import sys
from pathlib import Path

import cities
import deal_state as ds  # each city's clock (fixed offsets since Nov 2026)
import site_state as ss  # names of the site-read statuses in report.json

ROOT = Path(__file__).resolve().parent.parent


def ds_utc_date() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def price_num(p):
    m = re.search(r"\d+(?:\.\d+)?", p or "")
    return float(m.group()) if m else None


MANY_SITES, FEW_READ_PERCENT = 20, 25  # a city with 20+ websites where under a quarter loaded: the robot's own trouble


def month_budget(report: dict) -> dict | None:
    """The month's AI budget as of this report: {"month", "used", "limit", "spent", "resumes"}, or None for a
    report from before the budget was written into it. It is one budget for all cities (MONTHLY_LLM_CALLS)."""
    m = report.get("ai_month")
    try:
        used, limit = int(m["used"]), int(m["limit"])
        first = dt.date.fromisoformat(m["month"] + "-01")
    except (TypeError, KeyError, ValueError):
        return None
    resumes = (first + dt.timedelta(days=32)).replace(day=1)
    return {"month": m["month"], "used": used, "limit": limit, "spent": limit > 0 and used >= limit,
            "resumes": f"{resumes.day} {resumes:%b}"}


def budget_ran_out_today(report: dict) -> str | None:
    """The run that used the last of the month's AI budget: said once, in red, so it isn't a silent stop.
    (In Nov and Dec 2026 the budget ran out mid-month and every run kept its green tick for two weeks.)
    Later runs that month make no AI calls, so they aren't red again; they carry a warning instead."""
    b = month_budget(report)
    if not b or not b["spent"] or not report.get("ai_calls"):
        return None
    return (f"This month's AI budget is used up ({b['used']:,} of {b['limit']:,} calls, all cities together). "
            f"Websites that change from now on keep their old deals, and nothing new is read until {b['resumes']}. "
            "To keep reading this month, raise the variable MONTHLY_LLM_CALLS: repo Settings → Secrets and variables "
            "→ Actions → Variables (more calls cost more with your AI provider). Otherwise there is nothing to do: "
            "this message comes once, on the day the budget runs out.")


def gate(report: dict, today: set[str]) -> str | None:
    """Is the robot broken? Returns what's wrong (and how to fix it), or None if it's working.
    `today` holds the dates that count as today (scrape.py stamps its report with the runner's UTC date).
    Used by the last workflow step: a non-None answer turns the run red, so GitHub emails the owner."""
    if report.get("date") not in today:
        return (f"Today's deal refresh didn't finish (the latest report is from {report.get('date', 'never')}). "
                "Open this run's 'Scrape deals' step to see the error.")
    status = report.get("status_counts") or {}
    sites, read = sum(status.values()), status.get(ss.READ_OK, 0)
    if sites >= MANY_SITES and read * 100 < sites * FEW_READ_PERCENT:
        # normally about 80% load; next to none means the trouble is on the robot's side, not the restaurants'
        return (f"Almost no website could be read today ({read} of {sites}), so nothing new was picked up. That usually "
                "means GitHub's connection or the robot itself had trouble, not the restaurants. Deals already on the "
                "site are kept. If tomorrow's run is red too, open this run's 'Scrape deals' step to see the errors.")
    stopped = report.get("ai_stopped")
    if not stopped:
        return budget_ran_out_today(report)
    low = stopped.lower()
    if "401" in stopped or "x-api-key" in low or "authentication" in low or "llm_api_key" in low:
        fix = ("The AI key in GitHub isn't valid (it was probably replaced or deleted). Create a key at "
               "console.anthropic.com and save it as the LLM_API_KEY secret: repo Settings → Secrets and variables → Actions.")
    elif "credit" in low or "billing" in low or "quota" in low or "429" in stopped:
        fix = "The AI account is out of credit or over its limit. Add credit or raise the limit in the AI provider's console."
    else:
        fix = "The AI step kept failing the same way, so no new deals were read today."
    return f"{fix} Error: {stopped}. Deals already on the site are kept, but nothing new is being picked up."


def check_gate(which: list[cities.City]) -> None:
    problems = []
    for city in which:
        report = json.loads(city.report.read_text()) if city.report.exists() else {}
        problem = gate(report, {ds.now_in(city.timezone).date, ds_utc_date()})
        if problem:
            problems.append(f"{city.name}: {problem}")
    if problems:
        for p in problems:
            print(f"::error title=Foodish robot needs attention::{p}")
        sys.exit(1)
    spent = next((b for b in (month_budget(json.loads(c.report.read_text())) for c in which) if b and b["spent"]), None)
    if spent:  # the red run was the day it ran out; after that a yellow note on each run, no email
        print(f"::warning title=AI budget used up for {spent['month']}::{spent['used']:,} of {spent['limit']:,} AI calls "
              f"are used. Changed websites keep their old deals until {spent['resumes']} (or until MONTHLY_LLM_CALLS is raised).")
        print(f"Today's refresh ran for {', '.join(c.name for c in which)}, but nothing new was read: the month's AI budget is used up.")
        return
    print(f"Robot is healthy for {', '.join(c.name for c in which)}: today's refresh ran and the AI step worked.")


def budget_lines(report: dict) -> list[str]:
    """The month's AI budget for all cities: used up (and until when), or on course to run out early."""
    b = month_budget(report)
    if not b:
        return []
    line = f"- **AI budget, all cities ({b['month']}):** {b['used']:,} of {b['limit']:,} calls"
    if b["spent"]:
        return [line + f" · ⚠️ **used up: nothing new is read until {b['resumes']}**. Changed websites keep their old "
                       "deals. To read them sooner, raise the GitHub variable `MONTHLY_LLM_CALLS`."]
    try:  # at this month's pace so far, does it last?
        day = dt.date.fromisoformat(report["date"])
        first = day.replace(day=1)
        days_in_month = ((first + dt.timedelta(days=32)).replace(day=1) - first).days
        if report["date"][:7] == b["month"] and day.day >= 5 and b["used"] > 0:
            runs_out = -(-b["limit"] * day.day // b["used"])  # the day of the month the limit is reached, rounded up
            if runs_out <= days_in_month:
                line += (f" · ⚠️ at this pace it runs out around {runs_out} {day:%b}; after that nothing new is read "
                         f"until {b['resumes']}")
    except (KeyError, ValueError, TypeError):
        pass
    return [line]


# What the AI provider charges, in US dollars per million tokens: (input, output), by model name. List prices
# from Anthropic's pricing page, read on 24 Dec 2026, for prompts of up to 100,000 tokens. The robot's
# prompts are nowhere near that (scrape.py's MAX_CHARS caps a site's text at 14,000 characters). The model's
# thinking is billed as output and is already inside the output figure. A model that isn't listed here gets
# "price not known", never a guess.
LIST_PRICES = {"claude-haiku-5-5": (0.10, 0.50)}
# The same page's discounts and surcharge, as a share of the prices above (read on 27 Dec 2026; true for the
# model listed here). Input saved to the provider's cache for 5 minutes costs a quarter more, input read back
# from the cache a tenth, and everything bought through a batch half. They multiply: a cache read in a batch
# costs a twentieth.
CACHE_WRITE, CACHE_READ, BATCH = 1.25, 0.10, 0.50
INPUT_KINDS = ("input", "cache_write", "cache_read")   # llm.tokens_used: the three prices of what we send


def _tokens(used: dict, kind: str) -> int:
    """How many tokens of one kind a record holds, the ones bought through a batch included. A record from
    before caching and batches has only "input", "output" and "thinking": the rest count as none."""
    return int(used.get(kind) or 0) + int(used.get("batch_" + kind) or 0)


def dollars(used: dict, per_in: float, per_out: float) -> float:
    """One record of tokens in dollars, each kind at its own price."""
    def at_full_price(prefix):
        tin = (int(used.get(prefix + "input") or 0) + int(used.get(prefix + "cache_write") or 0) * CACHE_WRITE
               + int(used.get(prefix + "cache_read") or 0) * CACHE_READ)
        return tin * per_in + int(used.get(prefix + "output") or 0) * per_out
    return (at_full_price("") + at_full_price("batch_") * BATCH) / 1_000_000


def cost_words(by_model: dict) -> str:
    """{model: {"input": tokens, "output": tokens, ...}} in dollars at list price: "about $0.15", "under 1 cent",
    or "price not known for <model>" (both, when only some of the models have a known price)."""
    total, priced, not_known = 0.0, False, []
    for model, used in by_model.items():
        if model in LIST_PRICES:
            total += dollars(used, *LIST_PRICES[model])
            priced = True
        else:
            not_known.append(f"price not known for {model}")
    known = ["under 1 cent" if total < 0.01 else f"about ${total:,.2f}"] if priced else []
    return " and ".join(known + not_known)


def run_cost_lines(report: dict) -> list[str]:
    """What this run's AI calls used, in tokens and dollars. Nothing for a report from before tokens were
    written into it, or a run in which none were counted."""
    t = report.get("ai_tokens")
    try:
        int(t["input"]), int(t["output"])  # a record without these two isn't one
        tin, out, thinking = sum(_tokens(t, k) for k in INPUT_KINDS), _tokens(t, "output"), _tokens(t, "thinking")
        if tin + out <= 0:
            return []
        saved, read = _tokens(t, "cache_write"), _tokens(t, "cache_read")
        batch = sum(int(t.get("batch_" + k) or 0) for k in INPUT_KINDS + ("output",))
        return [f"- **AI use this run:** {tin:,} tokens in"
                + (f" ({read:,} of them read from the cache at a tenth of the price, {saved:,} saved to it)" if saved + read > 0 else "")
                + f", {out:,} out" + (f" ({thinking:,} of that thinking)" if thinking > 0 else "")
                + f" · {cost_words({str(t['model']): t})}"
                + (f" ({batch:,} of the tokens bought as a batch, at half price)" if batch > 0 else "")]
    except (TypeError, KeyError, ValueError, AttributeError):
        return []


def batch_lines(report: dict) -> list[str]:
    """How the run's AI reads went when they were sent together as a batch (LLM_BATCH=1; the report's
    "ai_batch"): how many the batch answered, how long it took, and how many had to be asked again one at a
    time. Nothing for a run without a batch."""
    b = report.get("ai_batch")
    try:
        if b.get("not_sent"):
            return [f"- **AI reads by batch:** ⚠️ the batch couldn't be sent today ({str(b['not_sent'])[:200]}), so all "
                    f"{int(b['sites']):,} sites were read one at a time, at the full price"]
        minutes, seconds = divmod(int(b["seconds"]), 60)
        line = (f"- **AI reads by batch (half price):** {int(b['answered']):,} of {int(b['sent']):,} answered in "
                + (f"{minutes} min {seconds} s" if minutes else f"{seconds} s"))
        if b.get("gave_up"):
            line += " · ⚠️ the wait ran out, so the batch was stopped"
        if int(b["fell_back"]) > 0:
            line += f" · {int(b['fell_back']):,} had no usable answer and were asked again one at a time, at the full price"
        if b.get("left"):
            line += " · ⚠️ the batch had not ended when the robot stopped waiting: what it used is not in today's cost, and is added on a later run once it is known"
        return [line]
    except (TypeError, KeyError, ValueError, AttributeError):
        return []


def month_cost_lines(ai_month: dict | None, by_model: dict | None) -> list[str]:
    """What the month's AI calls have cost so far, all cities together (by_model: the report's
    "ai_month_tokens"). Calls made before tokens were recorded (only in the month this went live) aren't in
    it, and the line says so. Nothing for an older report."""
    try:
        tokens = {m: t for m, t in by_model.items() if sum(_tokens(t, k) for k in INPUT_KINDS + ("output",)) > 0}
        # every recorded call, also those that used nothing (a request the provider turned away isn't billed)
        calls, used = sum(int(t["calls"]) for t in by_model.values()), int(ai_month["used"])
        if not tokens:
            return []
        which = (f"for {calls:,} calls (list price)" if calls >= used else
                 f"for {calls:,} of the month's {used:,} calls (the earlier ones were made before costs were recorded)")
        return [f"- **AI cost this month, all cities:** {cost_words(tokens)} {which}"]
    except (TypeError, KeyError, ValueError, AttributeError):
        return []


def summary(city: cities.City) -> list[str]:
    lines: list[str] = []
    report = json.loads(city.report.read_text()) if city.report.exists() else {}
    data = json.loads(city.deals.read_text()) if city.deals.exists() else {"deals": [], "restaurants": []}
    sites = report.get("sites", {})
    status = report.get("status_counts", {})
    total = sum(status.values()) or 1
    ok = status.get(ss.READ_OK, 0)

    lines.append(f"## Foodish daily check · {city.name} · {report.get('date', 'no run yet')}")
    lines.append("")
    lines.append(f"- **Published:** {len(data['deals'])} deals at {len(data['restaurants'])} locations")
    lines.append(f"- **Websites read:** {ok} of {total} ({ok * 100 // total}%)")
    lines.append(f"- **AI calls this run:** {report.get('ai_calls', 0)}" + (f" · ⚠️ stopped: {report['ai_stopped']}" if report.get("ai_stopped") else ""))
    lines += run_cost_lines(report)
    lines += batch_lines(report)
    # Per-site outcomes (pipeline/site_state.py). Older reports don't have them.
    oc = report.get("outcome_counts") or {}
    if oc:
        labels = [("unchanged", "unchanged"), ("extracted", "read by the AI"), ("no_deals", "no deals posted"),
                  ("unreachable", "unreachable today"), ("gone", "gone (deals removed)"),
                  ("blocked", "blocked or removed by request")]
        parts = [f"{oc[k]} {label}" for k, label in labels if oc.get(k)]
        lines.append(f"- **Sites:** {', '.join(parts) or 'none'}")
        waiting = {k: oc.get(k, 0) for k in ss.RETRY_TOMORROW}
        budget = month_budget(report)
        if any(waiting.values()):
            spent = bool(budget and budget["spent"])
            limit = "the month's AI budget is used up" if spent else "today's AI limit reached" if budget else "AI limit reached"
            why = {ss.DEFERRED_BUDGET: limit, ss.AI_ERROR: "AI error", ss.DEFERRED_AI_STOPPED: "AI stopped"}
            only_budget = not (waiting[ss.AI_ERROR] or waiting[ss.DEFERRED_AI_STOPPED])
            when = f"until {budget['resumes']}" if spent and only_budget else "for tomorrow"
            lines.append(f"- ⚠️ **Waiting {when} (old deals kept):** "
                         + ", ".join(f"{n} ({why.get(k, k)})" for k, n in waiting.items() if n))
        # deals whose website changed, or couldn't be read, since the robot last knew what it said
        not_seen = {k for k, v in sites.items() if v.get("outcome") not in ss.SEEN_TODAY}
        unsure = sum(1 for d in data["deals"] if str(d.get("id", "")).rpartition("-")[0] in not_seen)
        if unsure:
            lines.append(f"- **Deals not confirmed today:** {unsure} of {len(data['deals'])} come from websites that changed "
                         "or couldn't be read since the robot last read them (the app shows “May be out of date” after 30 days)")
        if oc.get(ss.DEFERRED_AI_BACKOFF):  # not a problem with the robot: a few pages the AI can't make sense of
            lines.append(f"- **Paused after an unreadable AI reply (old deals kept, tried again in a few days):** "
                         f"{oc[ss.DEFERRED_AI_BACKOFF]}")
        if oc.get(ss.DEFERRED_NOTHING_NEW):  # not a problem either: saves AI calls on pages that reshuffle daily
            lines.append(f"- **Read weekly, not daily (the page keeps changing but its deals don't; old deals kept):** "
                         f"{oc[ss.DEFERRED_NOTHING_NEW]}")
        known = {k for k, _ in labels} | set(ss.RETRY_TOMORROW) | {ss.DEFERRED_AI_BACKOFF, ss.DEFERRED_NOTHING_NEW}
        other = {k: n for k, n in oc.items() if n and k not in known}  # an outcome this summary doesn't know yet
        if other:
            lines.append(f"- **Other:** {', '.join(f'{n} {k}' for k, n in other.items())}")
    if city.cache.exists():  # scrape.py keeps monthly AI usage under "_usage"
        try:
            usage = json.loads(city.cache.read_text()).get("_usage", {})
            month, used = sorted(usage.items())[-1]
            lines.append(f"- **AI calls this month ({month}):** {used}")
        except Exception:  # noqa: BLE001
            pass
    # Cities run one after another, so an earlier city's report was written before the later ones made their
    # calls. "All cities" is the newest (highest) figure among the reports of this same run.
    newest, newest_tokens = report.get("ai_month"), report.get("ai_month_tokens")
    for other in cities.all_cities():
        try:
            theirs = json.loads(other.report.read_text())
            if (theirs["date"] == report["date"] and theirs["ai_month"]["month"] == newest["month"]
                    and theirs["ai_month"]["used"] > newest["used"]):
                newest, newest_tokens = theirs["ai_month"], theirs.get("ai_month_tokens")
        except (OSError, ValueError, KeyError, TypeError):  # no report yet, or one from before the budget was written in
            pass
    lines += budget_lines({**report, "ai_month": newest} if newest else report)
    lines += month_cost_lines(newest, newest_tokens)  # from the same newest report as the budget line above

    # Biggest losses: unreadable sites ranked by how many of the city's locations they cover
    failing = sorted(((v.get("locations", 0), k, v.get("status")) for k, v in sites.items()
                      if v.get("status") not in (ss.READ_OK, ss.READ_NEEDS_BROWSER, ss.READ_EMPTY_PAGE)), reverse=True)  # browser-only sites are listed below
    if failing:
        lines += ["", "### Chains we couldn't read (most locations first)", "", "| Site | Locations | Problem |", "| --- | --- | --- |"]
        lines += [f"| {k} | {n} | {s} |" for n, k, s in failing[:10]]

    # Readable sites whose pages show no text: they need RENDER_JS=1 (JavaScript-only sites)
    js_only = sorted(((v.get("locations", 0), k) for k, v in sites.items()
                      if v.get("status") in (ss.READ_NEEDS_BROWSER, ss.READ_EMPTY_PAGE) or (v.get("status") == ss.READ_OK and v.get("js_page") and not v.get("deal_chars"))), reverse=True)
    if js_only:
        lines += ["", f"**JavaScript-only sites with no readable text:** {', '.join(f'{k} ({n})' for n, k in js_only[:8])}. "
                      "The browser step reads these unless the GitHub variable `RENDER_JS` is `0`; if this list stays long, the browser couldn't render them either."]

    # Likely duplicates: a hand-added deal (data/manual_deals.json) that the robot now also finds on the website
    manual_path = city.manual_deals
    try:  # a hand-edited file: a slip in it must not cost the whole summary (scrape.py reports the slip)
        manual_ids = {m.get("id") for m in json.loads(manual_path.read_text()) if isinstance(m, dict)}
    except (OSError, ValueError, TypeError):
        manual_ids = set()
    names = {r["id"]: r.get("name", "") for r in data["restaurants"]}
    manual = [d for d in data["deals"] if d.get("id") in manual_ids]
    scraped = [d for d in data["deals"] if d.get("id") not in manual_ids]
    dupes = []
    for m in manual:
        for s_ in scraped:
            shared = set(m.get("restaurant_ids", [])) & set(s_.get("restaurant_ids", []))
            if not shared:
                continue
            same_days = set(m.get("days") or range(7)) & set(s_.get("days") or range(7))
            same_type = set(m.get("categories") or []) & set(s_.get("categories") or [])
            pm, ps = price_num(m.get("price")), price_num(s_.get("price"))
            close_title = difflib.SequenceMatcher(None, norm(m.get("title")), norm(s_.get("title"))).ratio() >= 0.7
            if same_days and same_type and ((pm is not None and pm == ps) or close_title):
                dupes.append(f"{names.get(next(iter(shared)), '?')}: your manual “{m.get('title')}” ({m.get('id')}) looks like the website's “{s_.get('title')}”")
    if dupes:
        lines += ["", "### Hand-added deals the robot now finds itself", ""] + [f"- {x}" for x in sorted(set(dupes))[:10]]
        lines.append(f"\nIf they match, delete the manual entry from `{manual_path.relative_to(ROOT)}` so the deal isn't listed twice.")
    return lines


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--gate"]
    if "--gate" in sys.argv:
        check_gate(cities.pick(args))
        return
    lines: list[str] = []
    for city in cities.pick(args):
        if not city.report.exists() and not city.deals.exists():
            lines += [f"## Foodish daily check · {city.name} · no run yet", "",
                      "This city's restaurants haven't been found yet. It starts on the next daily run.", ""]
            continue
        lines += summary(city) + [""]
    out = "\n".join(lines) + "\n"
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(out)
    print(out)


if __name__ == "__main__":
    main()
