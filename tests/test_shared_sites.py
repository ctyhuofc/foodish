"""Which restaurants a deal is published at (pipeline/scrape.py): different restaurants that share one
website, and deals that are only for some branches. No network, no AI.

Found in Dec 2026: Boccone's $35 airport meal was shown at five other Pearson restaurants, Coast's lobster
night at every Glowbal Group restaurant, and one branch's happy hour at every branch (sometimes twice).
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import scrape  # noqa: E402


def place(pid, name, website, address="", brand=""):
    return {"id": pid, "name": name, "brand": brand, "website": website, "address": address, "lat": 49.28, "lng": -123.12}


def deal(title="Happy hour", **kw):
    return {"title": title, "description": None, "price": "$5", "days": [1, 2, 3, 4, 5], "start": "15:00", "end": "18:00",
            "applies_to": "all", "source_url": "https://x.example/", **kw}


GROUP = [place("coast", "Coast Restaurant", "https://www.glowbalgroup.com/coast", "1054 Alberni Street"),
         place("glowbal", "Glowbal", "https://www.glowbalgroup.com/glowbal", "590 West Georgia Street"),
         place("ik", "Italian Kitchen", "https://www.glowbalgroup.com/italian-kitchen", "860 Burrard Street")]
CHAIN = [place("bp1", "Boston Pizza", "https://bostonpizza.com/en/locations/whyte.html", "10854 82 Avenue NW", "Boston Pizza"),
         place("bp2", "Boston Pizza", "https://bostonpizza.com/en/locations/south.html", "3303 Gateway Boulevard", "Boston Pizza"),
         place("bp3", "BP's Lounge", "https://bostonpizza.com/", "", "Boston Pizza")]


class Grouping(unittest.TestCase):
    def test_a_chain_is_still_one_website_read_once(self):
        sites = scrape.group_sites(CHAIN)
        self.assertEqual(list(sites), ["bostonpizza.com"])  # filed under its domain, as before: saved deals stay
        self.assertEqual(sites["bostonpizza.com"]["url"], CHAIN[0]["website"])
        self.assertEqual(len(sites["bostonpizza.com"]["branches"]), 3)
        self.assertNotIn("businesses", sites["bostonpizza.com"])

    def test_same_business_by_name(self):
        same = lambda a, b: scrape.same_business({"name": a}, {"name": b})  # noqa: E731
        self.assertTrue(same("Oretta", "Oretta Midtown"))
        self.assertTrue(same("Cockney Kings", "Cockney Kings Fish & Chips"))
        self.assertTrue(same("Sopra Sotto", "Sopra Sotto Pizzeria"))
        self.assertTrue(same("Café Crêpe", "Cafe Crepe"))
        self.assertFalse(same("Coast Restaurant", "Glowbal"))
        self.assertFalse(same("Cardero's", "The Sandbar"))
        self.assertFalse(same("Neptune BBQ House", "Neptune Seafood Restaurant"))
        self.assertFalse(same("Bar", "Bar Centrale"))  # too short to be "the same name, longer"

    def test_a_restaurant_groups_website_is_read_once_per_restaurant(self):
        sites = scrape.group_sites(GROUP)
        self.assertEqual(sorted(sites), ["glowbalgroup.com+coastrestaurant", "glowbalgroup.com+glowbal", "glowbalgroup.com+italiankitchen"])
        coast = sites["glowbalgroup.com+coastrestaurant"]
        self.assertEqual((coast["url"], [b["id"] for b in coast["branches"]]), ("https://www.glowbalgroup.com/coast", ["coast"]))
        self.assertEqual(coast["domain"], "glowbalgroup.com")
        self.assertEqual(coast["was"], "glowbalgroup.com")  # the page read until now: it keeps the saved deals
        self.assertNotIn("was", sites["glowbalgroup.com+glowbal"])
        self.assertEqual(len(coast["businesses"]), 3)
        self.assertEqual(len(coast["everyone"]), 3)

    def test_different_restaurants_that_list_the_very_same_page_stay_together(self):
        both = [place("k", "KFC/Taco Bell", "https://www.tacobell.ca/"), place("t", "KenTaco Bell", "http://tacobell.ca")]
        sites = scrape.group_sites(both)
        self.assertEqual(list(sites), ["tacobell.ca"])
        self.assertEqual(len(sites["tacobell.ca"]["businesses"]), 2)

    def test_places_with_no_website_are_left_out(self):
        self.assertEqual(scrape.group_sites([place("a", "No Site", "")]), {})


class NamesABusiness(unittest.TestCase):
    def test_named_after_at(self):
        d = deal("Holiday two-course meal", description="Two courses and a drink for $35 at Boccone.")
        self.assertTrue(scrape.names_business(d, ["Boccone trattoria veloce"]))
        self.assertFalse(scrape.names_business(d, ["Burger Federation"]))
        self.assertFalse(scrape.names_business(d, ["Corso"]))

    def test_one_common_word_is_not_a_name(self):
        d = deal("West Coast oysters", description="Fresh oysters from the coast, $2 each.")
        self.assertFalse(scrape.names_business(d, ["Coast Restaurant"]))
        self.assertTrue(scrape.names_business(deal("Oysters", description="$2 oysters at Coast."), ["Coast Restaurant"]))

    def test_named_by_its_own_page(self):
        d = deal("Lobster Nights", source_url="https://glowbalgroup.com/coast/cst-lobster-promo-7.pdf")
        self.assertTrue(scrape.names_business(d, ["Coast Restaurant"]))
        self.assertFalse(scrape.names_business(d, ["Glowbal"]))  # the domain isn't the page
        d = deal(source_url="https://www.warehousegroup.ca/el-furniture-warehouse-bloor-st")
        self.assertTrue(scrape.names_business(d, ["El Furniture Warehouse"]))
        self.assertFalse(scrape.names_business(d, ["The Dime Roadhouse"]))

    def test_full_name_in_the_text(self):
        d = deal("Prime Rib Sundays", description="Slow roasted prime rib every Sunday at Cardero's.")
        self.assertTrue(scrape.names_business(d, ["Cardero's"]))
        d = deal("Burger night", description="Burger Federation classic and a pint.")
        self.assertTrue(scrape.names_business(d, ["Burger Federation"]))

    def test_odd_values_dont_crash(self):
        self.assertFalse(scrape.names_business({"title": None, "source_url": None, "applies_to": [3, None]}, ["Coast Restaurant", ""]))
        self.assertFalse(scrape.names_business({"source_url": "http://[broken"}, ["Coast Restaurant"]))


class WhichBranches(unittest.TestCase):
    TORONTO = ["Toronto", "Ontario", "North York", "Scarborough", "Etobicoke"]
    VANCOUVER = ["Vancouver", "British Columbia", "Burnaby", "Richmond", "New Westminster"]

    def ids(self, applies_to, branches, allowed=()):
        return scrape.match_branches(applies_to, branches, allowed)

    def test_all_means_every_branch(self):
        self.assertEqual(self.ids("all", CHAIN), ["bp1", "bp2", "bp3"])
        self.assertEqual(self.ids(None, CHAIN), ["bp1", "bp2", "bp3"])

    def test_the_same_address_written_two_ways(self):
        bg = [place("a", "Blowers & Grafton", "https://bg.example/", "6255 Currents Drive NW"),
              place("b", "Blowers & Grafton", "https://bg.example/", "10550 Whyte Avenue NW"),
              place("c", "Blowers & Grafton", "https://bg.example/", "")]
        self.assertEqual(self.ids(["10550 82 Ave NW, Edmonton"], bg), ["b"])

    def test_a_street_named_without_its_number(self):
        sb = [place("q", "Smoque N' Bones", "https://s.example/", "869 Queen Street West"),
              place("b", "Smoque N' Bones", "https://s.example/", "30 Baldwin Street")]
        self.assertEqual(self.ids(["Queen West"], sb), ["q"])
        self.assertEqual(self.ids(["Baldwin St."], sb), ["b"])

    def test_a_numbered_street_is_a_street_not_a_house_number(self):
        edm = [place("a", "Wing Place", "https://w.example/", "10150 104 Street NW"), place("b", "Wing Place", "https://w.example/", "8882 170 Street NW")]
        self.assertEqual(self.ids(["104 St"], edm), ["a"])
        self.assertEqual(self.ids(["170 Street"], edm), ["b"])

    def test_a_branch_named_by_its_name(self):
        o = [place("m", "Oretta Midtown", "http://oretta.to", ""), place("k", "Oretta", "http://oretta.to", "633 King Street West")]
        self.assertEqual(self.ids(["Midtown"], o), ["m"])

    def test_a_neighbourhood_we_cant_place_keeps_every_branch(self):
        o = [place("a", "Oretta", "http://oretta.to", "633 King Street West"), place("b", "Oretta", "http://oretta.to", "")]
        self.assertEqual(self.ids(["Midtown"], o, self.TORONTO), ["a", "b"])
        self.assertEqual(self.ids(["Burnaby", "New Westminster"], o, self.VANCOUVER), ["a", "b"])  # areas Foodish covers

    def test_only_at_places_in_other_towns_means_no_branch_here(self):
        myst = [place("a", "Myst Asian Bistro", "https://m.example/", "2028 West 41st Avenue")]
        self.assertEqual(self.ids(["6225 200 St, Langley, BC V2Y 1A2"], myst, self.VANCOUVER), [])
        self.assertEqual(self.ids(["Brampton", "Milton"], CHAIN, self.TORONTO), [])
        self.assertEqual(self.ids(["Downtown Toronto", "Markham"], CHAIN, self.TORONTO), ["bp1", "bp2", "bp3"])

    def test_a_street_named_after_a_town_is_not_that_town(self):
        self.assertFalse(scrape.named_outside("Victoria Drive", self.VANCOUVER))
        self.assertFalse(scrape.named_outside("1420 Kingston Road", self.TORONTO))
        self.assertTrue(scrape.named_outside("Victoria", self.VANCOUVER))
        self.assertFalse(scrape.named_outside("Burnaby", self.VANCOUVER))  # covered: never "outside"

    def test_a_different_street_number_is_a_different_place(self):
        hs = [place("a", "Howe Sound Taphouse", "https://h.example/", "41 Columbia Street")]
        self.assertFalse(scrape.place_matches("411 Columbia St, New Westminster", hs[0]))


class Publishing(unittest.TestCase):
    PLACES = ["Vancouver", "British Columbia", "Burnaby"]

    def publish(self, restaurants, saved):
        sites = scrape.group_sites(restaurants)
        cache = {k: {"ok_at": "2026-12-20", "deals": v} for k, v in saved.items()}
        deals, elsewhere, not_ours = scrape.site_deals(sites, cache, "2026-12-20", self.PLACES)
        return {d["id"]: d["restaurant_ids"] for d in deals}, elsewhere, not_ours

    def test_each_restaurant_of_a_group_gets_only_its_own_deals(self):
        out, _, _ = self.publish(GROUP, {"glowbalgroup.com+coastrestaurant": [deal("Lobster Nights")],
                                         "glowbalgroup.com+glowbal": [deal("Steak night", price="$40")]})
        self.assertEqual(out, {"glowbalgroup.com+coastrestaurant-0": ["coast"], "glowbalgroup.com+glowbal-0": ["glowbal"]})

    def test_a_deal_that_names_a_sister_restaurant_is_not_shown_here(self):
        # Glowbal's own page links to the group's promotions page, which lists Coast's lobster night
        lobster = deal("Lobster Nights", source_url="https://www.glowbalgroup.com/coast/lobster.pdf")
        out, _, not_ours = self.publish(GROUP, {"glowbalgroup.com+glowbal": [lobster, deal("Steak night", price="$40")]})
        self.assertEqual(out, {"glowbalgroup.com+glowbal-1": ["glowbal"]})
        self.assertEqual(not_ours, 1)

    def test_a_deal_that_gives_a_sister_restaurants_address_goes_there(self):
        d = deal("Wine Wednesday", applies_to=["Italian Kitchen, 860 Burrard Street"])
        out, _, _ = self.publish(GROUP, {"glowbalgroup.com+coastrestaurant": [d]})
        self.assertEqual(out, {"glowbalgroup.com+coastrestaurant-0": ["ik"]})

    def test_restaurants_sharing_one_page_get_the_deal_that_names_them(self):
        airport = [place("b", "Boccone trattoria veloce", "https://www.torontopearson.com/dine"),
                   place("c", "Corso", "https://www.torontopearson.com/dine"),
                   place("l", "Lee Kitchen", "https://www.torontopearson.com/dine")]
        holiday = deal("Holiday two-course meal", description="Two courses and a drink for $35 at Boccone.")
        out, _, _ = self.publish(airport, {"torontopearson.com": [holiday, deal("Airport happy hour", price="$6")]})
        self.assertEqual(out, {"torontopearson.com-0": ["b"], "torontopearson.com-1": ["b", "c", "l"]})

    def test_the_same_deal_found_once_per_branch_page_is_listed_once(self):
        oretta = [place("a", "Oretta", "http://oretta.to", "633 King Street West"), place("b", "Oretta", "http://oretta.to", "")]
        saved = [deal("Aperitivo happy hour", applies_to=["Midtown"]), deal("Late aperitivo", start="21:00", end=None, applies_to=["Midtown"]),
                 deal("Aperitivo happy hour", applies_to=["Downtown"]), deal("Late aperitivo", start="21:00", end=None, applies_to=["Downtown"])]
        out, _, _ = self.publish(oretta, {"oretta.to": saved})
        self.assertEqual(out, {"oretta.to-0": ["a", "b"], "oretta.to-1": ["a", "b"]})  # ids of the first of each stay as they were

    def test_two_deals_that_differ_only_in_price_are_both_kept(self):
        rt = [place("a", "Round Table Pizza", "https://rt.example/")]
        out, _, _ = self.publish(rt, {"rt.example": [deal("2 Large Pizzas", price="$40.80"), deal("2 Large Pizzas", price="$45.10")]})
        self.assertEqual(sorted(out), ["rt.example-0", "rt.example-1"])

    def test_a_deal_only_for_another_town_is_left_out(self):
        myst = [place("a", "Myst Asian Bistro", "https://m.example/", "2028 West 41st Avenue")]
        out, elsewhere, _ = self.publish(myst, {"m.example": [deal(applies_to=["6225 200 St, Langley, BC V2Y 1A2"])]})
        self.assertEqual((out, elsewhere), ({}, 1))

    def test_an_expired_deal_is_still_left_out(self):
        out, _, _ = self.publish(CHAIN, {"bostonpizza.com": [deal(valid_until="2026-12-19"), deal("Pasta Tuesday", valid_until="2026-12-20")]})
        self.assertEqual(out, {"bostonpizza.com-1": ["bp1", "bp2", "bp3"]})


if __name__ == "__main__":
    unittest.main()
