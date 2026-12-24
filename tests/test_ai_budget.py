"""AI calls that bought nothing (pipeline/scrape.py, pipeline/site_state.py). No network, no AI.

In Nov and Dec 2026 the monthly AI budget ran out mid-month, and from then on no changed website was read.
About 240 sites were being sent to the AI every single day: ordering sites show their "Best sellers" in a
new order on each visit, so the page looked changed, and the AI answered "no deals" every time.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402
import site_state as ss  # noqa: E402

MENU = "### PAGE: https://pho.example/\nBest sellers:\nRare Beef Pho\n$19.24\nChicken Satay Sub\n$10.24\nOnion Cake\n$7.75"
SHUFFLED = "### PAGE: https://pho.example/\nBest sellers:\nOnion Cake\n$7.75\nRare Beef Pho\n$19.24\nChicken Satay Sub\n$10.24"
WINGS = "### PAGE: https://wings.example/\nWing Wednesday: 59¢ wings all day\nUpdated {day}"


class Fingerprint(unittest.TestCase):
    def test_the_same_lines_in_another_order_are_not_a_change(self):
        self.assertEqual(scrape.fingerprint(MENU), scrape.fingerprint(SHUFFLED))
        self.assertEqual(scrape.fingerprint(MENU), scrape.fingerprint(MENU.replace("\n", "\n\n  ")))

    def test_a_changed_or_added_line_is_a_change(self):
        self.assertNotEqual(scrape.fingerprint(MENU), scrape.fingerprint(MENU.replace("$7.75", "$8.25")))
        self.assertNotEqual(scrape.fingerprint(MENU), scrape.fingerprint(MENU + "\nWing Wednesday: 59¢ wings"))
        self.assertNotEqual(scrape.fingerprint(MENU), scrape.fingerprint(MENU + "\n$7.75"))  # a line shown twice

    def test_an_odd_character_on_the_page_doesnt_stop_the_city(self):
        self.assertTrue(scrape.fingerprint("Wing Wednesday special \ud800 $5 wings").startswith("v2:"))

    def test_a_fingerprint_saved_the_old_way_is_swapped_not_paid_for_again(self):
        old = hashlib.sha256(MENU.encode()).hexdigest()
        entry = {"hash": old, "pv": 7, "deals": [], "ai_fail": {"hash": old, "pv": 7}}
        scrape.keep_fingerprint(entry, MENU, scrape.fingerprint(MENU))
        self.assertEqual(entry["hash"], scrape.fingerprint(MENU))
        self.assertEqual(entry["ai_fail"]["hash"], scrape.fingerprint(MENU))

    def test_an_old_fingerprint_of_other_text_is_left_alone(self):
        entry = {"hash": hashlib.sha256(b"yesterday's text").hexdigest()}
        scrape.keep_fingerprint(entry, MENU, scrape.fingerprint(MENU))
        self.assertEqual(entry["hash"], hashlib.sha256(b"yesterday's text").hexdigest())  # still a change: the AI reads it


class Runs(unittest.TestCase):
    """run_city() over several days, with the website text and the AI faked."""
    def setUp(self):
        self.dir = ROOT / "data" / "_test_city"
        self.site = ROOT / "site" / "data" / "_test_city"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        base = cities.get("vancouver")
        self.city = cities.City(**{**base.__dict__, "id": "_test_city", "data_dir": "data/_test_city", "pages_dir": "_test_city/deals"})
        self.restaurants([{"id": "osm-1", "name": "Pho Place", "lat": 49.28, "lng": -123.12, "address": "1 Main St",
                           "website": "https://pho.example/"}])
        self.asked = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.site, ignore_errors=True)

    def restaurants(self, rows):
        (self.dir / "restaurants.json").write_text(json.dumps(rows))

    def run_day(self, today, pages, found=(), workers=1):
        """One run. pages: website address -> its text today. found: website address -> the deals the AI gives."""
        def fake_ai(name, url, text, **kw):
            self.asked.append((today, url))
            llm.requests_made += 1
            return [dict(d) for d in (found.get(url, []) if isinstance(found, dict) else found)]
        with mock.patch.object(scrape, "read_site_once", lambda site, info: info.update(status=ss.READ_OK) or pages[site]), \
             mock.patch.object(scrape, "extract_deals", fake_ai), mock.patch.object(scrape, "TODAY", today), \
             mock.patch.object(scrape, "used_elsewhere", lambda city, month: 0), \
             mock.patch.dict(os.environ, {"MAX_LLM_CALLS": "50", "MONTHLY_LLM_CALLS": "1000"}), \
             mock.patch("builtins.print"):
            scrape.run_city(self.city, argparse.Namespace(limit=0, workers=workers, cities=[]))
        report = json.loads(self.city.report.read_text())
        return ({k: v["outcome"] for k, v in report["sites"].items()}, json.loads(self.city.cache.read_text()),
                json.loads(self.city.deals.read_text())["deals"])

    def test_a_reshuffled_best_sellers_list_is_read_once(self):
        outcomes, _, _ = self.run_day("2026-12-01", {"https://pho.example/": MENU})
        self.assertEqual(outcomes, {"pho.example": ss.EXTRACTED})
        for day, text in (("2026-12-02", SHUFFLED), ("2026-12-03", MENU), ("2026-12-04", SHUFFLED)):
            outcomes, _, _ = self.run_day(day, {"https://pho.example/": text})
            self.assertEqual(outcomes, {"pho.example": ss.UNCHANGED}, day)
        self.assertEqual(len(self.asked), 1)

    def test_switching_to_the_new_fingerprint_costs_no_ai_calls(self):
        (self.dir / "cache").mkdir()
        saved = {"pho.example": {"hash": hashlib.sha256(MENU.encode()).hexdigest(), "pv": llm.PROMPT_VERSION, "ok_at": "2026-11-30", "deals": []}}
        (self.dir / "cache" / "sites.json").write_text(json.dumps(saved))
        outcomes, cache, _ = self.run_day("2026-12-01", {"https://pho.example/": MENU})
        self.assertEqual((outcomes, self.asked), ({"pho.example": ss.UNCHANGED}, []))
        self.assertEqual(cache["pho.example"]["hash"], scrape.fingerprint(MENU))

    WING_NIGHT = {"title": "Wing night", "price": "59¢", "days": ["Wed"], "quote": "Wing Wednesday: 59¢ wings all day", "source_url": "https://wings.example/"}

    def wings_day(self, day, found=None):
        self.restaurants([{"id": "osm-1", "name": "Wings", "lat": 49.28, "lng": -123.12, "address": "1 Main St", "website": "https://wings.example/"}])
        return self.run_day(day, {"https://wings.example/": WINGS.format(day=day)}, [self.WING_NIGHT] if found is None else found)

    def test_a_page_that_changes_daily_with_nothing_new_is_read_weekly(self):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):  # first read, then 3 with nothing new
            outcomes, cache, deals = self.wings_day(day)
            self.assertEqual(outcomes, {"wings.example": ss.EXTRACTED}, day)
        self.assertEqual(cache["wings.example"]["quiet"], {"pv": llm.PROMPT_VERSION, "count": 3, "until": "2026-12-11"})
        for day in ("2026-12-05", "2026-12-08", "2026-12-10"):
            outcomes, _, deals = self.wings_day(day)
            self.assertEqual(outcomes, {"wings.example": ss.DEFERRED_NOTHING_NEW}, day)
            self.assertEqual([d["title"] for d in deals], ["Wing night"])  # its deal stays on Foodish meanwhile
        self.assertEqual(len(self.asked), 4)
        outcomes, cache, _ = self.wings_day("2026-12-11")  # the week is over: one read, still nothing new, another week
        self.assertEqual(outcomes, {"wings.example": ss.EXTRACTED})
        self.assertEqual(cache["wings.example"]["quiet"]["until"], "2026-12-18")
        self.assertEqual(self.wings_day("2026-12-12")[0], {"wings.example": ss.DEFERRED_NOTHING_NEW})
        self.assertEqual(len(self.asked), 5)  # 5 AI calls in 12 days, not 12

    def test_a_site_with_no_deals_that_changes_daily_is_read_weekly_too(self):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            self.assertEqual(self.wings_day(day, found=[])[0], {"wings.example": ss.EXTRACTED}, day)
        for day in ("2026-12-04", "2026-12-09"):
            self.assertEqual(self.wings_day(day, found=[])[0], {"wings.example": ss.DEFERRED_NOTHING_NEW}, day)
        self.assertEqual(len(self.asked), 3)

    def test_a_site_with_no_deals_waits_7_then_14_then_28_days_and_never_more(self):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            self.assertEqual(self.wings_day(day, found=[])[0], {"wings.example": ss.EXTRACTED}, day)
        for last_day_waiting, read_on in (("2026-12-09", "2026-12-10"), ("2026-12-23", "2026-12-24"), ("2027-01-20", "2027-01-21"),
                                          ("2027-02-17", "2027-02-18")):
            self.assertEqual(self.wings_day(last_day_waiting, found=[])[0], {"wings.example": ss.DEFERRED_NOTHING_NEW}, last_day_waiting)
            self.assertEqual(self.wings_day(read_on, found=[])[0], {"wings.example": ss.EXTRACTED}, read_on)
        self.assertEqual(len(self.asked), 7)  # 7 AI calls in 80 days, not 14
        report = json.loads(self.city.report.read_text())["sites"]["wings.example"]
        self.assertEqual(report["weekly_until"], "2027-03-18")  # the report's name for "paused until", whatever the wait

    def test_a_read_that_finds_something_new_starts_the_count_again(self):
        self.wings_day("2026-12-01")
        self.wings_day("2026-12-02")
        self.wings_day("2026-12-03")
        cheaper = {**self.WING_NIGHT, "price": "49¢", "quote": "Wing Wednesday: 49¢ wings all day"}
        text = {"https://wings.example/": "### PAGE: https://wings.example/\nWing Wednesday: 49¢ wings all day"}
        _, cache, deals = self.run_day("2026-12-04", text, [cheaper])
        self.assertNotIn("quiet", cache["wings.example"])
        self.assertEqual([d["price"] for d in deals], ["49¢"])

    def specials_day(self, day, first):
        """A pizza place with a special for each day of the week, and a date on its page. The robot keeps six
        deals of a site; the AI lists the seven starting from a different day on each read."""
        week = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        lines = [f"{name} special: large slice and a drink ${6 + n}.95" for n, name in enumerate(week)]
        found = [{"title": f"{name} special", "price": f"${6 + n}.95", "days": [name], "quote": lines[n], "source_url": "https://wings.example/"}
                 for n, name in enumerate(week)]
        self.restaurants([{"id": "osm-1", "name": "Wings", "lat": 49.28, "lng": -123.12, "address": "1 Main St", "website": "https://wings.example/"}])
        text = "### PAGE: https://wings.example/\n" + "\n".join(lines) + f"\nUpdated {day}"
        return self.run_day(day, {"https://wings.example/": text}, found[first:] + found[:first])

    def test_seven_daily_specials_with_a_different_six_each_read_are_read_weekly(self):
        # The shape of the problem: seven specials, and a different six of them in each answer. (Classico Louie's
        # Pizza, Toronto, had this shape in Dec 2026 but is still read daily: its answers differ in their dates too.)
        for first, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05")):
            outcomes, cache, deals = self.specials_day(day, first)  # all new; Sunday is new; then 3 with nothing new
            self.assertEqual((outcomes, len(deals)), ({"wings.example": ss.EXTRACTED}, 6), day)
        self.assertEqual(cache["wings.example"]["quiet"], {"pv": llm.PROMPT_VERSION, "count": 3, "until": "2026-12-12"})
        for first, day in enumerate(("2026-12-06", "2026-12-09", "2026-12-11"), 5):
            outcomes, _, deals = self.specials_day(day, first)
            self.assertEqual((outcomes, len(deals)), ({"wings.example": ss.DEFERRED_NOTHING_NEW}, 6), day)
        self.assertEqual(len(self.asked), 5)

    def test_a_site_saved_before_the_robot_remembered_deals_is_paused_too(self):
        self.specials_day("2026-12-01", 0)
        saved = json.loads(self.city.cache.read_text())
        saved["wings.example"].pop("known", None)  # as every site's entry was when this went live
        self.city.cache.write_text(json.dumps(saved))
        for first, day in enumerate(("2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"), 1):
            self.assertEqual(self.specials_day(day, first)[0], {"wings.example": ss.EXTRACTED}, day)
        self.assertEqual(self.specials_day("2026-12-06", 5)[0], {"wings.example": ss.DEFERRED_NOTHING_NEW})

    def test_deals_vanishing_from_a_site_that_had_them_is_never_nothing_new(self):
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            self.wings_day(day)
        _, cache, deals = self.wings_day("2026-12-04", found=[])  # would have been the 3rd read with nothing new
        self.assertNotIn("quiet", cache["wings.example"])
        self.assertEqual(deals, [])
        self.assertEqual(self.wings_day("2026-12-05")[0], {"wings.example": ss.EXTRACTED})  # read again the next day

    def test_a_restaurant_groups_website_is_read_per_restaurant_and_keeps_its_saved_deals(self):
        coast, glowbal = "https://www.glowbalgroup.com/coast", "https://www.glowbalgroup.com/glowbal"
        self.restaurants([
            {"id": "c", "name": "Coast Restaurant", "lat": 49.28, "lng": -123.12, "address": "1054 Alberni Street", "website": coast},
            {"id": "g", "name": "Glowbal", "lat": 49.28, "lng": -123.12, "address": "590 West Georgia Street", "website": glowbal}])
        pages = {coast: f"### PAGE: {coast}\nLobster Nights: three courses for $68", glowbal: f"### PAGE: {glowbal}\nSteak night: $40 striploin"}
        lobster = {"title": "Lobster Nights", "description": None, "price": "$68", "price_unit": None, "days": [0, 1], "start": None, "end": None,
                   "categories": [], "valid_from": None, "valid_until": None, "dine_in_only": False, "applies_to": "all", "source_url": coast}
        (self.dir / "cache").mkdir()
        (self.dir / "cache" / "sites.json").write_text(json.dumps({"glowbalgroup.com": {  # saved before: one entry for the whole group
            "hash": hashlib.sha256(pages[coast].encode()).hexdigest(), "pv": llm.PROMPT_VERSION, "ok_at": "2026-12-19", "deals": [lobster]}}))
        steak = {"title": "Steak night", "price": "$40", "days": ["Thu"], "quote": "Steak night: $40 striploin", "source_url": glowbal}
        outcomes, cache, deals = self.run_day("2026-12-20", pages, {glowbal: [steak]}, workers=4)
        self.assertEqual(outcomes, {"glowbalgroup.com+coastrestaurant": ss.UNCHANGED, "glowbalgroup.com+glowbal": ss.EXTRACTED})
        self.assertEqual(self.asked, [("2026-12-20", glowbal)])  # Coast's page hasn't changed: its deals are kept, not paid for again
        self.assertNotIn("glowbalgroup.com", cache)
        self.assertEqual({d["title"]: d["restaurant_ids"] for d in deals}, {"Lobster Nights": ["c"], "Steak night": ["g"]})


if __name__ == "__main__":
    unittest.main()
