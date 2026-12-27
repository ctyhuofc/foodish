"""The robot doesn't look healthier than it is (pipeline/scrape.py, site_state.py, health.py). No network, no AI.

Two things found in Dec 2026, while the month's AI budget was used up for two weeks:
- every deal's "last seen on their site" date still moved on each day, as long as the page merely loaded, so
  the app's "May be out of date" could never appear for the 667 deals nobody had re-read;
- every run kept its green tick, so nothing told the owner that no changed website was being read.
"""
import argparse
import io
import json
import os
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import health  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402
import site_state as ss  # noqa: E402

SITE = "https://wings.example/"
WINGS = "### PAGE: https://wings.example/\nWing Wednesday: 59¢ wings all day\nUpdated {day}"
WING_NIGHT = {"title": "Wing night", "price": "59¢", "days": ["Wed"], "quote": "Wing Wednesday: 59¢ wings all day", "source_url": SITE}


class FakeCity(unittest.TestCase):
    """run_city() over several days, with the website text, the AI and the budget faked."""
    def setUp(self):
        self.dir = ROOT / "data" / "_test_city"
        self.site = ROOT / "site" / "data" / "_test_city"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        base = cities.get("vancouver")
        self.city = cities.City(**{**base.__dict__, "id": "_test_city", "data_dir": "data/_test_city", "pages_dir": "_test_city/deals"})
        (self.dir / "restaurants.json").write_text(json.dumps([
            {"id": "osm-1", "name": "Wings", "lat": 49.28, "lng": -123.12, "address": "1 Main St", "website": SITE}]))
        self.asked = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.site, ignore_errors=True)

    def run_day(self, today, text="changed", found=(WING_NIGHT,), monthly="1000", used_elsewhere=0, ai_breaks=False, used=None):
        """One run. text: "changed" (new text today), "same" (as on the first day), or None (couldn't load).
        used: the tokens the AI's reply says it used."""
        page = None if text is None else WINGS.format(day="day one" if text == "same" else today)

        def fake_ai(name, url, text, **kw):
            self.asked.append(today)
            llm.requests_made += 1
            for k, n in (used or {}).items():
                llm.tokens_used[k] += n
            if ai_breaks:
                raise RuntimeError("HTTP 500 overloaded")
            return [dict(d) for d in found]

        def read(site, info):
            info["status"] = ss.READ_OK if page is not None else "timeout"
            return page
        with mock.patch.object(scrape, "read_site_once", read), mock.patch.object(scrape, "extract_deals", fake_ai), \
             mock.patch.object(scrape, "TODAY", today), mock.patch.object(scrape, "used_elsewhere", lambda city, month: used_elsewhere), \
             mock.patch.object(scrape, "tokens_elsewhere", lambda city, month: {}), \
             mock.patch.dict(os.environ, {"MAX_LLM_CALLS": "50", "MONTHLY_LLM_CALLS": monthly}), mock.patch("builtins.print"):
            scrape.run_city(self.city, argparse.Namespace(limit=0, workers=1, cities=[]))
        report = json.loads(self.city.report.read_text())
        deals = json.loads(self.city.deals.read_text())["deals"]
        return report["sites"]["wings.example"]["outcome"], [d.get("verified_at") for d in deals], report


class LastSeenOnTheirSite(FakeCity):
    def test_it_moves_on_when_the_ai_reads_the_site_or_the_page_is_the_same(self):
        self.assertEqual(self.run_day("2026-12-01")[:2], (ss.EXTRACTED, ["2026-12-01"]))
        self.assertEqual(self.run_day("2026-12-02", "same")[0], ss.EXTRACTED)       # the first-day text again: a change
        self.assertEqual(self.run_day("2026-12-03", "same")[:2], (ss.UNCHANGED, ["2026-12-03"]))
        self.assertEqual(self.run_day("2026-12-04", "same")[:2], (ss.UNCHANGED, ["2026-12-04"]))

    def test_it_stays_put_while_a_changed_page_waits_for_the_budget(self):
        """The Dec 2026 case: budget used up on the 16th, the page changes, the old deal is kept for two weeks."""
        self.run_day("2026-12-15")
        for day in ("2026-12-16", "2026-12-17", "2026-12-25", "2026-12-31"):
            outcome, seen, _ = self.run_day(day, monthly="1")   # 1 call allowed this month, already used
            self.assertEqual((outcome, seen), (ss.DEFERRED_BUDGET, ["2026-12-15"]), day)
        self.assertEqual(self.asked, ["2026-12-15"])
        self.assertEqual(self.run_day("2027-01-01")[:2], (ss.EXTRACTED, ["2027-01-01"]))  # a new month: read again

    def test_it_stays_put_when_the_site_cant_be_loaded(self):
        self.run_day("2026-12-15")
        self.assertEqual(self.run_day("2026-12-16", None)[:2], (ss.UNREACHABLE, ["2026-12-15"]))
        self.assertEqual(self.run_day("2026-12-17", None)[:2], (ss.UNREACHABLE, ["2026-12-15"]))

    def test_it_stays_put_when_the_ai_call_fails(self):
        self.run_day("2026-12-15")
        self.assertEqual(self.run_day("2026-12-16", ai_breaks=True)[:2], (ss.AI_ERROR, ["2026-12-15"]))

    def test_it_stays_put_between_weekly_reads(self):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
            self.assertEqual(self.run_day(day)[:2], (ss.EXTRACTED, [day]))
        for day in ("2026-12-05", "2026-12-10"):
            self.assertEqual(self.run_day(day)[:2], (ss.DEFERRED_NOTHING_NEW, ["2026-12-04"]), day)
        self.assertEqual(self.run_day("2026-12-11")[:2], (ss.EXTRACTED, ["2026-12-11"]))  # never more than a week behind

    def test_every_outcome_is_on_one_side_or_the_other(self):
        waiting = {ss.UNREACHABLE, ss.GONE, ss.BLOCKED, ss.DEFERRED_BUDGET, ss.AI_ERROR, ss.DEFERRED_AI_STOPPED,
                   ss.DEFERRED_AI_BACKOFF, ss.DEFERRED_NOTHING_NEW}
        self.assertEqual(set(ss.SEEN_TODAY), {ss.UNCHANGED, ss.EXTRACTED, ss.NO_DEALS})
        self.assertEqual(set(ss.SEEN_TODAY) | waiting, set(ss.OUTCOMES))  # a new outcome must be put on a side here

    def saved_before(self, **entry):
        (self.dir / "cache").mkdir()
        deal = {"title": "Wing night", "description": None, "price": "59¢", "price_unit": None, "days": [2], "start": None,
                "end": None, "categories": [], "valid_from": None, "valid_until": None, "dine_in_only": False,
                "applies_to": "all", "source_url": SITE}
        (self.dir / "cache" / "sites.json").write_text(json.dumps({"wings.example": {
            "hash": scrape.fingerprint(WINGS.format(day="day one")), "pv": llm.PROMPT_VERSION, "deals": [deal], **entry}}))

    def test_a_site_saved_the_old_way_starts_from_the_last_day_it_loaded(self):
        self.saved_before(ok_at="2026-12-20")       # no "seen_at" yet; its page has changed and it is waiting
        outcome, seen, _ = self.run_day("2026-12-21", monthly="0")
        self.assertEqual((outcome, seen), (ss.DEFERRED_BUDGET, ["2026-12-20"]))   # not today: nobody read it today
        self.assertEqual(self.run_day("2026-12-22", monthly="0")[1], ["2026-12-20"])  # and it doesn't creep forward
        self.assertEqual(json.loads(self.city.cache.read_text())["wings.example"]["ok_at"], "2026-12-22")  # "it loaded" still does

    def test_a_site_saved_the_old_way_and_unchanged_is_seen_today(self):
        self.saved_before(ok_at="2026-12-20")
        self.assertEqual(self.run_day("2026-12-21", "same", monthly="0")[:2], (ss.UNCHANGED, ["2026-12-21"]))

    def test_the_published_field_keeps_its_name(self):
        self.run_day("2026-12-01")
        deal = json.loads(self.city.deals.read_text())["deals"][0]
        self.assertIn("verified_at", deal)          # the live app reads it (staleNote in site/app.js)
        self.assertNotIn("seen_at", deal)
        self.assertRegex((ROOT / "site" / "app.js").read_text(), r"d\.verified_at")


class TheMonthsBudget(FakeCity):
    TODAY = {"2026-12-16"}

    def test_the_run_that_uses_the_last_of_it_turns_red_once(self):
        _, _, report = self.run_day("2026-12-16", monthly="12000", used_elsewhere=11999)
        self.assertEqual(report["ai_month"], {"month": "2026-12", "used": 12000, "limit": 12000, "run_limit": 50})
        msg = health.gate(report, self.TODAY)
        self.assertIn("12,000 of 12,000", msg)
        self.assertIn("until 1 Jan", msg)
        self.assertIn("MONTHLY_LLM_CALLS", msg)
        # the next day nothing can be read: no AI calls, so no second red run (and no daily email for two weeks)
        outcome, _, report = self.run_day("2026-12-17", monthly="12000", used_elsewhere=11999)
        self.assertEqual((outcome, report["ai_calls"]), (ss.DEFERRED_BUDGET, 0))
        self.assertIsNone(health.gate(report, {"2026-12-17"}))
        self.assertTrue(health.month_budget(report)["spent"])

    def test_a_normal_day_is_green(self):
        _, _, report = self.run_day("2026-12-16", monthly="12000", used_elsewhere=4000)
        self.assertIsNone(health.gate(report, self.TODAY))
        self.assertFalse(health.month_budget(report)["spent"])

    def test_todays_own_limit_is_not_the_months_budget(self):
        """MAX_LLM_CALLS (per city, per run) defers sites every day in a new city: that is not a broken robot."""
        report = {"date": "2026-12-16", "ai_calls": 400, "ai_stopped": None, "outcome_counts": {"deferred_budget": 900},
                  "ai_month": {"month": "2026-12", "used": 6000, "limit": 12000, "run_limit": 400}}
        self.assertIsNone(health.gate(report, self.TODAY))

    def test_a_broken_ai_key_is_still_reported_first(self):
        report = {"date": "2026-12-16", "ai_calls": 3, "ai_stopped": "HTTP 401 authentication_error: invalid x-api-key",
                  "ai_month": {"month": "2026-12", "used": 12000, "limit": 12000}}
        self.assertIn("LLM_API_KEY", health.gate(report, self.TODAY))

    def test_reports_from_before_this_are_read_as_before(self):
        for old in ({"date": "2026-12-16", "ai_calls": 5, "ai_stopped": None},
                    {"date": "2026-12-16", "ai_calls": 5, "ai_month": "lots"},
                    {"date": "2026-12-16", "ai_calls": 5, "ai_month": {"month": "soon", "used": 1, "limit": 1}},
                    {"date": "2026-12-16", "ai_calls": 5, "ai_month": {"month": "2026-12", "used": None, "limit": 9}}):
            self.assertIsNone(health.gate(old, self.TODAY), old)
            self.assertIsNone(health.month_budget(old), old)

    def test_when_reading_resumes(self):
        for month, first in (("2026-12", "1 Jan"), ("2027-01", "1 Feb"), ("2027-02", "1 Mar"), ("2028-02", "1 Mar")):
            self.assertEqual(health.month_budget({"ai_month": {"month": month, "used": 1, "limit": 9}})["resumes"], first)

    def test_no_limit_set_is_never_used_up(self):
        self.assertFalse(health.month_budget({"ai_month": {"month": "2026-12", "used": 0, "limit": 0}})["spent"])


class ADayNothingCouldBeRead(unittest.TestCase):
    TODAY = {"2026-12-16"}

    def report(self, ok, down, **more):
        return {"date": "2026-12-16", "ai_calls": 0, "ai_stopped": None, "status_counts": {"ok": ok, "timeout": down}, **more}

    def test_almost_no_website_loaded(self):
        for ok, down in ((0, 908), (3, 905), (200, 700)):
            msg = health.gate(self.report(ok, down), self.TODAY)
            self.assertIn(f"({ok} of {ok + down})", msg)
            self.assertIn("Deals already on the site are kept", msg)

    def test_an_ordinary_day_is_green(self):
        for ok, down in ((721, 174), (2297, 540), (3092, 1113), (500, 500), (230, 670)):   # the first three: 21 Dec 2026
            self.assertIsNone(health.gate(self.report(ok, down), self.TODAY), (ok, down))

    def test_a_tiny_or_brand_new_city_is_not_judged(self):
        self.assertIsNone(health.gate(self.report(0, 19), self.TODAY))
        self.assertIsNone(health.gate(self.report(0, 0), self.TODAY))
        self.assertIsNone(health.gate({"date": "2026-12-16"}, self.TODAY))

    def test_the_ai_failing_on_every_site_stops_and_turns_red_whatever_the_errors_say(self):
        """A connection that can't be made words its error differently each time (it names an internal address)."""
        b = ss.AIBreaker()
        for n in range(9):
            b.failure(f"HTTPSConnectionPool(host='api.example', port=443): Max retries exceeded (object at 0x7f{n:04x})")
            self.assertFalse(b.stopped, n)
        b.failure("HTTPSConnectionPool(host='api.example', port=443): Max retries exceeded (object at 0x7fffff)")
        self.assertTrue(b.stopped)
        self.assertIn("kept failing", health.gate(self.report(700, 200, ai_stopped=b.stopped_with), self.TODAY))

    def test_failures_spread_through_a_run_dont_stop_it(self):
        b = ss.AIBreaker()
        for n in range(40):
            for m in range(9):
                b.failure(f"odd reply {n}-{m}")
            b.success()
        self.assertFalse(b.stopped)


class TheSummary(FakeCity):
    def summary(self):
        return "\n".join(health.summary(self.city))

    def test_it_says_when_the_budget_is_used_up_and_until_when(self):
        self.run_day("2026-12-15", monthly="12000", used_elsewhere=11999)   # this read uses the last call
        self.run_day("2026-12-16", monthly="12000", used_elsewhere=11999)
        text = self.summary()
        self.assertIn("12,000 of 12,000 calls", text)
        self.assertIn("used up: nothing new is read until 1 Jan", text)
        self.assertIn("Waiting until 1 Jan (old deals kept):** 1 (the month's AI budget is used up)", text)
        self.assertIn("Deals not confirmed today:** 1 of 1", text)

    def test_it_warns_when_the_pace_wont_last_the_month(self):
        self.run_day("2026-12-10", monthly="12000", used_elsewhere=7499)   # 7,500 used in 10 days: gone on the 16th
        text = self.summary()
        self.assertIn("7,500 of 12,000 calls", text)
        self.assertIn("at this pace it runs out around 16 Dec", text)
        self.assertNotIn("used up", text)

    def test_a_pace_that_lasts_says_nothing_more(self):
        self.run_day("2026-12-10", monthly="12000", used_elsewhere=2999)   # 3,000 in 10 days: 9,300 by the 31st
        text = self.summary()
        self.assertIn("3,000 of 12,000 calls", text)
        self.assertNotIn("runs out", text)
        self.assertNotIn("Deals not confirmed today", text)   # everything was read today
        self.assertNotIn("Waiting", text)

    def test_no_pace_guess_in_the_first_days_of_a_month(self):
        self.run_day("2026-12-02", monthly="12000", used_elsewhere=1999)   # a first big read isn't a trend
        self.assertNotIn("runs out", self.summary())

    def test_todays_limit_is_worded_as_todays(self):
        self.run_day("2026-12-15")
        report = json.loads(self.city.report.read_text())
        report["outcome_counts"]["deferred_budget"] = 3
        self.city.report.write_text(json.dumps(report))
        self.assertIn("Waiting for tomorrow (old deals kept):** 3 (today's AI limit reached)", self.summary())

    def test_an_older_report_still_makes_a_summary(self):
        self.run_day("2026-12-15")
        report = json.loads(self.city.report.read_text())
        del report["ai_month"]
        report["outcome_counts"]["deferred_budget"] = 2
        self.city.report.write_text(json.dumps(report))
        text = self.summary()
        self.assertIn("2 (AI limit reached)", text)
        self.assertNotIn("AI budget, all cities", text)

    def test_every_city_of_one_run_shows_the_same_all_cities_total(self):
        # cities run one after another: the first one's report was written before the later ones made their calls
        self.run_day("2026-12-10", monthly="12000", used_elsewhere=2999)   # the last city of the run: 3,000 by now
        report = json.loads(self.city.report.read_text())
        first = cities.City(**{**self.city.__dict__, "id": "_test_first", "name": "First", "data_dir": "data/_test_city/first"})
        first.report.parent.mkdir(parents=True)
        first.report.write_text(json.dumps({**report, "ai_month": {**report["ai_month"], "used": 2600}}))
        with mock.patch.object(cities, "all_cities", lambda: [first, self.city]):
            for city in (first, self.city):
                text = "\n".join(health.summary(city))
                self.assertIn("AI budget, all cities (2026-12):** 3,000 of 12,000 calls", text, city.name)
            # a report left over from another day is not this run's figure
            first.report.write_text(json.dumps({**report, "date": "2026-12-09", "ai_month": {**report["ai_month"], "used": 9000}}))
            self.assertIn("3,000 of 12,000 calls", self.summary())


class WhatTheAICost(FakeCity):
    """The Summary says what the run and the month cost, in tokens and dollars (list price), not only in calls."""
    HAIKU = "claude-haiku-5-5"   # $0.10 per million tokens in, $0.50 per million out

    def summary_with(self, ai_tokens=None, tokens=None, used=None):
        """The Summary of a normal day, with the report's token figures set by hand."""
        self.run_day("2026-12-15", monthly="12000", used_elsewhere=2103)
        report = json.loads(self.city.report.read_text())
        report["ai_tokens"] = ai_tokens
        report["ai_month_tokens"] = tokens
        report["ai_month"]["used"] = used or report["ai_month"]["used"]
        self.city.report.write_text(json.dumps(report))
        return health.summary(self.city)

    def test_the_run_and_the_month_in_tokens_and_dollars(self):
        lines = self.summary_with(
            {"model": self.HAIKU, "input": 640_000, "output": 180_000, "thinking": 120_000},   # $0.064 + $0.09
            {self.HAIKU: {"calls": 2104, "input": 9_100_000, "output": 2_800_000, "thinking": 1_900_000}})  # $0.91 + $1.40
        run, month = "- **AI use this run:** 640,000 tokens in, 180,000 out (120,000 of that thinking) · about $0.15", \
                     "- **AI cost this month, all cities:** about $2.31 for 2,104 calls (list price)"
        self.assertIn(run, lines)
        self.assertIn(month, lines)
        self.assertTrue(lines[lines.index(run) - 1].startswith("- **AI calls this run:**"))   # right under the calls
        self.assertTrue(lines[lines.index(month) - 1].startswith("- **AI budget, all cities (2026-12):** 2,104 of 12,000 calls"))

    def test_dollars_for_plain_cached_and_batch_use(self):
        plain = {"input": 4_000_000, "output": 1_000_000, "thinking": 700_000}
        self.assertAlmostEqual(health.dollars(plain, 0.10, 0.50), 0.90)                    # $0.40 in + $0.50 out
        self.assertEqual(health.cost_words({self.HAIKU: plain}), "about $0.90")            # thinking is not added again
        cached = {"input": 2_700_000, "cache_write": 100_000, "cache_read": 1_200_000, "output": 1_000_000, "thinking": 0}
        self.assertAlmostEqual(health.dollars(cached, 0.10, 0.50), 0.27 + 0.0125 + 0.012 + 0.50)   # write 125%, read 10%
        self.assertEqual(health.cost_words({self.HAIKU: cached}), "about $0.79")
        batch = {"input": 0, "output": 0, "thinking": 0, **{"batch_" + k: n for k, n in cached.items()}}
        self.assertAlmostEqual(health.dollars(batch, 0.10, 0.50), (0.27 + 0.0125 + 0.012 + 0.50) / 2)   # half of everything
        self.assertEqual(health.cost_words({self.HAIKU: batch}), "about $0.40")
        both = {**plain, **{"batch_" + k: n for k, n in cached.items()}}
        self.assertAlmostEqual(health.dollars(both, 0.10, 0.50), 0.90 + 0.39725)

    def test_the_lines_say_what_came_from_the_cache_and_from_a_batch(self):
        used = {"input": 2_000, "cache_write": 1_300, "cache_read": 26_000, "output": 3_000, "thinking": 500,
                "batch_input": 600_000, "batch_cache_read": 260_000, "batch_output": 40_000, "batch_thinking": 10_000}
        lines = self.summary_with({"model": self.HAIKU, **used}, {self.HAIKU: {"calls": 2104, **used}})
        # in: 2,000 + 1,300 + 26,000 + 600,000 + 260,000; dollars: 0.0004765 + 0.0015 + (0.0626 + 0.02) / 2
        self.assertIn("- **AI use this run:** 889,300 tokens in (286,000 of them read from the cache at a tenth of the price, "
                      "1,300 saved to it), 43,000 out (10,500 of that thinking) · about $0.04 "
                      "(900,000 of the tokens bought as a batch, at half price)", lines)
        self.assertIn("- **AI cost this month, all cities:** about $0.04 for 2,104 calls (list price)", lines)

    def test_a_month_bought_only_through_batches_still_has_its_line(self):
        text = "\n".join(self.summary_with(tokens={self.HAIKU: {"calls": 2104, "input": 0, "output": 0, "thinking": 0,
                                                                 "batch_input": 9_100_000, "batch_output": 2_800_000}}))
        self.assertIn("- **AI cost this month, all cities:** about $1.16 for 2,104 calls (list price)", text)

    def test_the_month_this_went_live_says_which_calls_it_is_the_cost_of(self):
        text = "\n".join(self.summary_with(tokens={self.HAIKU: {"calls": 700, "input": 2_100_000, "output": 630_000, "thinking": 400_000}},
                                           used=12700))
        self.assertIn("- **AI cost this month, all cities:** about $0.53 for 700 of the month's 12,700 calls "
                      "(the earlier ones were made before costs were recorded)", text)
        self.assertNotIn("list price", text)

    def test_no_thinking_no_bracket_and_small_change_is_under_a_cent(self):
        text = "\n".join(self.summary_with({"model": self.HAIKU, "input": 3200, "output": 300, "thinking": 0},
                                           {self.HAIKU: {"calls": 2100, "input": 3200, "output": 300, "thinking": 0},
                                            "other": {"calls": 4, "input": 0, "output": 0, "thinking": 0}}))   # turned away: not billed
        self.assertIn("- **AI use this run:** 3,200 tokens in, 300 out · under 1 cent\n", text)
        self.assertIn("- **AI cost this month, all cities:** under 1 cent for 2,104 calls (list price)", text)

    def test_a_model_with_no_known_price_is_named_not_guessed(self):
        text = "\n".join(self.summary_with({"model": "grok-4", "input": 640_000, "output": 180_000, "thinking": 0},
                                           {self.HAIKU: {"calls": 2000, "input": 9_100_000, "output": 2_800_000, "thinking": 0},
                                            "grok-4": {"calls": 104, "input": 640_000, "output": 180_000, "thinking": 0}}))
        self.assertIn("- **AI use this run:** 640,000 tokens in, 180,000 out · price not known for grok-4\n", text)
        self.assertIn("- **AI cost this month, all cities:** about $2.31 and price not known for grok-4 for 2,104 calls (list price)", text)

    def test_no_tokens_counted_no_lines(self):
        for ai_tokens, tokens in ((None, None), ({"model": self.HAIKU, "input": 0, "output": 0, "thinking": 0}, {}),
                                  ("lots", {self.HAIKU: {"calls": 5, "input": 0, "output": 0, "thinking": 0}}), ({}, "lots"),
                                  ({"model": self.HAIKU, "input": 5, "output": 5, "cache_read": "some"}, {self.HAIKU: "lots"})):
            text = "\n".join(self.summary_with(ai_tokens, tokens))
            self.assertNotIn("AI use this run", text, (ai_tokens, tokens))
            self.assertNotIn("AI cost this month", text, (ai_tokens, tokens))
            self.assertIn("AI budget, all cities (2026-12):** 2,104 of 12,000 calls", text)

    def test_reports_and_caches_from_before_this_have_no_such_lines(self):
        self.summary_with()
        report = json.loads(self.city.report.read_text())
        del report["ai_tokens"], report["ai_month_tokens"]
        self.city.report.write_text(json.dumps(report))
        cache = json.loads(self.city.cache.read_text())
        cache.pop("_tokens", None)
        self.city.cache.write_text(json.dumps(cache))
        text = "\n".join(health.summary(self.city))
        self.assertIn("- **AI calls this run:** 1", text)
        self.assertIn("AI budget, all cities (2026-12):** 2,104 of 12,000 calls", text)
        self.assertNotIn("AI use this run", text)
        self.assertNotIn("AI cost this month", text)
        self.assertEqual(self.run_day("2026-12-16")[0], ss.EXTRACTED)   # and the next run reads on from that cache

    def test_a_run_carries_what_the_ai_used_into_the_summary(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "anthropic", "LLM_MODEL": ""}):
            self.run_day("2026-12-15", used={"input": 3200, "output": 900, "thinking": 600})
        text = "\n".join(health.summary(self.city))
        self.assertIn("- **AI use this run:** 3,200 tokens in, 900 out (600 of that thinking) · under 1 cent\n", text)
        self.assertIn("- **AI cost this month, all cities:** under 1 cent for 1 calls (list price)", text)

    def test_the_months_cost_comes_from_the_newest_report_of_the_run(self):
        # cities run one after another: the first one's report was written before the later ones made their calls
        self.summary_with(tokens={self.HAIKU: {"calls": 2104, "input": 9_100_000, "output": 2_800_000, "thinking": 0}})
        report = json.loads(self.city.report.read_text())
        first = cities.City(**{**self.city.__dict__, "id": "_test_first", "name": "First", "data_dir": "data/_test_city/first"})
        first.report.parent.mkdir(parents=True)
        first.report.write_text(json.dumps({**report, "ai_month": {**report["ai_month"], "used": 1500}, "ai_month_tokens": {
            self.HAIKU: {"calls": 1500, "input": 5_000_000, "output": 1_000_000, "thinking": 0}}}))
        with mock.patch.object(cities, "all_cities", lambda: [first, self.city]):
            for city in (first, self.city):
                self.assertIn("- **AI cost this month, all cities:** about $2.31 for 2,104 calls (list price)",
                              health.summary(city), city.name)


class TheLastStepOfTheRun(FakeCity):
    def gate(self):
        out = io.StringIO()
        code = 0
        with mock.patch.object(health.ds, "now_in", lambda tz=None: mock.Mock(date=json.loads(self.city.report.read_text())["date"])), \
                redirect_stdout(out):
            try:
                health.check_gate([self.city])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_red_on_the_day_then_a_yellow_note(self):
        self.run_day("2026-12-16", monthly="12000", used_elsewhere=11999)
        code, out = self.gate()
        self.assertEqual(code, 1)
        self.assertIn("::error title=Foodish robot needs attention::", out)
        self.run_day("2026-12-17", monthly="12000", used_elsewhere=11999)
        code, out = self.gate()
        self.assertEqual(code, 0)
        self.assertIn("::warning title=AI budget used up for 2026-12::", out)
        self.assertNotIn("Robot is healthy", out)   # it isn't claimed to be reading anything

    def test_green_and_quiet_on_a_normal_day(self):
        self.run_day("2026-12-16", monthly="12000", used_elsewhere=100)
        code, out = self.gate()
        self.assertEqual(code, 0)
        self.assertIn("Robot is healthy", out)
        self.assertNotIn("::warning", out)


if __name__ == "__main__":
    unittest.main()
