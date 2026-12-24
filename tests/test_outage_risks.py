"""One bad input must not take the daily run, a city, or a restaurant's deals down (pipeline/scrape.py,
pipeline/discover.py). No network, no browser, no AI.

Each class is one way it could happen, found in Dec 2026:
  a page that hangs the run · a character that empties the published file · a slip in a hand-edited file ·
  a site that came back but stayed empty · a read that was only partly there · an Overture outage ·
  a specials page that never reached the AI.
"""
import argparse
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import discover  # noqa: E402
import health  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402
import site_state as ss  # noqa: E402

DAY = dt.date.today()  # run_city compares saved dates with the real date ("gone after 14 days")
day = lambda n=0: (DAY + dt.timedelta(days=n)).isoformat()  # noqa: E731

WINGS = "### PAGE: https://wings.example/\nWing Wednesday: 59¢ wings all day"
WING_NIGHT = {"title": "Wing night", "price": "59¢", "days": ["Wed"], "quote": "Wing Wednesday: 59¢ wings all day",
              "source_url": "https://wings.example/"}
HOME = "<html><body>" + "<p>Welcome to Wing Place in Edmonton, wings and beer all week long.</p>" * 6 + "{more}</body></html>"


class CityRuns(unittest.TestCase):
    """run_city() with the website and the AI faked (the same set-up as tests/test_ai_budget.py)."""
    def setUp(self):
        self.dir = ROOT / "data" / "_test_city"
        self.site = ROOT / "site" / "data" / "_test_city"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        base = cities.get("edmonton")
        self.city = cities.City(**{**base.__dict__, "id": "_test_city", "data_dir": "data/_test_city", "pages_dir": "_test_city/deals"})
        (self.dir / "restaurants.json").write_text(json.dumps([
            {"id": "osm-1", "name": "Wings", "lat": 53.54, "lng": -113.49, "address": "1 Main St", "website": "https://wings.example/"}]))
        self.asked = []
        scrape.MANUAL_PROBLEMS.clear()
        self.addCleanup(scrape.MANUAL_PROBLEMS.clear)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.site, ignore_errors=True)

    def save_cache(self, entry):
        (self.dir / "cache").mkdir(exist_ok=True)
        (self.dir / "cache" / "sites.json").write_text(json.dumps({"wings.example": entry}))

    def run_day(self, today=None, text=WINGS, found=(WING_NIGHT,), status=ss.READ_OK, facts=None):
        """One run. text=None: the site couldn't be read (status says why). facts: what the reader noted."""
        def read(site, info):
            info.update(status=status, **(facts or {}))
            return text
        def fake_ai(name, url, page, **kw):
            self.asked.append(url)
            llm.requests_made += 1
            return [dict(d) for d in found]
        with mock.patch.object(scrape, "read_site_once", read), mock.patch.object(scrape, "extract_deals", fake_ai), \
             mock.patch.object(scrape, "TODAY", today or day()), mock.patch.object(scrape, "used_elsewhere", lambda city, month: 0), \
             mock.patch.dict(os.environ, {"MAX_LLM_CALLS": "50", "MONTHLY_LLM_CALLS": "1000"}), mock.patch("builtins.print"):
            scrape.run_city(self.city, argparse.Namespace(limit=0, workers=1, cities=[]))
        return self.outcome(), self.cache(), json.loads(self.city.deals.read_text())["deals"]

    def outcome(self):
        return json.loads(self.city.report.read_text())["sites"]["wings.example"]["outcome"]

    def cache(self):
        return json.loads(self.city.cache.read_text())


class APageThatHangsTheRun(unittest.TestCase):
    def read(self, html):
        with mock.patch.object(scrape, "get", lambda url: html), mock.patch.object(scrape.time, "sleep", lambda s: None):
            started = time.perf_counter()
            text = scrape.read_site("https://wingplace.ca/", {})
            return text, time.perf_counter() - started

    def test_a_number_followed_by_a_very_long_run_of_spaces(self):
        # 40,000 spaces took 38 seconds, and the time grew with the square: a full-size page would never finish
        html = HOME.format(more="<p>Mon-Fri 3-6pm</p><p>5" + " " * 300_000 + "x</p><p>beer 5</p><p>wine 7</p>")
        text, seconds = self.read(html)
        self.assertLess(seconds, 5)
        self.assertIn("Mon-Fri 3-6pm", text)

    def test_the_patterns_alone_stay_quick(self):
        for pattern in (scrape.TIME_WINDOW, scrape.PRICE, scrape.DEAL_WORDS):
            for text in ("5" + " " * 200_000 + "x", "3-6pm " + "5 " * 100_000, "a hour" + " " * 200_000 + "x", ("5" + " " * 300) * 600):
                started = time.perf_counter()
                pattern.search(text)
                self.assertLess(time.perf_counter() - started, 2, (pattern.pattern[:30], text[:12]))

    def test_time_windows_are_still_found(self):
        for line in ("3-6pm", "3 - 6 pm", "3pm – 6pm", "15:00–18:00", "2 TO 7", "9 to close", "Mon-Fri 3 pm until 6 pm"):
            self.assertTrue(scrape.TIME_WINDOW.search(line), line)
        lines = ["Bar menu", "Monday to Friday   3  -  6", "beer 5", "wine 7"]  # odd spacing is still read
        self.assertEqual(scrape.deal_windows(lines), [(0, 4)])

    def test_a_paragraph_is_not_searched_as_a_menu_line(self):
        self.assertEqual(scrape._menu_line("x" * 5000), "")
        self.assertEqual(scrape._menu_line("beer   5"), "beer 5")

    def test_a_page_cant_pick_an_encoding_that_isnt_for_text(self):
        self.assertEqual(scrape.as_text("Wing night café".encode(), "punycode"), "Wing night café")  # hours on a big page
        self.assertEqual(scrape.as_text(b"wings \\ud800", "unicode_escape"), "wings \\ud800")     # not turned into the character
        self.assertEqual(scrape.as_text("café".encode("latin-1"), "ISO-8859-1"), "café")
        self.assertEqual(scrape.as_text("café".encode("cp1252"), "windows-1252"), "café")
        self.assertEqual(scrape.as_text("寿司".encode("shift_jis"), "Shift_JIS"), "寿司")


class ACharacterThatCantBeSaved(CityRuns):
    def test_a_file_is_replaced_whole_or_not_at_all(self):
        path = self.dir / "deals.json"
        path.write_text('{"deals": ["yesterday"]}')
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                scrape.write_whole(path, '{"deals": []}')
        self.assertEqual(path.read_text(), '{"deals": ["yesterday"]}')  # yesterday's file is still there, whole
        scrape.write_whole(path, '{"deals": ["today"]}')
        self.assertEqual(json.loads(path.read_text()), {"deals": ["today"]})
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_half_an_emoji_is_saved_as_its_code_not_a_crash(self):
        path = self.dir / "x.json"
        scrape.write_whole(path, json.dumps({"title": "Wing night \ud83d"}, ensure_ascii=False))
        self.assertEqual(json.loads(path.read_text())["title"], "Wing night \ud83d")

    def test_the_ai_copying_half_an_emoji_doesnt_empty_the_deals_file(self):
        odd = {**WING_NIGHT, "title": "Wing night \ud83d", "description": "All day\x00 Wednesday \udc00"}
        outcome, _, deals = self.run_day(found=[odd])
        self.assertEqual(outcome, ss.EXTRACTED)
        self.assertEqual([(d["title"], d["description"]) for d in deals], [("Wing night", "All day Wednesday")])
        self.assertGreater(self.city.deals.stat().st_size, 100)
        self.assertEqual(json.loads(self.city.site_copy.read_text())["deals"], deals)

    def test_an_ai_error_with_an_odd_character_doesnt_stop_the_city(self):
        def broken(name, url, page, **kw):
            llm.requests_made += 1
            raise llm.UnreadableReply("unreadable AI reply: 'Sorry \ud83d'")
        with mock.patch.object(scrape, "read_site_once", lambda site, info: info.update(status=ss.READ_OK) or WINGS), \
             mock.patch.object(scrape, "extract_deals", broken), mock.patch.object(scrape, "used_elsewhere", lambda c, m: 0), \
             mock.patch.dict(os.environ, {"MAX_LLM_CALLS": "50", "MONTHLY_LLM_CALLS": "1000"}), mock.patch("builtins.print"):
            scrape.run_city(self.city, argparse.Namespace(limit=0, workers=1, cities=[]))
        self.assertEqual(self.outcome(), ss.AI_ERROR)
        self.assertTrue(self.city.deals.exists())


class ASlipInAHandEditedFile(CityRuns):
    GOOD = {"id": "joes-wing-wed", "restaurant": "Joe's", "title": "Half-price wings", "price": "50% off", "days": [3], "start": "18:00",
            "end": None, "categories": ["wings"], "locations": [{"lat": 53.54, "lng": -113.49, "address": "1 Main St"}]}

    def manual(self, entries):
        (self.dir / "manual_deals.json").write_text(entries if isinstance(entries, str) else json.dumps(entries))

    def test_the_slips_people_make(self):
        bad = {"days as a word": {"days": "Wed"}, "one day, no brackets": {"days": 3}, "day names": {"days": ["Wed"]}, "7 for Sunday": {"days": [2, 7]},
               "true for a day": {"days": [True]}, "time as a number": {"start": 1800}, "12-hour time": {"end": "6:00 pm"},
               "date as a number": {"valid_until": 20271231}, "a date that doesn't exist": {"valid_until": "2027-02-30"},
               "no title": {"title": ""}, "no id": {"id": None}, "price as a number": {"price": 5}, "one category, no brackets": {"categories": "wings"},
               "coordinates as text": {"locations": [{"lat": "53.54", "lng": "-113.49"}]}, "no restaurant name": {"restaurant": None},
               "nowhere to show it": {"locations": None}}
        for slip, change in bad.items():
            self.assertIsInstance(scrape.manual_problem({**self.GOOD, **change}), str, slip)
        self.assertIsInstance(scrape.manual_problem(None), str)
        self.assertIsInstance(scrape.manual_problem("wings"), str)

    def test_good_entries_pass(self):
        self.assertIsNone(scrape.manual_problem(self.GOOD))
        self.assertIsNone(scrape.manual_problem({"id": "bp-pasta", "brand": "Boston Pizza", "title": "Pasta Tuesday", "days": []}))
        self.assertIsNone(scrape.manual_problem({"id": "x", "restaurant_ids": ["osm-1"], "title": "Wings", "valid_until": "2027-01-31"}))

    def test_the_real_files_pass(self):
        for city in cities.all_cities():
            if city.manual_deals.exists():
                for m in json.loads(city.manual_deals.read_text()):
                    self.assertIsNone(scrape.manual_problem(m), (city.id, m.get("id")))

    def test_one_bad_entry_is_left_out_and_the_rest_are_published(self):
        self.manual([self.GOOD, {**self.GOOD, "id": "oops", "title": "Taco night", "days": "Tue"}])
        _, _, deals = self.run_day()
        self.assertEqual(sorted(d["title"] for d in deals), ["Half-price wings", "Wing night"])
        self.assertEqual(len(scrape.MANUAL_PROBLEMS), 1)
        self.assertIn('"oops"', scrape.MANUAL_PROBLEMS[0])
        self.assertIn("0 (Sunday) to 6 (Saturday)", scrape.MANUAL_PROBLEMS[0])
        for d in deals:  # nothing wrong-shaped reaches the app
            self.assertTrue(isinstance(d["days"], list) and all(type(x) is int for x in d["days"]))

    def test_a_stray_comma_doesnt_stop_the_city_or_lose_the_ai_work(self):
        self.manual('[{"id": "joes-wing-wed", "title": "Half-price wings",}]')
        outcome, cache, deals = self.run_day()
        self.assertEqual(outcome, ss.EXTRACTED)
        self.assertEqual([d["title"] for d in deals], ["Wing night"])  # the website's deals still go out
        self.assertEqual(cache["_usage"][day()[:7]], 1)
        self.assertIn("can't be read", scrape.MANUAL_PROBLEMS[0])
        self.assertIn("line 1", scrape.MANUAL_PROBLEMS[0])  # where the slip is
        self.assertEqual(self.run_day(today=day(1))[0], ss.UNCHANGED)  # and the AI isn't paid again tomorrow
        self.assertEqual(len(self.asked), 1)

    def test_the_run_turns_red_but_only_after_everything_is_published(self):
        self.manual("[oops")
        with mock.patch.object(scrape, "read_site_once", lambda site, info: info.update(status=ss.READ_OK) or WINGS), \
             mock.patch.object(scrape, "extract_deals", lambda *a, **k: []), mock.patch.object(scrape, "used_elsewhere", lambda c, m: 0), \
             mock.patch.object(cities, "pick", lambda ids: [self.city]), mock.patch.object(sys, "argv", ["scrape.py"]), mock.patch("builtins.print"):
            with self.assertRaises(SystemExit) as stop:
                scrape.main()
        self.assertIn("hand-added deals need fixing", str(stop.exception))
        self.assertTrue(self.city.deals.exists())

    def test_ai_answers_are_saved_before_publishing_can_go_wrong(self):
        with mock.patch.object(scrape, "site_deals", side_effect=RuntimeError("something new")):
            with self.assertRaises(RuntimeError):
                self.run_day()
        cache = self.cache()
        self.assertEqual(cache["_usage"][day()[:7]], 1)
        self.assertEqual([d["title"] for d in cache["wings.example"]["deals"]], ["Wing night"])


class ASiteThatCameBack(CityRuns):
    def test_gone_for_weeks_then_back_with_the_same_page(self):
        self.assertEqual(self.run_day(today=day(-20))[0], ss.EXTRACTED)
        outcome, cache, deals = self.run_day(text=None, status="HTTP 503")  # still down, 20 days after it was last read
        self.assertEqual((outcome, deals), (ss.GONE, []))
        self.assertNotIn("hash", cache["wings.example"])
        outcome, _, deals = self.run_day(today=day(1))  # back, word for word the same
        self.assertEqual(outcome, ss.EXTRACTED)          # it was "unchanged" with no deals, for good
        self.assertEqual([d["title"] for d in deals], ["Wing night"])
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(self.run_day(today=day(2))[0], ss.UNCHANGED)

    def test_blocked_by_its_robots_txt_for_a_day(self):
        self.run_day(today=day(-1))
        outcome, cache, deals = self.run_day(text=None, status=ss.READ_ROBOTS)
        self.assertEqual((outcome, deals), (ss.BLOCKED, []))
        outcome, _, deals = self.run_day(today=day(1))
        self.assertEqual((outcome, [d["title"] for d in deals]), (ss.EXTRACTED, ["Wing night"]))

    def test_a_short_outage_still_costs_nothing(self):
        self.run_day(today=day(-2))
        self.assertEqual(self.run_day(today=day(-1), text=None, status="HTTP 503")[0], ss.UNREACHABLE)
        outcome, _, deals = self.run_day()
        self.assertEqual((outcome, len(deals), len(self.asked)), (ss.UNCHANGED, 1, 1))


class AReadThatWasOnlyPartlyThere(CityRuns):
    SHELL = "<html><body><div id='app'></div><p>Loading…</p></body></html>"

    def read_site(self, pages, drawn=None, site="https://wings.example/"):
        info = {}
        with mock.patch.object(scrape, "get", lambda url: pages.get(url)), mock.patch.object(scrape, "render_js", lambda url: drawn), \
             mock.patch.object(scrape.time, "sleep", lambda s: None):
            return scrape.read_site(site, info), info

    def test_a_javascript_page_with_no_browser_today_is_unread_not_empty(self):
        text, info = self.read_site({"https://wings.example/": self.SHELL})
        self.assertIsNone(text)
        self.assertEqual(info["status"], ss.READ_NEEDS_BROWSER)

    def test_with_the_browser_it_is_read_as_before(self):
        drawn = HOME.format(more="<p>Wing Wednesday: 59¢ wings all day</p>")
        text, info = self.read_site({"https://wings.example/": self.SHELL}, drawn=drawn)
        self.assertIn("Wing Wednesday", text)
        self.assertEqual(info["status"], ss.READ_OK)

    def test_a_short_plain_page_that_shows_its_deal_needs_no_browser(self):
        text, info = self.read_site({"https://wings.example/": "<html><body><p>Joe's. Wing Wednesday: 59¢ wings</p></body></html>"})
        self.assertIn("Wing Wednesday", text)
        self.assertEqual(info["status"], ss.READ_OK)

    def test_no_browser_for_a_day_keeps_the_sites_deals(self):
        self.run_day(today=day(-1))
        outcome, _, deals = self.run_day(text=None, status=ss.READ_NEEDS_BROWSER)
        self.assertEqual((outcome, [d["title"] for d in deals]), (ss.UNREACHABLE, ["Wing night"]))
        self.assertEqual((self.run_day(today=day(1))[0], len(self.asked)), (ss.UNCHANGED, 1))  # and no second AI call

    # What the reader notes when the browser did draw the page and it is still next to nothing: a "checking your
    # browser" page of 73 characters, which hundreds of sites answered with on 13, 15, 20 and 22 Dec 2026.
    STUB = {"js_page": True, "home_chars": 73}

    def test_a_nearly_empty_page_for_a_day_keeps_the_sites_deals(self):
        self.run_day(today=day(-1))
        outcome, _, deals = self.run_day(text="", facts=self.STUB)
        self.assertEqual((outcome, [d["title"] for d in deals]), (ss.UNREACHABLE, ["Wing night"]))
        self.assertEqual(json.loads(self.city.report.read_text())["sites"]["wings.example"]["status"], ss.READ_EMPTY_PAGE)
        self.assertEqual((self.run_day(today=day(1))[0], len(self.asked)), (ss.UNCHANGED, 1))  # the page is back: nothing to pay

    def test_the_summary_lists_it_with_the_pages_the_browser_couldnt_draw_not_as_an_error(self):
        self.run_day(today=day(-1))
        self.run_day(text="", facts=self.STUB)
        text = "\n".join(health.summary(self.city))
        self.assertNotIn("Chains we couldn't read", text)  # on a bad morning that list would be 600 sites long
        self.assertIn("JavaScript-only sites with no readable text:** wings.example", text)

    def test_a_nearly_empty_page_costs_nothing_at_a_site_with_no_deals_either(self):
        self.run_day(today=day(-1), found=())  # a real page, read by the AI, no deals on it
        self.assertEqual(self.run_day(text="", facts=self.STUB)[0], ss.UNREACHABLE)
        self.assertEqual((self.run_day(today=day(1))[0], len(self.asked)), (ss.UNCHANGED, 1))

    def test_a_site_that_is_always_nearly_empty_still_has_no_deals(self):
        nothing_new = scrape.fingerprint("")
        nothing_old = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"  # the same, saved before Dec 2026
        for saved in (nothing_new, nothing_old):
            self.save_cache({"hash": saved, "pv": llm.PROMPT_VERSION, "ok_at": day(-1), "deals": []})
            self.assertEqual(self.run_day(text="", facts=self.STUB)[0], ss.UNCHANGED, saved)
            self.assertEqual(self.cache()["wings.example"]["ok_at"], day())  # read today: it never drifts to "gone"

    def test_a_page_nearly_empty_for_two_weeks_is_taken_at_its_word(self):
        self.save_cache({"hash": "old", "pv": llm.PROMPT_VERSION, "ok_at": day(-15), "deals": [dict(WING_NIGHT, days=[3])]})
        outcome, _, deals = self.run_day(text="", facts=self.STUB)
        self.assertEqual((outcome, deals), (ss.NO_DEALS, []))

    def test_a_short_page_that_isnt_the_restaurants_own_is_still_read_as_no_deals(self):
        self.run_day(today=day(-1))
        outcome, _, deals = self.run_day(text="", facts={**self.STUB, "unconfirmed": True})
        self.assertEqual((outcome, deals), (ss.NO_DEALS, []))

    def home_with_specials(self):
        return {"https://wings.example/": HOME.format(more='<a href="/specials">Specials</a><a href="/old-specials">Daily specials</a>'),
                "https://wings.example/specials": HOME.format(more="<p>Wing Wednesday: 59¢ wings all day</p>")}

    def test_the_reader_notes_a_page_that_failed_in_passing(self):
        pages = self.home_with_specials()
        del pages["https://wings.example/specials"]
        for reason, partial in (("HTTP 503", True), ("HTTP 429", True), ("timeout", True), (scrape.TOO_SLOW, True), (scrape.CANT_CONNECT, True),
                                ("HTTP 404", False), ("HTTP 403", False), (ss.READ_ROBOTS, False), ("not a web page (image/png)", False)):
            with mock.patch.dict(scrape.REASONS, {"https://wings.example/specials": reason, "https://wings.example/old-specials": "HTTP 404"}):
                _, info = self.read_site(pages)
            self.assertEqual(info.get("partial"), reason if partial else None, reason)

    def test_the_reader_notes_a_listed_page_that_failed_in_passing(self):
        # A restaurant listed on its own page of a bigger website (Dewey's at su.ualberta.ca/businesses/deweys).
        # When that page is gone (404) the home page is read in its place; when it only failed for today, the
        # home page is not what the restaurant says, and run_city keeps the deals (the tests below).
        listed, pages = "https://wings.example/locations/whyte", {"https://wings.example/": HOME.format(more="")}
        for reason, partial in (("timeout", True), ("HTTP 503", True), (scrape.ROBOTS_UNAVAILABLE, True), ("HTTP 404", False)):
            with mock.patch.dict(scrape.REASONS, {listed: reason}):
                _, info = self.read_site(pages, site=listed)
            self.assertEqual((info.get("fallback"), info.get("partial")), (reason, reason if partial else None), reason)
        # the same page asked for again with its closing slash was read on the second try: nothing is missing
        with mock.patch.dict(scrape.REASONS, {"https://wings.example": "timeout"}):
            _, info = self.read_site(pages, site="https://wings.example")
        self.assertEqual((info.get("fallback"), info.get("partial")), ("timeout", None))

    def test_one_page_failing_for_a_day_keeps_the_deals_and_costs_nothing(self):
        self.run_day(today=day(-1))
        home_only = "### PAGE: https://wings.example/\nOpen daily"
        outcome, cache, deals = self.run_day(text=home_only, facts={"partial": "HTTP 503"})
        self.assertEqual((outcome, [d["title"] for d in deals], len(self.asked)), (ss.UNREACHABLE, ["Wing night"], 1))
        report = json.loads(self.city.report.read_text())["sites"]["wings.example"]
        self.assertEqual(report["status"], "one of its pages didn't load (HTTP 503)")
        self.assertEqual((self.run_day(today=day(1))[0], len(self.asked)), (ss.UNCHANGED, 1))  # the page is back: nothing to pay

    def test_a_page_broken_for_two_weeks_no_longer_holds_the_site_back(self):
        self.save_cache({"hash": "old", "pv": llm.PROMPT_VERSION, "ok_at": day(-15), "deals": []})
        outcome, _, _ = self.run_day(text=WINGS, facts={"partial": "HTTP 503"})
        self.assertEqual(outcome, ss.EXTRACTED)

    def test_a_site_never_read_before_is_read_with_what_loaded(self):
        self.assertEqual(self.run_day(text=WINGS, facts={"partial": "HTTP 503"})[0], ss.EXTRACTED)


class AnOvertureOutage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        base = cities.get("edmonton")
        self.city = cities.City(**{**base.__dict__, "id": "_t", "data_dir": tmp})
        self.last_week = [
            {"id": "osm-1", "name": "Liberty Pizza", "brand": None, "website": "https://libertypizza.example", "website_source": "overture"},
            {"id": "osm-2", "name": "Liberty Pizza", "brand": None, "website": "https://libertypizza.example"},  # shared from osm-1
            {"id": "osm-3", "name": "Joe's Grill", "brand": None, "website": "https://joes.example"}]            # its own, from OpenStreetMap
        self.city.restaurants.write_text(json.dumps(self.last_week))

    def this_week(self):  # OpenStreetMap again: Overture's website isn't in it; Joe's has taken his down
        return [{"id": "osm-1", "name": "Liberty Pizza", "brand": None, "website": None},
                {"id": "osm-2", "name": "Liberty Pizza", "brand": None, "website": None},
                {"id": "osm-3", "name": "Joe's Grill", "brand": None, "website": None},
                {"id": "osm-4", "name": "New Place", "brand": None, "website": None}]

    def test_websites_overture_gave_before_are_kept(self):
        rows = self.this_week()
        down = types.SimpleNamespace(fill_websites=mock.Mock(side_effect=RuntimeError("IO Error: could not connect")))
        with mock.patch.dict(sys.modules, {"overture": down}), mock.patch.dict(os.environ, {"OVERTURE": "1"}), mock.patch("builtins.print") as said:
            discover.add_overture(self.city, rows)
        sites = {r["id"]: r.get("website") for r in rows}
        self.assertEqual(sites["osm-1"], "https://libertypizza.example")
        self.assertEqual(rows[0]["website_source"], "overture")              # still marked, so it is still double-checked
        self.assertEqual(sites["osm-2"], "https://libertypizza.example")  # and shared with the same-name branch, as usual
        self.assertIsNone(sites["osm-3"])                                    # a website OpenStreetMap dropped stays dropped
        self.assertIsNone(sites["osm-4"])
        self.assertIn("were kept", said.call_args[0][0])

    def test_a_first_run_with_no_earlier_list_is_fine(self):
        self.city.restaurants.unlink()
        rows = self.this_week()
        self.assertEqual(discover.keep_overture(self.city, rows), 0)
        self.assertTrue(all(r["website"] is None for r in rows))


class ASpecialsPageThatNeverReachedTheAI(unittest.TestCase):
    def test_text_that_fits_is_joined_exactly_as_before(self):
        blocks = ["### PAGE: a\n" + "x" * 500, "### PAGE: b\nWing Wednesday", "### PAGE: c\n" + "y" * 3000]
        self.assertEqual(scrape.fit(blocks, 14000), "\n\n".join(blocks))  # same text, same fingerprint: no AI call
        self.assertEqual(scrape.fit([], 14000), "")

    def test_a_long_page_cant_push_a_short_one_out(self):
        menu = "### PAGE: https://x.example/\n" + "\n".join(f"Burger {n} $1{n % 10}.99" for n in range(2000))
        specials = "### PAGE: https://x.example/specials\nWing Wednesday: 59¢ wings all day"
        text = scrape.fit([menu, specials], 14000)
        self.assertLessEqual(len(text), 14000)
        self.assertIn("Wing Wednesday: 59¢ wings all day", text)
        self.assertGreater(len(text), 13000)  # the long page still gets all the room that is left
        self.assertTrue(text.split("\n\n")[0].endswith(".99"))  # and is cut at the end of a line

    def test_room_is_shared_between_long_pages(self):
        text = scrape.fit([f"### PAGE: {n}\n" + ("line of menu text\n" * 2000) for n in range(3)], 14000)
        sizes = [len(b) for b in text.split("\n\n")]
        self.assertLessEqual(len(text), 14000)
        self.assertLess(max(sizes) - min(sizes), 100)

    def test_the_whole_reader_keeps_the_specials_page(self):
        menu = "".join(f"<p>Burger {n} $1{n % 10}.99</p>" for n in range(2000))
        pages = {"https://x.example/": HOME.format(more=menu + '<a href="/specials">Specials</a>'),
                 "https://x.example/specials": HOME.format(more="<p>Wing Wednesday: 59¢ wings all day</p>")}
        with mock.patch.object(scrape, "get", lambda url: pages.get(url)), mock.patch.object(scrape.time, "sleep", lambda s: None):
            text = scrape.read_site("https://x.example/", {})
        self.assertIn("Wing Wednesday: 59¢ wings all day", text)
        self.assertLessEqual(len(text), scrape.MAX_CHARS)

    LINKS = ('<a href="/menu">Menu</a><a href="/about">About us</a><a href="/careers">Careers</a>'
             '<a href="/specials">Specials</a><a href="/files/menu.pdf">Menu (PDF)</a><a href="/files/happy-hour.pdf">Happy hour</a>')

    def test_the_sites_own_name_doesnt_make_every_link_a_deal_page(self):
        for site in ("https://wingplace.ca/", "https://eastbrewing.ca/", "https://hiltonpub.ca/", "https://dailygrind.ca/"):
            links = scrape.candidate_links(self.LINKS, site)
            self.assertEqual(links, [site + "specials", site + "menu"], site)  # "wing", "brewing" has "wing", "hilton" has "lto"…
            self.assertEqual(scrape.pdf_links(self.LINKS, site), [site + "files/happy-hour.pdf"], site)

    def test_a_link_that_isnt_an_address_is_skipped_not_fatal(self):
        html = '<a href="http://[oops">Specials</a><a href="/specials">Specials</a><a href="http://[oops.pdf">Happy hour</a>'
        self.assertEqual(scrape.candidate_links(html, "https://joes.example/"), ["https://joes.example/specials"])
        self.assertEqual(scrape.pdf_links(html, "https://joes.example/"), [])


if __name__ == "__main__":
    unittest.main()
