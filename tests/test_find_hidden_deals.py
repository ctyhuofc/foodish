"""Deals the robot used to miss (Nov 2026, reported by a user): happy hours under another name ("aperitivo",
"Stock Hour"), happy hours in a PDF menu, and branch pages a server sends without saying they are web pages.
No network: responses are fakes."""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import scrape  # noqa: E402


def response(body=b"", status=200, ctype="text/html"):
    r = requests.Response()
    r.status_code, r.url = status, "https://x.ca/"
    if ctype is not None:
        r.headers["content-type"] = ctype
    r.raw = io.BytesIO(body)
    return r


def fake_get(make):
    """Patch scrape so get()/get_pdf() read `make()` instead of the network, with robots.txt allowing all."""
    return [mock.patch.object(scrape, "bounded", lambda fn, *a, **kw: fn(*a, opener=lambda url, **k: make(), **kw)
                              if fn is scrape.download else fn(*a, **kw)),
            mock.patch.object(scrape, "allowed", lambda url: True)]


def tiny_pdf(text: str) -> bytes:
    """A one-page PDF with `text` on it, one line per line (written by hand: no PDF library needed)."""
    lines = text.split("\n")
    ops = "BT /F1 12 Tf 14 TL 40 760 Td " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


class OtherNamesForHappyHour(unittest.TestCase):
    def test_aperitivo_and_named_hours_count_as_deal_words(self):
        for text in ["Aperitivo food & drink\nMonday to Friday 2 to 7",
                     "STOCK HOUR\nMonday-Thursday | 3-6pm",
                     "Social hour daily 4-6",
                     "Apéro du jeudi"]:
            self.assertTrue(scrape.DEAL_WORDS.search(text), text)

    def test_an_ordinary_hour_is_not_a_deal_word(self):
        for text in ["We are open until midnight.", "Allow one hour for delivery.", "Hours & location"]:
            self.assertFalse(scrape.DEAL_WORDS.search(text), text)

    def test_links_to_aperitivo_or_a_named_hour_are_followed_but_not_opening_hours(self):
        home = """<a href="/aperitivo">Aperitivo</a><a href="/stock-hour">Stock Hour</a>
                  <a href="/hours">Hours</a><a href="/about">About us</a>"""
        links = scrape.candidate_links(home, "https://x.ca/")
        self.assertIn("https://x.ca/aperitivo", links)
        self.assertIn("https://x.ca/stock-hour", links)
        self.assertNotIn("https://x.ca/hours", links)
        self.assertNotIn("https://x.ca/about", links)

    def test_a_menu_page_only_takes_a_slot_left_over(self):
        home = """<a href="/menus">Menus</a><a href="/specials">Specials</a><a href="/happy-hour">Happy hour</a>
                  <a href="/events">Events</a><a href="/weekly">Weekly</a><a href="/promo">Promos</a>"""
        links = scrape.candidate_links(home, "https://x.ca/")
        self.assertEqual(len(links), scrape.MAX_PAGES_PER_SITE - 1)
        self.assertNotIn("https://x.ca/menus", links)
        self.assertIn("https://x.ca/menus", scrape.candidate_links('<a href="/menus">Menus</a>', "https://x.ca/"))


class HappyHourByItsShape(unittest.TestCase):
    """A time window with prices under it is a possible deal, whatever it's called (no deal word needed)."""
    DEALS = {
        "no name, no $": "Bar menu\nMon–Fri 3–6\nbeer 5\nwine 7\nnachos 9",
        "STOCK": "STOCK\nHOUR\nMonday-Thursday|3-6pm\nCOCKTAILS\n10\nAPEROL SPRITZ (2oz/alc)\nBEER\n5\nWINE (5oz/alc)\n5",
        "Oretta": "aperitivo\nMONDAY TO FRIDAY\n2 TO 7\n&\n9 TO CLOSE\nat the bar\n7\nROSSO\n10\nPROSECCO",
        "24h clock": "Lounge\n15:00–18:00\nPints $6\nWells $5",
        "late night": "Late night\n9pm to close\nWings 1.00\nTacos 3",
    }
    NOT_DEALS = {
        "opening hours": "Hours\nMon-Fri 11am-10pm\nSat 10am-11pm\nBurger $16\nSalad $14",
        "opening hours, no heading": "Mon-Fri 11am-10pm\nSat 10am-11pm\nBurger $16\nSalad $14",
        "open daily": "Open daily 11-10\nBurger 16\nSalad 14",
        "kitchen": "Kitchen 4-9pm\nBurger 16\nSalad 14",
        "party size": "Groups of 2-8 guests on Friday\nBurger $16\nSalad $14",
        "phone": "Call 416-489-1020 Monday\nBurger $16\nSalad $14",
        "a window with nothing priced under it": "Patio party Friday 3-6pm\nLive music\nDJ Sam",
        "a menu with no window": "Mains\nBurger 16\nSteak 38\nSalad 14",
    }

    def test_deal_windows_are_found(self):
        for name, text in self.DEALS.items():
            self.assertTrue(scrape.deal_windows(text.splitlines()), name)

    def test_opening_hours_and_other_ranges_are_not(self):
        for name, text in self.NOT_DEALS.items():
            self.assertFalse(scrape.deal_windows(text.splitlines()), name)

    def test_a_deal_window_alone_is_enough_to_ask_the_ai(self):
        text = self.DEALS["no name, no $"]
        self.assertFalse(scrape.DEAL_WORDS.search(text))
        self.assertTrue(scrape.looks_like_deal(text))
        self.assertFalse(scrape.looks_like_deal(self.NOT_DEALS["a menu with no window"]))
        self.assertFalse(scrape.looks_like_deal(None))

    def test_the_whole_menu_under_a_window_reaches_the_ai(self):
        menu = ["Welcome"] * 10 + ["Bar menu", "Mon–Fri 3–6"] + [f"Item {n}\n{n + 4}" for n in range(12)]
        page = "<html><body>" + "".join(f"<p>{x}</p>" for x in "\n".join(menu).split("\n")) + "</body></html>"
        with mock.patch.object(scrape, "get", lambda url: page if url == "https://x.ca/" else None), \
             mock.patch.object(scrape.time, "sleep", lambda s: None):
            text = scrape.read_site("https://x.ca/", {})
        self.assertIn("Item 0", text)
        self.assertIn("Item 11", text)  # far below the window, but part of its menu

    def test_window_lengths(self):
        for a, b, hours in [("3", "6pm", 3), ("2", "7", 5), ("11am", "10pm", 11), ("15:00", "18:00", 3),
                            ("4:30 pm", "6:30 pm", 2), ("11", "2", 3), ("9pm", "close", None)]:
            self.assertEqual(scrape._span_hours(a, b), hours, f"{a}-{b}")


class PdfMenus(unittest.TestCase):
    def test_deal_looking_pdfs_are_found_even_on_another_host(self):
        html = """<a href="https://cdn.example.com/6aa1_Oretta%20Aperitivo%20(Midtown).pdf">Midtown</a>
                  <a href="/files/dinner.pdf">Dinner menu</a>
                  <a href="/files/x9.pdf">Happy Hour</a>
                  <a href="/files/aperitivo.jpg">Aperitivo</a>"""
        links = scrape.pdf_links(html, "https://oretta.to/menus")
        self.assertEqual(sorted(links), sorted(["https://cdn.example.com/6aa1_Oretta%20Aperitivo%20(Midtown).pdf",
                                                "https://oretta.to/files/x9.pdf"]))

    def test_a_pdf_menus_text_is_read(self):
        pdf = tiny_pdf("STOCK HOUR\nMonday-Thursday | 3-6pm\nBEER 5\nHouse Lager")
        patches = fake_get(lambda: response(pdf, ctype="application/pdf"))
        with patches[0], patches[1]:
            text = scrape.get_pdf("https://x.ca/stock-hour.pdf")
        self.assertIn("STOCK HOUR", text)
        self.assertIn("Monday-Thursday | 3-6pm", text)

    def test_something_that_is_not_a_pdf_or_is_broken_is_skipped(self):
        for body, reason in [(b"<html>nope</html>", "not a PDF"), (b"%PDF-1.4 garbage", None)]:
            scrape.REASONS.clear()
            patches = fake_get(lambda _b=body: response(_b, ctype="application/pdf"))
            with patches[0], patches[1]:
                self.assertIsNone(scrape.get_pdf("https://x.ca/m.pdf"))
            self.assertIn("https://x.ca/m.pdf", scrape.REASONS)
            if reason:
                self.assertEqual(scrape.REASONS["https://x.ca/m.pdf"], reason)

    def test_a_sites_pdf_menu_reaches_the_ai_whole(self):
        pages = {"https://x.ca/": '<html><body>' + "Welcome to our Italian kitchen. " * 20 +
                                  '<a href="/aperitivo.pdf">Aperitivo menu</a></body></html>'}
        pdf = tiny_pdf("aperitivo\nMONDAY TO FRIDAY 2 TO 7\n7\nROSSO\nBIANCO\n10\nPROSECCO")
        with mock.patch.object(scrape, "get", lambda url: pages.get(url)), \
             mock.patch.object(scrape, "get_pdf", lambda url: scrape.pdf_text(pdf)), \
             mock.patch.object(scrape.time, "sleep", lambda s: None):
            info = {}
            text = scrape.read_site("https://x.ca/", info)
        self.assertEqual(info["pdfs"], 1)
        self.assertIn("### PAGE: https://x.ca/aperitivo.pdf", text)
        self.assertIn("ROSSO", text)  # the whole menu, not only the lines near a price


class PagesWithoutAType(unittest.TestCase):
    def test_a_page_sent_without_a_content_type_is_read_if_it_looks_like_html(self):
        body = b"<!DOCTYPE html><html><body><p>Pickle Barrel 2300 Yonge St, Toronto</p></body></html>"
        patches = fake_get(lambda: response(body, ctype=None))
        with patches[0], patches[1]:
            self.assertIn("Pickle Barrel", scrape.get("https://x.ca/branch"))

    def test_bytes_that_are_not_a_page_still_are_not_read(self):
        scrape.REASONS.clear()
        patches = fake_get(lambda: response(b"\x89PNG....", ctype=None))
        with patches[0], patches[1]:
            self.assertIsNone(scrape.get("https://x.ca/branch"))
        self.assertEqual(scrape.REASONS["https://x.ca/branch"], "not a web page (unknown type)")


class TorontoHandAdditions(unittest.TestCase):
    def test_hand_added_toronto_deals_are_well_formed(self):
        deals = json.loads((ROOT / "data/toronto/manual_deals.json").read_text())
        extra = {r["id"] for r in json.loads((ROOT / "data/toronto/extra_restaurants.json").read_text())}
        known = {r["id"] for r in json.loads((ROOT / "data/toronto/restaurants.json").read_text())} | extra
        for d in deals:
            self.assertTrue(set(d["days"]) <= set(range(7)), d["id"])
            self.assertTrue(set(d["categories"]) <= set(scrape.llm.CATEGORIES), d["id"])
            # each deal points at a place we know of, or carries its own location until the next discovery run
            self.assertTrue(set(d["restaurant_ids"]) <= known or d.get("locations"), d["id"])


if __name__ == "__main__":
    unittest.main()
