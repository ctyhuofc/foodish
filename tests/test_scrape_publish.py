"""Runs the scraper's whole per-city path, including publishing deals.json, with no network or AI.

A city whose only restaurant has no website and one hand-added deal goes through every step of
run_city() and must produce a valid deals file. (A NameError in the publish step once crashed every city.)
"""
import argparse
import json
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import scrape  # noqa: E402


class PublishStep(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "data" / "_test_city"
        self.site = ROOT / "site" / "data" / "_test_city"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        (self.dir / "restaurants.json").write_text(json.dumps(
            [{"id": "osm-1", "name": "Test Diner", "lat": 43.65, "lng": -79.38, "address": "1 Test St", "website": ""}]))
        (self.dir / "manual_deals.json").write_text(json.dumps([{
            "id": "t1", "brand": "Test Diner", "restaurant": "Test Diner", "title": "Half-price wings",
            "price": "50% off", "days": [3], "start": None, "end": None, "categories": ["wings"],
            "locations": [{"lat": 43.65, "lng": -79.38, "address": "1 Test St"}]}]))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.site, ignore_errors=True)

    def run_for(self, tz, dst):
        base = cities.get("toronto")
        city = cities.City(**{**base.__dict__, "id": "_test_city", "timezone": tz, "observes_dst": dst,
                              "data_dir": "data/_test_city", "pages_dir": "_test_city/deals"})
        scrape.run_city(city, argparse.Namespace(limit=0, workers=1, cities=[]))
        return json.loads(city.deals.read_text())

    def test_publishes_a_valid_file_for_a_city_that_changes_clocks(self):
        out = self.run_for("America/Toronto", True)
        self.assertEqual(out["observes_dst"], True)
        self.assertIn(out["utc_offset_hours"], (-5, -4))
        self.assertEqual([d["title"] for d in out["deals"]], ["Half-price wings"])
        self.assertTrue((self.site / "deals.json").exists())

    def test_a_website_that_breaks_the_reader_is_skipped_and_the_city_still_publishes(self):
        (self.dir / "restaurants.json").write_text(json.dumps(
            [{"id": "osm-1", "name": "Test Diner", "lat": 43.65, "lng": -79.38, "address": "1 Test St",
              "website": "http://testdiner.example/"}]))
        def broken(site, info):
            raise ValueError("Invalid IPv6 URL")  # e.g. a link like http://[oops on the page
        real, scrape.read_site_once = scrape.read_site_once, broken
        try:
            out = self.run_for("America/Edmonton", False)
        finally:
            scrape.read_site_once = real
        self.assertEqual([d["title"] for d in out["deals"]], ["Half-price wings"])
        report = json.loads((self.dir / "cache" / "report.json").read_text())
        self.assertEqual(report["sites"]["testdiner.example"]["status"], "error: ValueError")

    def test_a_deal_ending_today_on_the_city_clock_is_kept_on_an_evening_run(self):
        # On an evening run the runner's UTC date is already tomorrow; the deal's last day is today in the city.
        import datetime as dt
        import deal_state as ds
        city_today = ds.now_in("America/Edmonton").date
        tomorrow = (dt.date.fromisoformat(city_today) + dt.timedelta(days=1)).isoformat()
        manual = json.loads((self.dir / "manual_deals.json").read_text())
        manual[0]["valid_until"] = city_today
        (self.dir / "manual_deals.json").write_text(json.dumps(manual))
        real, scrape.TODAY = scrape.TODAY, tomorrow
        try:
            out = self.run_for("America/Edmonton", False)
        finally:
            scrape.TODAY = real
        self.assertEqual([d["title"] for d in out["deals"]], ["Half-price wings"])

    def test_publishes_a_valid_file_for_a_fixed_clock_city(self):
        out = self.run_for("America/Edmonton", False)
        self.assertEqual((out["observes_dst"], out["utc_offset_hours"]), (False, -6))


class PublishingSavedDeals(unittest.TestCase):
    """site_deals(): the published copy of a deal the robot saved earlier (no reading, no AI)."""
    def publish(self, **times):
        sites = scrape.group_sites([{"id": "osm-1", "name": "Sector 7", "lat": 49.28, "lng": -123.12, "address": "1 Main St",
                                     "website": "https://sector7.example/"}])
        saved = {"title": "Tuesday all-day happy hour", "days": [2], "applies_to": "all", **times}
        cache = {"sector7.example": {"ok_at": "2026-12-22", "deals": [saved]}}
        return scrape.site_deals(sites, cache, "2026-12-22", ["Vancouver"])[0][0]

    def test_all_day_saved_as_from_midnight_is_published_as_all_day(self):
        # "Happy Hour runs all day on Tuesdays", which the AI wrote as start 00:00 with no end: the app showed
        # it as ON NOW "until close" from the first minute of Tuesday, when the place is shut.
        import deal_state as ds
        d = self.publish(start="00:00", end=None)
        self.assertEqual((d["start"], d["end"]), (None, None))
        self.assertEqual(ds.deal_state(d, ds.moment_from_local("2026-12-22T04:00")), ds.ALL_DAY)  # a Tuesday, 4 am

    def test_a_deal_from_midnight_to_a_stated_time_is_left_alone(self):
        d = self.publish(start="00:00", end="02:00")  # Toronto's "midnight to 2 am dollar dogs" is a real midnight deal
        self.assertEqual((d["start"], d["end"]), ("00:00", "02:00"))


if __name__ == "__main__":
    unittest.main()
