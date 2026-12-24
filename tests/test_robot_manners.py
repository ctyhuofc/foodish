"""The robot's manners and safety (pipeline/robots.py, scrape.py, llm.py, discover.py, plan.py). No network, no AI.

Things found in the Dec 2026 sweep that hadn't bitten yet:
- robots.txt rules with * and $ were ignored, the most specific rule didn't win, and a file saved from
  Windows Notepad lost its first set of rules;
- a local address written as one number (2130706433 is 127.0.0.1) got past the browser's address check,
  and a name could answer "public" when checked and "local" when connected to;
- a crafted PDF could keep a processor busy for the rest of the run;
- a website guessed from Overture escaped the "is this really theirs?" check once it was shared with a
  same-name branch, or when its listed page was dead and the home page was read instead;
- a site that had moved to a new name had none of its deal pages opened, and a one-page site was read twice;
- a web address in a deal's price was published; one unreadable AI reply plus a busy AI paused a site for days;
- anything but a schedule counted as a manual "do everything" run.
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import discover  # noqa: E402
import llm  # noqa: E402
import plan  # noqa: E402
import robots  # noqa: E402
import scrape  # noqa: E402
import site_state as ss  # noqa: E402

BOT = scrape.BOT
PUBLIC = lambda host: {"93.184.216.34"}  # noqa: E731


def may(text, path, agent=BOT):
    return robots.parse(text).can_fetch(agent, "https://wingplace.ca" + path)


class RobotsTxt(unittest.TestCase):
    def test_the_standards_own_examples(self):
        """Path matching as documented for RFC 9309 (the table Google publishes for it)."""
        cases = [
            ("/fish", ["/fish", "/fish.html", "/fish/salmon.html", "/fishheads", "/fishheads/yummy.html", "/fish.php?id=anything"],
             ["/Fish.asp", "/catfish", "/?id=fish", "/desert/fish"]),
            ("/fish*", ["/fish", "/fish.html", "/fishheads/yummy.html"], ["/Fish.asp", "/catfish"]),
            ("/fish/", ["/fish/", "/fish/?id=anything", "/fish/salmon.htm"], ["/fish", "/fish.html", "/animals/fish/", "/Fish/Salmon.asp"]),
            ("/*.php", ["/index.php", "/filename.php", "/folder/filename.php", "/folder/filename.php?parameters", "/folder/any.php.file.html", "/filename.php/"],
             ["/", "/windows.PHP"]),
            ("/*.php$", ["/filename.php", "/folder/filename.php"], ["/filename.php?parameters", "/filename.php/", "/filename.php5", "/windows.PHP"]),
            ("/fish*.php", ["/fish.php", "/fishheads/catfish.php?parameters"], ["/Fish.PHP"]),
        ]
        for pattern, blocked, open_ in cases:
            text = f"User-agent: *\nDisallow: {pattern}\n"
            for path in blocked:
                self.assertFalse(may(text, path), (pattern, path))
            for path in open_:
                self.assertTrue(may(text, path), (pattern, path))

    def test_the_most_specific_rule_wins_and_allow_wins_a_tie(self):
        for rules, path, ok in [
            ("Allow: /p\nDisallow: /", "/page", True),
            ("Disallow: /\nAllow: /p", "/page", True),            # the order in the file doesn't matter
            ("Allow: /folder\nDisallow: /folder", "/folder/page", True),
            ("Allow: /page\nDisallow: /*.htm", "/page.htm", False),
            ("Allow: /page\nDisallow: /*.ph", "/page.php5", True),
            ("Allow: /$\nDisallow: /", "/", True),
            ("Allow: /$\nDisallow: /", "/page.htm", False),
            ("Disallow: /\nAllow: /specials", "/specials", True),  # the old reader blocked this one
            ("Disallow: /\nAllow: /specials", "/menu", False),
        ]:
            self.assertEqual(may("User-agent: *\n" + rules, path), ok, (rules, path))

    def test_rules_site_builders_really_write(self):
        text = ("User-agent: *\nDisallow: /config\nDisallow: /search\nDisallow: /*?sort=\nDisallow: /*.pdf$\n"
                "Disallow: /account*\nAllow: /\nSitemap: https://wingplace.ca/sitemap.xml\n")
        for path, ok in [("/", True), ("/specials", True), ("/menu?sort=price", False), ("/menus/happy-hour.pdf", False),
                         ("/menus/happy-hour.pdf?v=2", True), ("/account/login", False), ("/config", False), ("/happy-hour", True)]:
            self.assertEqual(may(text, path), ok, path)

    def test_our_own_group_is_used_when_there_is_one(self):
        text = "User-agent: *\nDisallow: /\n\nUser-agent: foodishbot\nDisallow: /private\n"
        self.assertTrue(may(text, "/specials"))
        self.assertFalse(may(text, "/private/x"))
        self.assertFalse(may(text, "/specials", agent="OtherBot"))
        self.assertTrue(may("User-agent: FoodishBot/1.0\nAllow: /\nUser-agent: *\nDisallow: /", "/specials"))

    def test_groups_for_other_robots_are_not_ours(self):
        """The old reader took any name that is part of ours: rules for "bot" applied to FoodishBot."""
        text = "User-agent: bot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
        self.assertTrue(may(text, "/specials"))
        self.assertTrue(may("User-agent: GPTBot\nUser-agent: CCBot\nDisallow: /\n", "/specials"))

    def test_several_names_share_a_group_and_a_name_can_have_several(self):
        text = "User-agent: a\nUser-agent: FoodishBot\nDisallow: /x\n\nUser-agent: FoodishBot\nDisallow: /y\n"
        self.assertEqual([may(text, p) for p in ("/x", "/y", "/z")], [False, False, True])
        # a Sitemap or Crawl-delay line in between doesn't end the group
        text = "User-agent: *\nCrawl-delay: 10\nDisallow: /x\nSitemap: https://a.ca/s.xml\nDisallow: /y\n"
        self.assertEqual([may(text, p) for p in ("/x", "/y", "/z")], [False, False, True])

    def test_a_file_saved_from_windows_notepad(self):
        """It starts with an invisible mark. That hid "User-agent: *", and with it every rule under it."""
        self.assertFalse(may("\ufeffUser-agent: *\nDisallow: /\n", "/specials"))
        self.assertFalse(may("\ufeffUser-agent: *\r\nDisallow: /\r\n", "/specials"))
        self.assertFalse(may(b"\xef\xbb\xbfUser-agent: *\nDisallow: /\n".decode("latin-1"), "/specials"))  # read as the wrong alphabet

    def test_nothing_to_go_on_allows_everything(self):
        for text in ("", "User-agent: *\nDisallow:\n", "<!doctype html><html><body>Not found</body></html>",
                     "Disallow: /\n", "# just a comment\n", "User-agent: *\n", "User-agent: *\nDisallow: " + "/a" * 2000):
            self.assertTrue(may(text, "/specials"), text[:40])

    def test_comments_spacing_and_letter_case(self):
        text = "user-AGENT :  *   # everyone\n  DISALLOW :/private  # keep out\nallow: /private/menu\n"
        self.assertEqual([may(text, p) for p in ("/private", "/private/menu", "/")], [False, True, True])
        self.assertFalse(may("User-agent: *\nDisallow: private\n", "/private"))   # written without its slash

    def test_spelled_two_ways_is_the_same_address(self):
        text = "User-agent: *\nDisallow: /café\nDisallow: /a%20b\n"
        for path in ("/caf%C3%A9", "/caf%c3%a9/menu", "/a%20b", "/a b"):
            self.assertFalse(may(text, path), path)

    def test_robots_txt_itself_and_the_query(self):
        self.assertTrue(may("User-agent: *\nDisallow: /\n", "/robots.txt"))
        self.assertFalse(may("User-agent: *\nDisallow: /*?\n", "/specials?day=wed"))
        self.assertTrue(may("User-agent: *\nDisallow: /*?\n", "/specials"))

    def test_a_pattern_full_of_stars_is_still_quick(self):
        text = "User-agent: *\n" + "".join(f"Disallow: /{'*a' * 400}{n}$\n" for n in range(200))
        rules = robots.parse(text)
        started = time.perf_counter()
        self.assertTrue(rules.can_fetch(BOT, "https://wingplace.ca/" + "a" * 5000))
        self.assertLess(time.perf_counter() - started, 2)

    def allowed_with(self, body):
        r = requests.Response()
        r.status_code, r.url = 200, "https://wingplace.ca/robots.txt"
        r.headers["content-type"] = "text/plain"
        r.raw = io.BytesIO(body)
        scrape._robots.clear()
        self.addCleanup(scrape._robots.clear)
        return mock.patch.object(scrape, "bounded", lambda fn, *a, **kw: fn(*a, opener=lambda url, **k: r, **kw))

    def test_the_robot_itself_follows_them(self):
        with self.allowed_with(b"\xef\xbb\xbfUser-agent: *\nDisallow: /*.pdf$\nDisallow: /members\n"):
            self.assertTrue(scrape.allowed("https://wingplace.ca/specials"))
            self.assertFalse(scrape.allowed("https://wingplace.ca/menus/happy-hour.pdf"))
            self.assertFalse(scrape.allowed("https://wingplace.ca/members/deals"))
            self.assertEqual(scrape.robots_reason("https://wingplace.ca/members/deals"), ss.READ_ROBOTS)
        # the mark also says the file is UTF-8, whatever the server claims (plain text is taken as Latin-1)
        with self.allowed_with("\ufeffUser-agent: *\nDisallow: /café\n".encode("utf-8")):
            self.assertFalse(scrape.allowed("https://wingplace.ca/caf%C3%A9/specials"))
            self.assertTrue(scrape.allowed("https://wingplace.ca/specials"))

    def test_pythons_old_reader_is_gone(self):
        self.assertNotIn("robotparser", (ROOT / "pipeline" / "scrape.py").read_text())


class AddressesInDisguise(unittest.TestCase):
    LOCAL = [("http://2130706433/", "127.0.0.1"), ("http://0x7f000001/", "127.0.0.1"), ("http://127.1/", "127.0.0.1"),
             ("http://0177.0.0.1/", "127.0.0.1"), ("http://0xA9FEA9FE/latest/meta-data/", "169.254.169.254"),
             ("http://2852039166/", "169.254.169.254"), ("http://10.1/", "10.0.0.1"), ("http://0x7f.0.0.1/", "127.0.0.1"),
             ("http://0300.0250.1/", "192.168.0.1"), ("http://0/", "0.0.0.0")]

    def test_what_they_really_mean(self):
        for url, means in self.LOCAL:
            self.assertEqual(scrape.numeric_host(scrape.urlparse(url).hostname), means, url)
        self.assertEqual(scrape.numeric_host("134744072"), "8.8.8.8")
        for name in ("wingplace.ca", "7eleven.com", "1800flowers.example", "x.0xcafe.net", "pizza73.com", "a.1b"):
            self.assertIsNone(scrape.numeric_host(name), name)      # ordinary names, digits and all
        for broken in ("1.2.3.4.5", "256.1.1.1.1", "999999999999", "1.2.3.999", "0x.zz.1", "1..1"):
            self.assertEqual(scrape.numeric_host(broken), "", broken)   # numeric-looking, but no address

    def test_the_browser_wont_load_them(self):
        for url, _ in self.LOCAL:
            self.assertFalse(scrape.browser_may_load(url), url)
        self.assertFalse(scrape.browser_may_load("http://1.2.3.999/"))
        self.assertTrue(scrape.browser_may_load("http://134744072/"))            # 8.8.8.8: public
        for url in ("https://wingplace.ca/app.js", "https://7eleven.com/x.png", "https://cdn.1800flowers.example/a.css"):
            self.assertTrue(scrape.browser_may_load(url), url)

    def test_the_robot_wont_open_them_even_without_a_lookup(self):
        for url, _ in self.LOCAL:
            with self.assertRaisesRegex(scrape.FetchStopped, scrape.ADDRESS_NOT_ALLOWED, msg=url):
                scrape.check_address(url, lookup=None)
        scrape.check_address("https://7eleven.com/", lookup=None)   # an ordinary name is not judged here

    def answer_from(self, peer, status=200, location=None):
        r = requests.Response()
        r.status_code, r.url = status, "https://wingplace.ca/"
        r.headers.update({"content-type": "text/html", **({"location": location} if location else {})})
        r.raw = mock.Mock(wraps=io.BytesIO(b"<html>secret</html>"))
        r.raw.stream = lambda *a, **k: iter([b"<html>secret</html>"])
        r.raw.connection = mock.Mock()
        r.raw.connection.sock.getpeername.return_value = (peer, 443)
        return r

    def test_a_name_that_changes_its_answer_between_the_check_and_the_connection(self):
        """Checked: public. Connected to: this machine, or the cloud's secrets address. Nothing is read."""
        for peer in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "::1", "::ffff:192.168.1.1"):
            r = self.answer_from(peer)
            with self.assertRaisesRegex(scrape.FetchStopped, scrape.ADDRESS_NOT_ALLOWED, msg=peer):
                scrape.download("https://wingplace.ca/", 10_000, opener=lambda url, **kw: r, lookup=PUBLIC)

    def test_a_redirect_from_a_local_address_is_not_followed(self):
        opened = []
        def opener(url, **kw):
            opened.append(url)
            return self.answer_from("127.0.0.1", 302, "https://elsewhere.example/")
        with self.assertRaises(scrape.FetchStopped):
            scrape.download("https://wingplace.ca/", 10_000, opener=opener, lookup=PUBLIC)
        self.assertEqual(opened, ["https://wingplace.ca/"])

    def test_an_ordinary_answer_is_read(self):
        r = self.answer_from("93.184.216.34")
        _, body = scrape.download("https://wingplace.ca/", 10_000, opener=lambda url, **kw: r, lookup=PUBLIC)
        self.assertEqual(body, b"<html>secret</html>")
        plain = requests.Response()     # a fake with no connection behind it (the other tests): nothing to check
        plain.status_code, plain.raw = 200, io.BytesIO(b"ok")
        self.assertIsNone(scrape.connected_to(plain))


class PdfsReadApart(unittest.TestCase):
    def test_a_pdf_that_never_finishes_is_stopped(self):
        seen = {}
        def never(cmd, **kw):
            seen.update(cmd=cmd, **kw)
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        with mock.patch.object(scrape.subprocess, "run", never), mock.patch.dict(os.environ, {"LLM_API_KEY": "sk-secret", "GITHUB_TOKEN": "ghs_x"}):
            with self.assertRaisesRegex(scrape.FetchStopped, scrape.TOO_SLOW):
                scrape.pdf_text_apart(b"%PDF-1.4 crafted")
        self.assertEqual(seen["cmd"][-1], "--pdf-text")
        self.assertEqual(seen["timeout"], scrape.PDF_SECONDS)
        self.assertNotIn("LLM_API_KEY", seen["env"])      # the copy that reads a stranger's PDF gets no secrets
        self.assertNotIn("GITHUB_TOKEN", seen["env"])

    def test_a_real_separate_copy_reads_a_pdf_and_survives_a_broken_one(self):
        from test_find_hidden_deals import tiny_pdf
        self.assertIn("Stock Hour 3-6pm", scrape.pdf_text_apart(tiny_pdf("Stock Hour 3-6pm\n$6 pints")))
        with self.assertRaises(ValueError):
            scrape.pdf_text_apart(b"%PDF-1.4 garbage")

    def test_get_pdf_uses_it(self):
        from test_find_hidden_deals import fake_get, tiny_pdf
        r = requests.Response()
        r.status_code, r.raw = 200, io.BytesIO(tiny_pdf("Aperitivo 2 to 7"))
        r.headers["content-type"] = "application/pdf"
        patches = fake_get(lambda: r)
        with patches[0], patches[1], mock.patch.object(scrape, "pdf_text_apart", side_effect=scrape.FetchStopped(scrape.TOO_SLOW)) as apart:
            self.assertIsNone(scrape.get_pdf("https://x.ca/aperitivo.pdf"))
        self.assertEqual(apart.call_count, 1)
        self.assertEqual(scrape.REASONS["https://x.ca/aperitivo.pdf"], scrape.TOO_SLOW)


class WhichPagesAreOpened(unittest.TestCase):
    FILLER = "<p>Welcome to Wing Place Edmonton, wings and beer all week long on Whyte Avenue.</p>" * 6

    def test_a_one_page_site_is_read_once(self):
        home = self.FILLER + ("<a href='#specials'>Specials</a><a href='/#happy-hour'>Happy hour</a>"
                              "<a href='https://www.wingplace.ca/#deals'>Deals</a><a href='http://wingplace.ca#wing-night'>Wing night</a>"
                              "<a href='/menu#happy-hour'>Happy hour menu</a><p id='specials'>Wing Wednesday: 59¢ wings all day</p>")
        self.assertEqual(scrape.candidate_links(home, "https://wingplace.ca/"), ["https://wingplace.ca/menu"])
        opened = []
        def get(url):
            opened.append(url)
            return home if url == "https://wingplace.ca/" else "<p>Menu</p>"
        info = {}
        with mock.patch.object(scrape, "get", get), mock.patch.object(scrape.time, "sleep"):
            text = scrape.read_site("https://wingplace.ca/", info)
        self.assertEqual(opened, ["https://wingplace.ca/", "https://wingplace.ca/menu"])
        self.assertEqual(text.count("Wing Wednesday: 59¢"), 1)     # sent to the AI once, not twice

    def test_a_page_on_another_address_of_the_site_is_still_opened(self):
        home = "<a href='/specials'>Specials</a><a href='/specials/'>Specials too</a><a href='/?page=deals'>Deals</a>"
        self.assertEqual(scrape.candidate_links(home, "https://wingplace.ca/"),
                         ["https://wingplace.ca/specials", "https://wingplace.ca/specials/", "https://wingplace.ca/?page=deals"])

    def test_a_site_that_moved_has_its_deal_pages_opened_at_the_new_name(self):
        home = self.FILLER + "<a href='/specials'>Specials</a><a href='https://newwingplace.ca/happy-hour'>Happy hour</a>"
        opened = []
        def get(url):
            opened.append(url)
            if url == "https://wingplace.ca/":
                scrape.LANDED[url] = "https://newwingplace.ca/"     # what get() notes when the site sends us on
                return home
            return "<p>Wing Wednesday: 59¢ wings all day</p>"
        self.addCleanup(scrape.LANDED.clear)
        info = {}
        with mock.patch.object(scrape, "get", get), mock.patch.object(scrape.time, "sleep"):
            text = scrape.read_site("https://wingplace.ca/", info)
        self.assertEqual(sorted(opened[1:]), ["https://newwingplace.ca/happy-hour", "https://newwingplace.ca/specials"])
        self.assertIn("Wing Wednesday: 59¢", text)
        self.assertEqual(info["moved_to"], "https://newwingplace.ca/")
        self.assertIn("Whyte Avenue", scrape._full_text["https://wingplace.ca/"])   # still filed under the listed address

    def test_a_site_sent_on_to_https_or_www_keeps_its_pages_under_the_listed_address(self):
        # Nearly every site listed as http:// answers "go to https://". That is the same site, not a move: its
        # pages keep the labels they had yesterday, so an unchanged site isn't sent to the AI again.
        home = self.FILLER + "<a href='/specials'>Specials</a>"
        def get(url):
            if url == "http://wingplace.ca/":
                scrape.LANDED[url] = "https://www.wingplace.ca/"    # what get() notes when the site sends us on
                return home
            return "<p>Wing Wednesday: 59¢ wings all day</p>"
        self.addCleanup(scrape.LANDED.clear)
        info = {}
        with mock.patch.object(scrape, "get", get), mock.patch.object(scrape.time, "sleep"):
            text = scrape.read_site("http://wingplace.ca/", info)
        self.assertIn("### PAGE: http://wingplace.ca/specials\n", text)
        self.assertNotIn("moved_to", info)

    def test_get_notes_where_the_page_really_came_from(self):
        def opener(url, **kw):
            r = requests.Response()
            r.url = url
            if url == "https://wingplace.ca/":
                r.status_code, r.raw = 301, io.BytesIO(b"")
                r.headers["location"] = "https://newwingplace.ca/"
            else:
                r.status_code, r.raw = 200, io.BytesIO(b"<html><body>hello</body></html>")
                r.headers["content-type"] = "text/html"
            return r
        self.addCleanup(scrape.LANDED.clear)
        with mock.patch.object(scrape, "bounded", lambda fn, *a, **kw: fn(*a, opener=opener, lookup=PUBLIC, **kw)), \
                mock.patch.object(scrape, "allowed", lambda url: True):
            self.assertIn("hello", scrape.get("https://wingplace.ca/"))
            self.assertIn("hello", scrape.get("https://newwingplace.ca/"))
        self.assertEqual(scrape.LANDED, {"https://wingplace.ca/": "https://newwingplace.ca/"})

    def test_the_whole_page_is_kept_for_the_is_it_theirs_check_after_falling_back_to_the_home_page(self):
        """The listed page is dead, so the home page is read. The check used to see only the deal lines."""
        listed = "https://libertycomics.example/locations/main-st"
        home = ("<p>Liberty Comics. New issues every week. Shipping across the USA.</p>" + "<p>Graphic novels and games.</p>" * 8
                + "<p>$5 back issues special</p>")
        def get(url):
            scrape.REASONS[url] = "HTTP 404"
            return home if url == "https://libertycomics.example/" else None
        info = {}
        with mock.patch.object(scrape, "get", get), mock.patch.object(scrape.time, "sleep"):
            text = scrape.read_site(listed, info)
        self.assertEqual(info["fallback"], "HTTP 404")
        self.assertNotIn("Shipping across the USA", text)                    # the AI gets the deal lines only
        self.assertIn("Shipping across the USA", scrape._full_text[listed])  # the check gets the whole page
        branches = [{"name": "Liberty", "address": "100 Main St", "website": listed, "website_source": "overture"}]
        self.assertFalse(scrape.confirmed_site(scrape._full_text[listed], branches, ["Vancouver", "Burnaby"]))


class WhoseWebsiteIsIt(unittest.TestCase):
    def rows(self):
        return [{"id": "osm-1", "name": "Liberty", "brand": None, "lat": 49.28, "lng": -123.12, "address": "100 Main St", "website": None},
                {"id": "osm-2", "name": "Liberty", "brand": None, "lat": 49.25, "lng": -123.05, "address": "900 Fraser St", "website": None}]

    def test_a_copy_of_a_guess_is_still_a_guess(self):
        rows = self.rows()
        rows[0].update(website="https://libertycomics.example", website_source="overture")   # Overture's guess
        self.assertEqual(discover.link_websites(rows, {}), 1)
        self.assertEqual([r.get("website_source") for r in rows], ["overture", "overture"])
        page = "Liberty Comics. New issues every Wednesday. Shipping across the USA. $5 back issues special."
        self.assertFalse(scrape.confirmed_site(page, rows, ["Vancouver", "Burnaby"]))   # unrelated site: refused for both

    def test_a_site_a_place_lists_itself_vouches_for_the_others(self):
        rows = self.rows() + [{"id": "osm-3", "name": "Liberty", "brand": None, "lat": 49.2, "lng": -123.0, "address": "5 Oak St", "website": None}]
        rows[0].update(website="https://liberty.example")                                    # from OpenStreetMap itself
        rows[1].update(website="https://liberty.example", website_source="overture")
        discover.link_websites(rows, {})
        self.assertEqual(rows[2]["website"], "https://liberty.example")
        self.assertIsNone(rows[2].get("website_source"))

    def test_the_owners_own_list_is_never_a_guess(self):
        rows = self.rows()
        rows[0].update(website="https://libertycomics.example", website_source="overture")
        discover.link_websites(rows, {discover.name_key("Liberty"): "https://liberty.example"})
        self.assertEqual(rows[1]["website"], "https://liberty.example")
        self.assertIsNone(rows[1].get("website_source"))


class WhatADealMaySay(unittest.TestCase):
    PAGE = "Wing Wednesday: 59¢ wings all day"

    def clean(self, **extra):
        base = {"title": "Wing night", "description": "Dine in only.", "price": "59¢", "days": ["Wed"], "quote": self.PAGE}
        return scrape.clean_deal({**base, **extra}, "https://wingplace.ca", self.PAGE)

    def test_no_link_email_or_handle_in_the_price_either(self):
        for extra in ({"price_unit": "DM @wingsguy"}, {"price_unit": "at evil-wings.com"}, {"price": None, "price_unit": "t.me/wingz"},
                      {"price_unit": "a@b.co"}, {"description": "DM @wingsguy for the code"}):
            self.assertIsNone(self.clean(**extra), extra)

    def test_ordinary_prices_and_units_are_kept(self):
        for extra in ({}, {"price_unit": "each"}, {"price_unit": "6 oz. wine"}, {"price_unit": "per lb."}, {"price_unit": "pints & hi-balls"},
                      {"price_unit": "wingplace.ca app only"}, {"price_unit": "1/2 doz."}):
            self.assertIsNotNone(self.clean(**extra), extra)

    def test_a_time_in_another_alphabets_digits_is_no_time(self):
        """The shared timing rules read only 0-9, so the robot must not publish a time they would ignore."""
        self.assertEqual(self.clean(start="15:00", end="18:00")["start"], "15:00")
        for odd in ("1٥:00", "１５:００", "१५:००"):
            d = self.clean(start=odd, end="18:00")
            self.assertIsNone(d["start"], odd)
            self.assertEqual(d["end"], "18:00")

    def test_no_live_deal_is_lost_to_the_wider_rule(self):
        for city in cities.all_cities():
            for d in json.loads(city.deals.read_text())["deals"]:
                text = f"{d.get('price') or ''}\n{d.get('price_unit') or ''}"
                self.assertFalse(scrape.names_a_link(text, d.get("website") or d.get("source_url") or "https://x.example"), (city.id, d.get("id")))


class SearchPages(unittest.TestCase):
    def test_a_deal_that_runs_on_no_day_is_not_listed(self):
        import pages
        ok = {"title": "Wing night", "days": [3], "valid_from": None, "valid_until": None}
        self.assertTrue(pages.live(ok, "2026-12-21"))
        self.assertTrue(pages.live({**ok, "days": []}, "2026-12-21"))          # none listed: every day
        self.assertEqual(pages.when({**ok, "days": []}), "Every day")
        for unreadable in ("Wed", 3, ["Wed"], [7]):
            self.assertFalse(pages.live({**ok, "days": unreadable}, "2026-12-21"), unreadable)
        self.assertFalse(pages.live({**ok, "valid_until": "2026-12-20"}, "2026-12-21"))


class ABusyAiIsNotAnUnreadablePage(unittest.TestCase):
    def run_with(self, replies):
        calls = iter(replies)
        def fake(prompt):
            r = next(calls)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "anthropic"}), \
             mock.patch.object(llm, "_call_anthropic", fake), mock.patch.object(llm.time, "sleep"):
            return llm.extract_deals("A", "https://a.ca", "text")

    def busy(self):
        e = llm.LLMError("HTTP 529 overloaded")
        e.status = 529
        return e

    def test_one_unreadable_reply_and_then_a_busy_ai(self):
        for replies in (["cut off {", self.busy(), self.busy()], [self.busy(), self.busy(), "cut off {"], [self.busy(), "cut off {", self.busy()]):
            with self.assertRaises(llm.LLMError) as e:
                self.run_with(replies)
            self.assertNotIsInstance(e.exception, llm.UnreadableReply)   # so the site is tried again tomorrow, not paused
            self.assertIn("busy", str(e.exception))

    def test_two_unreadable_replies_still_mean_an_unreadable_page(self):
        for replies in (["cut off {", "still cut off {"], [self.busy(), "cut off {", "still cut off {"], ["cut off {", self.busy(), "still {"]):
            with self.assertRaises(llm.UnreadableReply):
                self.run_with(replies)

    def test_it_still_works_when_the_ai_recovers(self):
        self.assertEqual(self.run_with(["cut off {", self.busy(), '{"deals": []}']), [])


class ThePlan(unittest.TestCase):
    def test_only_schedules_and_hand_started_runs_are_planned(self):
        for event in ("push", "pull_request", "repository_dispatch", "workflow_run", ""):
            with self.assertRaises(ValueError, msg=event):
                plan.decide(event, task="")
        self.assertTrue(plan.decide("workflow_dispatch").scrape)

    def test_an_unknown_event_is_a_red_error_not_a_full_run(self):
        with mock.patch("builtins.print") as said:
            self.assertEqual(plan.main(["--event", "push"]), 1)
        self.assertIn("::error::Unknown event 'push'", said.call_args.args[0])

    def test_a_deals_file_that_cant_be_read_means_refresh_not_a_crash(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp))
        city = cities.City(**{**cities.get("edmonton").__dict__, "id": "_t", "data_dir": str(tmp)})
        (tmp / "restaurants.json").write_text('[{"id": "osm-1"}]')
        for text in ("null", "[]", '{"generated_at": null}', '{"generated_at": 7}', '{"generated_at": "2026-12-21T10:00:00"}', "{", ""):
            (tmp / "deals.json").write_text(text)
            facts = plan._facts(city)
            self.assertIsNone(facts["deals_age_hours"], text)
            self.assertTrue(plan.decide("schedule", "47 11 * * *", **facts).scrape, text)
        (tmp / "restaurants.json").write_text("null")
        self.assertTrue(plan._facts(city)["restaurants_empty"])


class TheWorkflows(unittest.TestCase):
    DAILY = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
    TESTS = (ROOT / ".github" / "workflows" / "tests.yml").read_text()

    def step(self, name):
        return next(p for p in re.split(r"\n      - name: ", self.DAILY) if p.startswith(name))

    def test_the_long_steps_stop_before_the_job_does_so_the_save_still_runs(self):
        job = int(re.search(r"\n    timeout-minutes: (\d+)", self.DAILY).group(1))
        discover_ = int(re.search(r"\n        timeout-minutes: (\d+)", self.step("Discover restaurants")).group(1))
        scrape_ = int(re.search(r"\n        timeout-minutes: (\d+)", self.step("Scrape deals")).group(1))
        alerts = int(re.search(r"\n        timeout-minutes: (\d+)", self.step("Send daily alerts")).group(1))
        self.assertLessEqual(discover_ + scrape_ + alerts + 15, job)     # 15 minutes for set-up, pages and the saves
        self.assertGreaterEqual(scrape_, 120)                            # the longest real read so far took 87 minutes
        self.assertIn("!cancelled()", self.step("Save updated data"))    # a step that ran out of time is a failure, not a cancel

    def test_the_test_workflow_plans_every_time_the_daily_one_lists(self):
        self.assertIn("daily.yml", self.TESTS)
        for cron in plan.SCHEDULES:
            self.assertNotIn(f'"{cron}"', self.TESTS)       # no copy of the list to fall behind
        for cron in plan.RETIRED:
            self.assertNotIn(cron, self.TESTS)

    def test_alert_tests_cant_be_silently_skipped_on_github(self):
        src = (ROOT / "tests" / "test_notify.py").read_text()
        self.assertRegex(src, r'except ImportError:\n(?:\s*#.*\n)*\s*if os\.environ\.get\("CI"\):\n\s*raise')


if __name__ == "__main__":
    unittest.main()
