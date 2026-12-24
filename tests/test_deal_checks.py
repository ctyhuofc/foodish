"""Checks that keep wrong deals off Foodish (pipeline/scrape.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import cities  # noqa: E402
import deal_state as ds  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402


def deal(title, description=""):
    return {"title": title, "description": description}


class LimitedElsewhere(unittest.TestCase):
    def setUp(self):
        self.toronto = scrape.place_words(cities.get("toronto"))
        self.vancouver = scrape.place_words(cities.get("vancouver"))

    def test_deal_only_at_branches_in_other_towns_is_left_out(self):
        self.assertTrue(scrape.limited_elsewhere(deal("Diwali bonus voucher", "Dine in at our Brampton or Milton locations"), self.toronto))
        self.assertTrue(scrape.limited_elsewhere(deal("Patio", "Only at our Richmond Hill location"), self.toronto))

    def test_neighbourhoods_streets_and_covered_suburbs_are_kept(self):
        for text in ["Happy hour at the English Bay location", "Buffet at the Canada Way location",
                     "Brunch at our Burnaby and Richmond locations", "At participating locations",
                     "Wings at our Downtown location", "$3 tacos every Tuesday"]:
            self.assertFalse(scrape.limited_elsewhere(deal("x", text), self.vancouver), text)
        for text in ["Wings at the Islington location", "Only at our Scarborough and Etobicoke locations",
                     "At our Brampton, Milton and Toronto locations"]:
            self.assertFalse(scrape.limited_elsewhere(deal("x", text), self.toronto), text)


class NamesOnPage(unittest.TestCase):
    def test_restaurant_name_must_appear(self):
        self.assertFalse(scrape.names_on_page("California Pizza Kitchen", "state & main edmonton happy hour"))
        self.assertTrue(scrape.names_on_page("Liberty Pizza", "liberty pizzeria, made with heart in toronto"))
        self.assertTrue(scrape.names_on_page("Café Crêpe", "cafe crepe on queen street"))
        self.assertTrue(scrape.names_on_page("Pizza Pizza", "order pizza pizza in toronto"))

    def test_a_page_that_writes_the_name_with_a_curly_apostrophe(self):
        # what WordPress and phone keyboards make of ': "Von’s" on the page is "Von's" on the list
        self.assertTrue(scrape.names_on_page("Von's Steakhouse & Raw Bar", "von\u2019s steakhouse & raw bar, edmonton"))
        self.assertTrue(scrape.names_on_page("Von's Steakhouse & Raw Bar", "von's steakhouse & raw bar, edmonton"))
        self.assertTrue(scrape.names_on_page("Yitz\u2019s Deli", "yitz\u2019s, toronto's deli since 1972"))  # curly on the list too
        # a list name with a curly apostrophe inside a longer word, on a page that spells it the same way
        self.assertTrue(scrape.names_on_page("L\u2019Abattoir", "welcome to l\u2019abattoir in gastown, vancouver"))
        self.assertTrue(scrape.names_on_page("O\u2019Neill\u2019s Pub", "o\u2019neill\u2019s pub, toronto"))

    def test_overture_site_needs_place_and_name(self):
        b = [{"website_source": "overture", "name": "California Pizza Kitchen", "address": "10180 101 Street"}]
        places = scrape.place_words(cities.get("edmonton"))
        self.assertFalse(scrape.confirmed_site("State & Main, Edmonton. Happy hour 2-5", b, places))
        self.assertTrue(scrape.confirmed_site("California Pizza Kitchen Edmonton", b, places))


if __name__ == "__main__":
    unittest.main()


PAGE = """### PAGE: https://wingplace.ca/specials
Wing Wednesday: 59¢ wings all day, dine-in only
Happy Hour 3-6 pm daily. $5.75 pints and half-price apps
Festive menu starting November 30"""


def ai(**kw):
    base = {"title": "Wing night", "price": "59¢", "days": ["Wed"], "quote": "Wing Wednesday: 59¢ wings all day"}
    return {**base, **kw}


class CleanDeal(unittest.TestCase):
    def keep(self, d):
        return scrape.clean_deal(d, "https://wingplace.ca", PAGE)

    def test_a_deal_quoted_from_the_page_is_kept(self):
        self.assertIsNotNone(self.keep(ai()))
        self.assertIsNotNone(self.keep(ai(title="Happy hour pints", price="$5.75", days=["Mon"], quote="Happy Hour 3-6 pm daily. $5.75 pints")))

    def test_a_price_not_on_the_page_is_dropped(self):
        self.assertIsNone(self.keep(ai(price="49¢")))
        self.assertIsNone(self.keep(ai(price="$5", quote="Happy Hour 3-6 pm daily")))  # 5 is only inside 5.75

    def test_prices_without_numbers_are_not_checked(self):
        self.assertIsNotNone(self.keep(ai(price="Half-price", quote="half-price apps")))

    def test_a_quote_not_on_the_page_is_dropped(self):
        self.assertIsNone(self.keep(ai(quote="Wing Wednesday 59¢ wings with any drink purchase only")))
        self.assertIsNone(self.keep(ai(quote=None)))
        self.assertIsNone(self.keep(ai(quote="")))

    def test_quote_spacing_and_case_do_not_matter(self):
        self.assertIsNotNone(self.keep(ai(quote="wing  WEDNESDAY 59¢ wings")))

    def test_unreadable_days_drop_the_deal_instead_of_meaning_every_day(self):
        self.assertIsNone(self.keep(ai(days=["Game days"])))
        self.assertIsNone(self.keep(ai(days="whenever the Oilers play")))
        self.assertEqual(self.keep(ai(days="Mon-Fri"))["days"], [1, 2, 3, 4, 5])
        self.assertEqual(self.keep(ai(days=["Fri-Sun"]))["days"], [0, 5, 6])
        self.assertEqual(self.keep(ai(days="Tuesdays and Thursdays"))["days"], [2, 4])
        self.assertEqual(self.keep(ai(days=[]))["days"], [])  # none given: every day, as before

    def test_start_date_is_kept_so_the_deal_waits_until_then(self):
        d = self.keep(ai(title="Festive menu", price=None, quote="Festive menu starting November 30", valid_from="2099-11-30"))
        self.assertEqual(d["valid_from"], "2099-11-30")
        self.assertIsNone(self.keep(ai(valid_from="next week"))["valid_from"])

    def test_a_deal_for_one_date_only_is_asked_for_and_kept_as_that_date(self):
        # A New Year's Eve dinner came back from the AI as "Thursdays, until 31 Dec" (no start date), so it was
        # listed on Christmas Eve and on every Thursday before it. The AI is now told to give both dates...
        prompt = llm.PROMPT.format(today="t", name="n", url="u", text="x", city="c", region="r", categories=", ".join(llm.CATEGORIES))
        rules = " ".join(prompt.split("Return ONLY JSON")[0].split())
        self.assertRegex(rules, r"one date only .*set valid_from and valid_until both to that date")
        self.assertRegex(prompt, r'"valid_from": "[^"\n]*one date only')
        # ...and a deal that comes back that way is kept as it is, and waits for its night.
        d = self.keep(ai(days=["Thu"], valid_from="2099-12-31", valid_until="2099-12-31"))  # a Thursday
        self.assertEqual((d["days"], d["valid_from"], d["valid_until"]), ([4], "2099-12-31", "2099-12-31"))
        self.assertEqual(ds.deal_state(d, ds.moment_from_local("2099-12-24T18:00")), ds.UPCOMING)  # the Thursday before
        self.assertEqual(ds.deal_state(d, ds.moment_from_local("2099-12-31T18:00")), ds.ALL_DAY)

    def test_a_long_description_is_cut_at_a_whole_word_not_mid_word(self):
        # The Irish Heather's Sunday Roast was published ending "...as the roast can s"
        long = ("A proper Sunday roast with all the trimmings, " * 5).strip() + " Reservations recommended, as the roast can sell out."
        self.assertGreater(len(long), 240)
        out = self.keep(ai(description=long))["description"]
        self.assertLessEqual(len(out), 240)
        self.assertTrue(out.endswith("\u2026"), out)
        self.assertIn(out[:-1] + " ", long)  # what is left stops at the end of a word of the original
        self.assertEqual(self.keep(ai(description="Dine-in only."))["description"], "Dine-in only.")  # a short one is untouched
        self.assertEqual(len(self.keep(ai(description="x" * 240))["description"]), 240)                # so is one that just fits

    def test_without_page_text_only_the_basic_checks_run(self):
        self.assertIsNotNone(scrape.clean_deal(ai(quote=None, price="$99"), "https://wingplace.ca"))

    def test_a_number_where_text_belongs_drops_that_deal_not_the_city(self):
        raw = [ai(price=5), ai(title=123), ai()]
        kept = [x for x in (scrape.clean_or_drop(d, "https://wingplace.ca", PAGE) for d in raw) if x]
        self.assertEqual([d["title"] for d in kept], ["Wing night"])


class RemovedSites(unittest.TestCase):
    def test_removal_list_is_valid_and_matches_by_domain(self):
        import json
        raw = json.loads(scrape.REMOVED.read_text())
        self.assertIsInstance(raw["sites"], list)
        from unittest import mock
        with mock.patch.object(scrape, "REMOVED", mock.Mock(read_text=lambda: '{"sites": ["https://www.Example.com/menu", "joes.ca", ""]}')):
            self.assertEqual(scrape.removed_sites(), {"example.com", "joes.ca"})


class DealLink(unittest.TestCase):
    """The AI's source_url is shown as a link: it must be a plain web page on the restaurant's own site."""
    SITE = "https://www.wingplace.ca/"

    def link(self, url):
        return scrape.clean_deal(ai(source_url=url), self.SITE, PAGE)["source_url"]

    def test_a_page_on_the_restaurants_own_site_is_kept(self):
        self.assertEqual(self.link("https://wingplace.ca/specials"), "https://wingplace.ca/specials")
        self.assertEqual(self.link("http://www.wingplace.ca/menu?x=1"), "http://www.wingplace.ca/menu?x=1")

    def test_anything_else_becomes_the_restaurants_home_page(self):
        for bad in ["javascript:alert(document.cookie)", "JAVASCRIPT:alert(1)", "data:text/html,<script>x</script>",
                    "https://evil.example/wingplace.ca", "https://wingplace.ca.evil.example/",
                    "https://wingplace.ca@evil.example/", "https://user:pw@wingplace.ca/",
                    "https://deals.wingplace.ca/",  # sub-sites aren't allowed (none seen in real data)
                    "https://wingplace.ca:8443/", "//wingplace.ca/x", "/specials", "https://[oops/",
                    "https://wingplace.ca/" + "a" * 600, "https://wingplace.ca/\njavascript:x",
                    None, "", 42, ["https://wingplace.ca/"], {"href": "https://wingplace.ca/"}]:
            self.assertEqual(self.link(bad), self.SITE, repr(bad)[:60])

    def test_published_pages_only_link_to_web_pages(self):
        import pages
        by_id = {"r1": {"id": "r1", "name": "Wing Place", "address": "1 Main St", "website": "javascript:alert(2)"}}
        city = cities.get("edmonton")
        card = lambda src: pages.deal_card({"title": "Wing night", "days": [3], "restaurant_ids": ["r1"], "source_url": src}, by_id, city)  # noqa: E731
        self.assertIn('href="https://wingplace.ca/specials"', card("https://wingplace.ca/specials"))
        for bad in ["javascript:alert(1)", " javascript:alert(1)", "data:text/html,x", None, 7]:
            self.assertNotIn("href=", card(bad), bad)  # and the restaurant's own (bad) website isn't used either
            self.assertNotIn("javascript", card(bad).lower())
