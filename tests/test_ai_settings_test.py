"""The hand-started AI settings test (pipeline/ai_settings_test.py). No network, no AI: the website reads and
the AI are fakes, and the city lives in a temporary folder."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import ai_settings_test as ast  # noqa: E402
import cities  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402

WING = {"title": "Wing night", "description": "Dine-in only.", "price": "59¢", "price_unit": "per wing", "days": ["Wed"],
        "start": "16:00", "end": None, "categories": ["wings"], "quote": "Wing Wednesday: 59¢ wings from 4pm"}
PAGE = "### PAGE: https://{k}/\nWing Wednesday: 59¢ wings from 4pm\nHappy hour 3-6pm $5 pints"
SWITCHES = ("LLM_EFFORT", "LLM_THINKING", "LLM_CACHE")
RUN_TEST = ast.run_test  # the real one, for the test that swaps it out under main()


class Settings(unittest.TestCase):
    def test_the_usual_list_reads_as_the_six_settings(self):
        got = ast.parse_settings(ast.DEFAULT_SETTINGS)
        self.assertEqual(list(got), ["base", "base2", "low", "off", "cache-low", "cache-off"])
        self.assertEqual(got["base"], ast.PLAIN)
        self.assertEqual(got["base2"], ast.PLAIN)
        self.assertEqual(got["low"], {"effort": "low", "thinking_off": False, "cache": False})
        self.assertEqual(got["off"], {"effort": None, "thinking_off": True, "cache": False})
        self.assertEqual(got["cache-low"], {"effort": "low", "thinking_off": False, "cache": True})
        self.assertEqual(got["cache-off"], {"effort": None, "thinking_off": True, "cache": True})

    def test_spaces_and_capitals_dont_matter(self):
        self.assertEqual(list(ast.parse_settings(" Base , LOW,cache-Off ")), ["base", "low", "cache-off"])

    def test_an_unknown_or_repeated_name_is_an_error(self):
        for bad in ("base,cheap", "low-low", "base,low,low", "cache-", "", "xhigh"):
            with self.assertRaises(ast.CantStart, msg=bad):
                ast.parse_settings(bad)

    def test_each_setting_sets_the_three_switches_and_puts_them_back(self):
        with mock.patch.dict(os.environ, {"LLM_EFFORT": "high", "LLM_CACHE": "1"}):
            os.environ.pop("LLM_THINKING", None)
            with ast.switched(ast.parse_setting("base")):
                self.assertEqual(llm.switches(), {"effort": None, "thinking_off": False, "cache": False})
            with ast.switched(ast.parse_setting("cache-off")):
                self.assertEqual(llm.switches(), {"effort": None, "thinking_off": True, "cache": True})
            with ast.switched(ast.parse_setting("low")):
                self.assertEqual(llm.switches(), {"effort": "low", "thinking_off": False, "cache": False})
            self.assertEqual([os.environ.get(n) for n in SWITCHES], ["high", None, "1"])

    def test_sites_per_city_has_a_hard_maximum(self):
        self.assertEqual(ast.parse_sites(""), 50)
        self.assertEqual(ast.parse_sites("80"), 80)
        for bad in ("81", "0", "-3", "lots"):
            with self.assertRaises(ast.CantStart, msg=bad):
                ast.parse_sites(bad)


class TheCeiling(unittest.TestCase):
    def test_the_usual_test_and_the_biggest_one_fit(self):
        self.assertEqual(ast.check_ceiling(50, 3, 6), 900)
        self.assertEqual(ast.check_ceiling(80, 3, 6), 1440)

    def test_more_than_1500_requests_is_refused_and_says_so(self):
        with self.assertRaises(ast.CantStart) as e:
            ast.check_ceiling(80, 3, 7)
        self.assertIn("1,680", str(e.exception))
        self.assertIn("1,500", str(e.exception))

    def test_nothing_is_read_or_sent_when_it_is_over(self):
        settings = ast.parse_settings("base,base2,low,medium,high,off,cache")
        with mock.patch.object(llm, "extract_deals", side_effect=AssertionError("sent")), \
             mock.patch.object(ast, "gather", side_effect=AssertionError("read")):
            with self.assertRaises(ast.CantStart):
                ast.run_test(80, settings, cities.all_cities())

    def test_started_from_the_command_line_it_stops_with_a_plain_message(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "k"}), mock.patch.object(ast, "run_test", side_effect=AssertionError("ran")), \
             contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            ast.main(["--sites", "80", "--settings", "base,base2,low,medium,high,off,cache"])
        self.assertIn("Not started", out.getvalue())

    def test_without_an_ai_key_it_doesnt_start(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ), mock.patch.object(ast, "run_test", side_effect=AssertionError("ran")), \
             contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            os.environ.pop("LLM_API_KEY", None)
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            ast.main(["edmonton", "--sites", "5"])
        self.assertIn("LLM_API_KEY", out.getvalue())


def made_up_city(n_deals=40, n_none=40):
    """(cache, sites) for a pretend city: n_deals sites with saved deals, n_none the AI read and found nothing on,
    and a few the test must leave alone."""
    cache, sites = {"_usage": {"2026-12": 7}}, {}
    def add(k, **entry):
        sites[k] = {"url": f"https://{k}/", "branches": [{"id": k, "name": k.split(".")[0].title(), "website": f"https://{k}/"}]}
        if entry:
            cache[k] = {"hash": "v2:abc", "pv": 7, "checked_at": "2026-12-20", "ok_at": "2026-12-27", **entry}
    for i in range(n_deals):
        add(f"deals{i}.example", deals=[{"title": "Wing night", "days": [3], "price": "59¢"}])
    for i in range(n_none):
        add(f"none{i}.example", deals=[])
    add("removed.example", deals=[{"title": "x"}])
    add("neverread.example")
    add("nodealwords.example", deals=[], hash=scrape.fingerprint(""))
    add("cleared.example", deals=[])
    del cache["cleared.example"]["hash"]
    add("quietpage.example", deals=[])
    cache["nolongerlisted.example"] = {"hash": "v2:abc", "deals": [{"title": "x"}], "checked_at": "2026-12-20"}
    return cache, sites


LAST_REPORT = {"quietpage.example": {"status": "ok", "deal_chars": 0}, "none1.example": {"status": "ok", "deal_chars": 300}}


class PickingSites(unittest.TestCase):
    def setUp(self):
        self.cache, self.sites = made_up_city()
        self.with_deals, self.without = ast.candidates(self.cache, self.sites, {"removed.example"}, LAST_REPORT)

    def test_only_sites_the_robot_reads_and_has_sent_to_the_ai(self):
        self.assertEqual(sorted(self.with_deals), sorted(f"deals{i}.example" for i in range(40)))
        self.assertEqual(sorted(self.without), sorted(f"none{i}.example" for i in range(40)))

    def test_the_order_is_fixed_and_not_the_alphabet(self):
        shuffled = dict(reversed(list(self.sites.items())))
        self.assertEqual(ast.candidates(self.cache, shuffled, {"removed.example"}, LAST_REPORT), (self.with_deals, self.without))
        self.assertNotEqual(self.with_deals, sorted(self.with_deals))
        self.assertEqual(self.with_deals, sorted(self.with_deals, key=ast._order))

    def pick(self, n, unusable=(), with_deals=None, without=None):
        opened = []
        def read_many(keys):
            opened.extend(keys)
            return {k: (None, ast.NOT_READ) if k in unusable else ("text of " + k, None) for k in keys}
        got, skipped = ast.choose(self.with_deals if with_deals is None else with_deals,
                                  self.without if without is None else without, n, read_many)
        return got, skipped, opened

    def test_six_in_ten_have_saved_deals(self):
        got, skipped, opened = self.pick(50)
        self.assertEqual([k for k, _, had in got if had], self.with_deals[:30])
        self.assertEqual([k for k, _, had in got if not had], self.without[:20])
        self.assertEqual(got[0], (self.with_deals[0], "text of " + self.with_deals[0], True))
        self.assertEqual((sum(skipped.values()), len(opened)), (0, 50))

    def test_the_same_sites_every_time(self):
        self.assertEqual(self.pick(50)[0], self.pick(50)[0])
        self.assertEqual(self.pick(10)[0][:6], self.pick(50)[0][:6])

    def test_a_site_that_cant_be_read_today_is_counted_and_the_next_takes_its_place(self):
        down = {self.with_deals[0], self.with_deals[2], self.without[1]}
        got, skipped, _ = self.pick(10, unusable=down)
        self.assertEqual(skipped, {ast.NOT_READ: 3})
        self.assertEqual([k for k, _, had in got if had], [k for k in self.with_deals[:8] if k not in down])
        self.assertEqual([k for k, _, had in got if not had], [k for k in self.without[:5] if k not in down])

    def test_when_one_kind_runs_out_the_other_fills_in(self):
        got, _, _ = self.pick(10, without=self.without[:1])
        self.assertEqual((len(got), sum(1 for _, _, had in got if had)), (10, 9))

    def test_a_bad_day_doesnt_open_every_site_in_the_city(self):
        got, skipped, opened = self.pick(10, unusable=set(self.with_deals) | set(self.without))
        self.assertEqual(got, [])
        self.assertLessEqual(len(opened), ast.READ_AT_MOST * 10)
        self.assertEqual(sum(skipped.values()), len(opened))


class ReadingOneSite(unittest.TestCase):
    SITE = {"url": "https://wings.example/", "branches": [{"id": "w", "name": "Wing Place", "address": "10 Jasper Ave"}]}

    def read(self, text, site=None, **facts):
        def fake(url, info):
            info.update(facts)
            if isinstance(text, Exception):
                raise text
            return text
        with mock.patch.object(scrape, "read_site_once", fake), mock.patch.dict(scrape._full_text, clear=True):
            return ast.read_one(site or self.SITE, ["Edmonton"])

    def test_a_page_the_robot_would_send_to_the_ai(self):
        page = PAGE.format(k="wings.example")
        self.assertEqual(self.read(page, status="ok"), (page, None))

    def test_the_robots_own_reasons_for_not_asking_the_ai(self):
        page = PAGE.format(k="wings.example")
        self.assertEqual(self.read(None, status="timeout"), (None, ast.NOT_READ))
        self.assertEqual(self.read(ValueError("odd link")), (None, ast.NOT_READ))
        self.assertEqual(self.read(None, status="blocked by robots.txt"), (None, ast.SAID_NO))
        self.assertEqual(self.read(page, status="ok", partial="HTTP 503"), (None, ast.PAGE_MISSING))
        self.assertEqual(self.read("### PAGE: https://wings.example/\nOpen Monday to Friday", status="ok"), (None, ast.NOTHING_DEAL_LIKE))
        self.assertEqual(self.read("", status="ok"), (None, ast.NOTHING_DEAL_LIKE))
        guessed = {**self.SITE, "branches": [{**self.SITE["branches"][0], "website_source": "overture"}]}
        self.assertEqual(self.read(page, site=guessed, status="ok"), (None, ast.NOT_CONFIRMED))  # the page never names the place or the city


class FakeAI:
    """Stands in for llm.extract_deals: notes the switches each request was made with, counts requests and
    tokens the way llm.py does, and answers by setting."""
    def __init__(self, refuse=None, refuse_when=lambda on: True):
        self.calls, self.refuse, self.refuse_when = [], refuse, refuse_when

    def __call__(self, name, url, text, city="Edmonton", region="Alberta"):
        on = llm.switches()
        self.calls.append((url, on))
        llm.requests_made += 1
        if self.refuse and self.refuse_when(on):
            raise llm.LLMError(self.refuse)
        llm.tokens_used["output"] += 300 if on["thinking_off"] else 800
        llm.tokens_used["thinking"] += 0 if on["thinking_off"] else 500
        if on["cache"]:
            llm.tokens_used["input"] += 3000
            llm.tokens_used["cache_read"] += 1400
        else:
            llm.tokens_used["input"] += 4400
        if "garbled" in url and on["thinking_off"]:
            raise llm.UnreadableReply("unreadable AI reply: 'Sure! Here'")
        deals = [dict(WING)]
        if on["effort"] == "low" and "deals0" in url:
            deals = [dict(WING, days=["Tue"])]  # the cheap setting gets a day wrong on one site
        if "deals1" in url:
            deals.append(dict(WING, title="Made-up steak night", price="$1", quote="Steak night for a dollar"))  # not on the page
        return deals


class AWholeRun(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)
        self.city = cities.City(**{**cities.get("edmonton").__dict__, "id": "_t", "name": "Testville", "data_dir": str(self.tmp)})
        cache, sites = made_up_city(4, 3)
        cache["garbled.example"] = {"hash": "v2:abc", "pv": 7, "checked_at": "2026-12-20", "deals": []}
        sites["garbled.example"] = {"branches": [{"id": "g", "name": "Garbled", "website": "https://garbled.example/"}]}
        self.city.cache.parent.mkdir(parents=True)
        self.city.cache.write_text(json.dumps(cache))
        self.city.restaurants.write_text(json.dumps([b for s in sites.values() for b in s["branches"]]))
        self.before = self.files()
        for p in (mock.patch.object(llm, "requests_made", 0),
                  mock.patch.object(llm, "tokens_used", {k: 0 for k in llm.tokens_used}),
                  mock.patch.object(scrape, "write_whole", side_effect=AssertionError("the test must not save")),
                  mock.patch.object(scrape, "removed_sites", return_value={"removed.example"}),
                  mock.patch.dict(os.environ, {"LLM_EFFORT": "high", "LLM_MODEL": ""})):
            p.start()
            self.addCleanup(p.stop)

    def files(self):
        return {str(p.relative_to(self.tmp)): p.read_bytes() for p in sorted(self.tmp.rglob("*")) if p.is_file()}

    def run_it(self, settings="base,base2,low,off,cache-off", ai=None, per_city=5, **kw):
        self.ai = ai or FakeAI()
        read = lambda site, places: (PAGE.format(k=scrape.domain(site["url"])), None)  # noqa: E731
        out = io.StringIO()
        with mock.patch.object(llm, "extract_deals", self.ai), contextlib.redirect_stdout(out):
            return RUN_TEST(per_city, ast.parse_settings(settings), [self.city], read=read, **kw)

    def test_every_site_is_sent_once_per_setting_one_setting_at_a_time(self):
        run = self.run_it()
        self.assertEqual(run["cities"]["_t"], {"wanted": 5, "read": 5, "with_saved_deals": 3, "with_none": 2, "not_used": {}})
        self.assertEqual((run["requests"], len(self.ai.calls), run["stopped"]), (25, 25, None))
        urls = [s["url"] for s in run["sites"]]
        self.assertEqual([u for u, _ in self.ai.calls], urls * 5)
        self.assertEqual([on for _, on in self.ai.calls[::5]],
                         [ast.PLAIN, ast.PLAIN, dict(ast.PLAIN, effort="low"), dict(ast.PLAIN, thinking_off=True),
                          dict(ast.PLAIN, thinking_off=True, cache=True)])
        self.assertEqual(os.environ.get("LLM_EFFORT"), "high")  # put back as it was
        self.assertNotIn("removed.example", " ".join(urls))
        self.assertTrue(all("text" not in s for s in run["sites"]))
        json.dumps(run)  # it can be saved as it is

    def test_each_answer_gets_the_robots_checks_and_its_own_token_count(self):
        run = self.run_it(per_city=7)
        by_site = {s["site"]: s["results"] for s in run["sites"]}
        ok = by_site["deals2.example"]["base"]
        self.assertEqual((ok["requests"], ok["returned"], ok["dropped"], ok["error"]), (1, 1, 0, None))
        self.assertEqual(ok["tokens"], {"input": 4400, "output": 800, "thinking": 500})
        self.assertEqual([(d["title"], d["price"], d["days"], d["start"]) for d in ok["kept"]], [("Wing night", "59¢", [3], "16:00")])
        self.assertEqual(by_site["deals2.example"]["cache-off"]["tokens"], {"input": 3000, "cache_read": 1400, "output": 300})
        made_up = by_site["deals1.example"]["base"]  # its price isn't on the page: dropped, as the robot would
        self.assertEqual((made_up["returned"], len(made_up["kept"]), made_up["dropped"]), (2, 1, 1))
        self.assertEqual(made_up["dropped_deals"][0]["title"], "Made-up steak night")
        garbled = by_site["garbled.example"]["off"]
        self.assertEqual((garbled["unreadable"], garbled["kept"], garbled["tokens"]), (True, None, {"input": 4400, "output": 300}))

    def test_nothing_is_written_and_the_monthly_count_is_untouched(self):
        real = lambda: {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in (ROOT / "data").rglob("*") if p.is_file()}  # noqa: E731
        real_before = real()
        with tempfile.TemporaryDirectory() as elsewhere, mock.patch.object(ast, "run_test", lambda *a, **kw: self.run_it()), \
             mock.patch.dict(os.environ, {"LLM_API_KEY": "k", "GITHUB_STEP_SUMMARY": str(Path(elsewhere) / "summary.md")}), \
             contextlib.redirect_stdout(io.StringIO()):
            ast.main(["edmonton", "--out", str(Path(elsewhere) / "results.json")])
            saved = json.loads((Path(elsewhere) / "results.json").read_text())
            self.assertIn("| `cache-off` |", (Path(elsewhere) / "summary.md").read_text())
        self.assertEqual(len(saved["sites"]), 5)
        self.assertEqual(self.files(), self.before)  # the pretend city's folder: same files, same bytes
        self.assertEqual(json.loads(self.city.cache.read_text())["_usage"], {"2026-12": 7})
        self.assertEqual(real(), real_before)        # and the real data/ folder

    def test_three_refusals_in_a_row_stop_it_with_what_it_has(self):
        refuse = "HTTP 400 invalid_request_error: Your credit balance is too low"
        run = self.run_it(ai=FakeAI(refuse, refuse_when=lambda on: on["effort"] == "low"))
        self.assertIn("credit balance", run["stopped"])
        self.assertEqual(run["requests"], 5 + 5 + 3)
        done = [sorted(s["results"]) for s in run["sites"]]
        self.assertEqual(done, [["base", "base2", "low"]] * 3 + [["base", "base2"]] * 2)
        md = ast.summary_md(run)
        self.assertIn("**Stopped early.**", md)
        self.assertIn("| `base2` | today's request | 5 |", md)
        self.assertIn("| `off` | thinking off | 0 |", md)

    def test_a_setting_the_ai_wont_take_is_given_up_on_and_the_rest_go_on(self):
        refuse = "HTTP 400 invalid_request_error: thinking.type: Input should be 'enabled'"
        run = self.run_it(ai=FakeAI(refuse, refuse_when=lambda on: on["thinking_off"] and not on["cache"]))
        self.assertIsNone(run["stopped"])
        self.assertEqual(list(run["setting_stopped"]), ["off"])
        self.assertEqual(run["requests"], 5 * 4 + 3)
        self.assertIn("Setting `off` was given up on", ast.summary_md(run))

    def test_it_stops_at_its_time_limit(self):
        ticks = iter(range(0, 100000, 60))  # every look at the clock is a minute later
        run = self.run_it(minutes=8, clock=lambda: next(ticks))
        self.assertIn("time limit", run["stopped"])
        self.assertEqual(run["requests"], 8)

    def test_the_summary_of_a_run(self):
        run = self.run_it(per_city=7)
        rows = {r["setting"]: r for r in ast.rows(run)}
        self.assertEqual(rows["base"]["sites"], 7)
        # 4,400 in at $0.10 and 800 out at $0.50 per million = $0.00084 a read
        self.assertAlmostEqual(rows["base"]["per_1000"], 0.84)
        # 3,000 in, 1,400 at a tenth, 300 out = $0.000464 a read
        self.assertAlmostEqual(rows["cache-off"]["per_1000"], 0.464)
        self.assertEqual((rows["base"]["in"], rows["base"]["out"], rows["base"]["thinking"]), (4400, 800, 500))
        self.assertEqual((rows["cache-off"]["in"], rows["cache-off"]["in_from_cache"], rows["cache-off"]["thinking"]), (4400, 1400, 0))
        self.assertEqual((rows["base"]["kept_per_site"], rows["base"]["dropped"], rows["base"]["unreadable"]), (1, 1, 0))
        self.assertEqual((rows["base2"]["compared"], rows["base2"]["same"]), (7, 7))
        self.assertEqual((rows["low"]["compared"], rows["low"]["same"]), (7, 6))
        self.assertEqual((rows["off"]["sites"], rows["off"]["answered"], rows["off"]["unreadable"], rows["off"]["compared"]), (7, 6, 1, 6))
        md = ast.summary_md(run)
        self.assertIn("| `base` | today's request | 7 | $0.84 | 4,400 | 800 (500 of it thinking) | 1.00 | 1 | 0 | 0 | "
                      "this is the one the others are compared with |", md)
        self.assertIn("| `base2` | today's request | 7 | $0.84 | 4,400 | 800 (500 of it thinking) | 1.00 | 1 | 0 | 0 | 100% (7 of 7 sites) |", md)
        self.assertIn("| `low` | effort low | 7 | $0.84 | 4,400 | 800 (500 of it thinking) | 1.00 | 1 | 0 | 0 | 86% (6 of 7 sites) |", md)
        self.assertIn("| `cache-off` | thinking off, cache layout | 7 | $0.46 | 4,400 (1,400 at the cache price) | 300 (0 of it thinking) "
                      "| 1.00 | 1 | 1 | 0 | 100% (6 of 6 sites) |", md)
        self.assertIn("### Sites where a setting kept other deals than `base` (1)", md)
        self.assertIn("- **deals0.example** (_t) · `low`\n  - `base`: Wing night · 59¢ · Wed · 16:00 to close\n"
                      "  - `low`: Wing night · 59¢ · Tue · 16:00 to close", md)

    def test_only_the_first_40_differing_sites_are_listed(self):
        site = lambda i: {"city": "_t", "site": f"s{i}.example | <b>", "results": {  # noqa: E731
            "base": {"kept": [], "tokens": {}, "dropped": 0, "unreadable": False, "error": None},
            "low": {"kept": [{"title": "Happy hour", "price": None, "days": list(range(7)), "start": None, "end": "18:00",
                              "valid_until": "2027-01-05"}], "tokens": {}, "dropped": 0, "unreadable": False, "error": None}}}
        run = {"date": "2026-12-27", "provider": "anthropic", "model": "claude-haiku-5-5", "requests": 90, "stopped": None,
               "setting_stopped": {}, "cities": {}, "settings": ast.parse_settings("base,low"), "sites": [site(i) for i in range(45)]}
        md = ast.summary_md(run)
        self.assertIn("(the first 40 of 45)", md)
        self.assertEqual(md.count("  - `low`: Happy hour · no price · every day · until 18:00 · until 2027-01-05"), 40)
        self.assertIn("- **s0.example / ‹b›** (_t) · `low`\n  - `base`: no deals", md)


class TheWorkflow(unittest.TestCase):
    TEXT = (ROOT / ".github" / "workflows" / "ai-settings-test.yml").read_text()

    def test_it_only_starts_by_hand_and_can_only_read(self):
        on = self.TEXT.split("\non:\n")[1].split("\npermissions:")[0]
        self.assertIn("workflow_dispatch:", on)
        for other in ("schedule", "push", "pull_request"):
            self.assertNotIn(other, on)
        self.assertIn("permissions:\n  contents: read\n", self.TEXT)
        self.assertIn("persist-credentials: false", self.TEXT)
        self.assertNotIn("save.sh", self.TEXT)
        self.assertNotIn("git ", self.TEXT)

    def test_it_never_makes_the_daily_run_wait(self):
        self.assertNotRegex(self.TEXT, r"(?m)^concurrency:\s*foodish\s*$")
        self.assertRegex(self.TEXT, r"(?m)^\s+timeout-minutes: \d+")

    def test_it_uses_the_robots_key_and_provider_but_sets_the_switches_itself(self):
        daily = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        for line in ("LLM_PROVIDER: ${{ vars.LLM_PROVIDER || 'anthropic' }}", "LLM_MODEL: ${{ vars.LLM_MODEL }}",
                     "LLM_BASE_URL: ${{ vars.LLM_BASE_URL }}", "LLM_API_KEY: ${{ secrets.LLM_API_KEY }}",
                     "RENDER_JS: ${{ steps.browser.outcome == 'success' && (vars.RENDER_JS || '1') || '0' }}",
                     "pip install playwright==1.65.2 && python -m playwright install --with-deps chromium"):
            self.assertIn(line, daily)
            self.assertIn(line, self.TEXT)
        for switch in SWITCHES:
            self.assertNotIn("vars." + switch, self.TEXT)
        self.assertIn(f'default: "{ast.DEFAULT_SITES}"', self.TEXT)
        self.assertIn(f'default: "{ast.DEFAULT_SETTINGS}"', self.TEXT)
        self.assertIn(f"path: {ast.OUT}", self.TEXT)


if __name__ == "__main__":
    unittest.main()
