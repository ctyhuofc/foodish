"""Step 2 (daily): visit each restaurant website, pull out its deals, publish each city's deals.json
(Edmonton: data/deals.json, others: data/<city>/deals.json; the list of cities is cities.json).

Why it's cheap:
  * One visit per *website*, not per location — a chain like Boston Pizza is read once and
    the deals are applied to every branch in that city. (Different restaurants that share one website,
    like a restaurant group's, are each read on their own page: see group_sites.)
  * Change detection — each site's text is fingerprinted. If nothing changed since yesterday
    (true for most "Wing Wednesday"-type deals), the saved deals are reused and no AI call is made.
    The same lines in another order are not a change (see fingerprint).
  * Keyword pre-filter — pages with no price/deal words never reach the AI.
  * Hard caps — MAX_LLM_CALLS per run and MONTHLY_LLM_CALLS per month.
  * Optionally (LLM_BATCH=1), a city's changed sites go to the AI together as one batch, at half the
    price, instead of one request at a time. Which sites are read, and how often, stays the same; a site
    the batch has no answer for is read the normal way the same morning (see run_city, step 2).

Usage:  python pipeline/scrape.py                      (every city; needs LLM_API_KEY in the environment)
        python pipeline/scrape.py vancouver            (one city)
        python pipeline/scrape.py vancouver --limit 30 (try it on 30 sites first)
"""
import argparse
import concurrent.futures as cf
import contextlib
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import collections
import sys

import requests
from bs4 import BeautifulSoup

import cities
import deal_state as ds  # shared deal-timing rules (spec/deal-states.json)
import robots  # robots.txt, read as the standard says
import site_state as ss  # the per-site lifecycle: unchanged / extracted / deferred_budget / ...
import llm  # llm.requests_made: every request sent to the AI, for the limits below; llm.tokens_used: what they cost
from llm import PROMPT_VERSION, UnreadableReply, extract_deals

ROOT = Path(__file__).resolve().parent.parent

BOT = "FoodishBot"  # the name robots.txt rules are matched against
UA = "Mozilla/5.0 (compatible; FoodishBot/1.0; +https://www.foodish.ca/bot)"
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-CA,en;q=0.8"}
REASONS = {}  # url -> why it couldn't be read (for the diagnostics report)
LANDED = {}   # url -> the address its page really came from, when the site sent us on (moved to a new name)
# Happy hours go by other names: "aperitivo" (Oretta), "Stock Hour" (STOCK Bar), "social hour", "apéro".
# So a link to "…-hour" (not "hours", the opening-hours page) or "aperitivo" counts as a deal link, and a
# menu page is read too (last, if there's room), because that's where PDF menus are usually linked from.
DEAL_LINK = re.compile(r"special|deal|promo|happy[-_ ]?hour|offer|feature|daily|weekly|wing|taco[-_ ]?tue|events?|what'?s[-_ ]on|lto|limited"
                       r"|aperiti|ap[eé]ro|hour(?!s)", re.I)
MENU_LINK = re.compile(r"\bmenus?\b", re.I)
DEAL_WORDS = re.compile(r"(\$\s?\d|\d\s?¢|half[- ]?price|1/2 price|happy hour|% off|bogo|buy one|two for|2 for|special|wing (night|wednesday)|kids eat free|daily deal"
                        r"|aperitiv|ap[eé]ro\b"
                        # a named "hour" followed by its days or times: "Stock Hour\nMonday-Thursday | 3-6pm"
                        r"|\b[a-z]+ hour\b[\s|:–-]*(?:mon|tue|wed|thu|fri|sat|sun|daily|every|\d))", re.I)
MAX_PAGES_PER_SITE = 5
MAX_PDFS_PER_SITE = 2   # deal-looking PDF menus read per site ("Aperitivo menu.pdf", "Happy hour.pdf")
PDF_PAGES = 6           # only the first few pages of a PDF are read
PDF_CHARS = 20_000      # most text kept from one PDF
MAX_CHARS = 14000
REMOVED = ROOT / "data" / "removed.json"  # restaurants that asked to be taken off Foodish (shared by every city)
STALE_DAYS = 14  # keep a site's last known deals this long if the site is temporarily down
TODAY = dt.date.today().isoformat()


def write_whole(path: Path, text: str) -> None:
    """Save a file so that it is either the old one or the new one, never an empty or half-written one:
    the text goes to a temporary file next to it, which then takes its place. (Before Dec 2026 the published
    deals.json was opened, emptied, and only then written: one character that can't be saved left the app
    reading a 0-byte file.) A character that can't be saved is written as its \\u code instead of stopping the run."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_bytes(text.encode("utf-8", "backslashreplace"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)  # nothing left behind for "Save updated data" to commit


def removed_sites() -> set[str]:
    """Domains in data/removed.json: never fetched, and their deals are cleared on the next run."""
    try:
        raw = json.loads(REMOVED.read_text())
    except (OSError, ValueError):
        return set()
    return {site_host(u.strip()) for u in raw.get("sites", []) if isinstance(u, str) and u.strip()} - {""}


def domain(url):
    """The key a website is saved under in sites.json and report.json. Don't change it: the saved deals are filed by it."""
    return urlparse(url).netloc.lower().removeprefix("www.")


def site_host(url) -> str:
    """The website's bare name, for matching removal requests: 'https://user@WWW.X.ca.:443/menu' -> 'x.ca'.
    (domain() keeps the port and the rest, so 'x.ca:443' would slip past a removal request for 'x.ca'.)"""
    try:
        host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    except ValueError:
        return ""
    return host.rstrip(".").removeprefix("www.")


# ---------------- fetching ----------------
# Every download has limits, so one broken or hostile website can't stall or crash the whole run
# (a server that sends one byte every few seconds, or a small "zip bomb" that unzips to gigabytes).
PAGE_BYTES = 8_000_000    # largest page we read (after unzipping); some site builders make 4 MB home pages
ROBOTS_BYTES = 500_000    # how much of a robots.txt we read; the rest is ignored (as Google does, RFC 9309)
ROBOTS_RETRY_PAUSE = 5    # seconds before asking once more for a robots.txt that failed (often a passing hiccup)
FETCH_SECONDS = 30        # one download, start to finish, redirects included
TIMEOUTS = (10, 15)       # seconds to connect; seconds of silence allowed while reading
HARD_SECONDS = FETCH_SECONDS + TIMEOUTS[1]  # give up on a download after this, whatever it is stuck on
SITE_SECONDS = 90         # after this long on one site, don't open more of its pages
CHUNK = 16_384            # read in small pieces, so an unzipped piece can't be huge before it's counted
MAX_REDIRECTS = 5         # a page that sends us on more often than this isn't read
TOO_LARGE, TOO_SLOW = "too large", "too slow"  # reasons in report.json
TOO_MANY_REDIRECTS = "too many redirects"
ADDRESS_NOT_ALLOWED = "address not allowed"    # not a plain public web address (see check_address); never opened
ROBOTS_UNAVAILABLE = "robots.txt unavailable"  # its robots.txt couldn't be read today, so the site isn't either
CANT_CONNECT = "can't connect (site down or domain gone)"


class FetchStopped(Exception):
    """A download was stopped before it finished; the message is the reason for report.json
    (TOO_LARGE, TOO_SLOW, TOO_MANY_REDIRECTS, ADDRESS_NOT_ALLOWED, or a robots.txt answer)."""


# ---- only public web addresses ----
# A website's address comes from OpenStreetMap or Overture (anyone can edit them), and a site can send us on
# anywhere. Without this check a link could make the robot open pages on GitHub's own private network (for
# example 169.254.169.254, where cloud machines keep their secrets) or on the machine itself (127.0.0.1).
def public_ip(text) -> bool:
    """True for an address on the public internet; False for private, local, loopback, link-local and the like."""
    try:
        ip = ipaddress.ip_address(str(text).split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:  # ::ffff:10.0.0.1 is really 10.0.0.1
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def numeric_host(host):
    """Browsers (and the system's own lookup) read some odd-looking hosts as plain IPv4 addresses:
    2130706433, 0x7f000001, 127.1 and 0177.0.0.1 are all 127.0.0.1. Returns the address such a host means
    ("127.0.0.1"), "" if it looks numeric but isn't a valid address, or None if it is an ordinary name."""
    parts = host.split(".")
    if not re.fullmatch(r"\d+|0[xX][0-9a-fA-F]*", parts[-1]):
        return None  # a name: the browsers' rule is that only a numeric last part makes it an address
    if len(parts) > 4:
        return ""
    numbers = []
    for part in parts:
        try:
            if re.fullmatch(r"0[xX][0-9a-fA-F]*", part):
                numbers.append(int(part[2:] or "0", 16))
            elif re.fullmatch(r"0[0-7]+", part):
                numbers.append(int(part, 8))
            elif re.fullmatch(r"\d+", part):
                numbers.append(int(part))
            else:
                return ""
        except ValueError:
            return ""
    if any(n > 255 for n in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        return ""
    value = numbers[-1] + sum(n << (8 * (3 - i)) for i, n in enumerate(numbers[:-1]))
    return str(ipaddress.IPv4Address(value))


_addresses = {}  # host name -> its addresses, looked up once per run


def _lookup(host):
    """Every address a host name points to (the real DNS lookup). Raises OSError if it has none."""
    if host not in _addresses:
        _addresses[host] = {a[4][0] for a in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}
    return _addresses[host]


def check_address(url, lookup=_lookup):
    """Raise FetchStopped(ADDRESS_NOT_ALLOWED) unless `url` is http(s), has no hidden login ('user@'), and its
    host is on the public internet: every address its name points to (looked up with `lookup`) must be public.
    A name that doesn't exist raises requests' ConnectionError, so the site is "can't connect" as before.
    `lookup=None` skips the name lookup (the tests' fake downloads); a bare IP address is still checked."""
    try:
        p = urlparse(url)
        host = (p.hostname or "").rstrip(".")
        p.port  # noqa: B018  raises ValueError on a broken port
    except ValueError:
        raise FetchStopped(ADDRESS_NOT_ALLOWED) from None
    if p.scheme not in ("http", "https") or not host or p.username is not None or "@" in p.netloc \
            or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise FetchStopped(ADDRESS_NOT_ALLOWED)
    try:
        ipaddress.ip_address(host.split("%")[0])
        addresses = {host}  # a bare IP address
    except ValueError:
        odd = numeric_host(host)  # 2130706433, 0x7f.1: an address in disguise
        if odd is not None and not (odd and public_ip(odd)):
            raise FetchStopped(ADDRESS_NOT_ALLOWED) from None
        if lookup is None:
            return
        try:
            addresses = lookup(host)
        except (OSError, UnicodeError) as e:
            raise requests.exceptions.ConnectionError(f"no address for {host}") from e
        if not addresses:
            raise requests.exceptions.ConnectionError(f"no address for {host}")
    if not all(public_ip(a) for a in addresses):
        raise FetchStopped(ADDRESS_NOT_ALLOWED)


def connected_to(r):
    """The address a response really came from ("93.184.216.34"), or None if that can't be told
    (the tests' fake downloads, or a connection that has already been handed back)."""
    try:
        return r.raw.connection.sock.getpeername()[0]
    except Exception:  # noqa: BLE001  no such thing on a fake or finished response
        return None


def download(url, limit, want=lambda r: True, deadline=FETCH_SECONDS, clock=time.monotonic, opener=None,
             lookup=None, robots=None, truncate=False):
    """(response, body bytes) for `url`, reading at most `limit` bytes within `deadline` seconds, or
    FetchStopped. With truncate=True a longer body is cut at `limit` instead (robots.txt).
    The body is only read when want(response) says so (else it is None): a 404 isn't
    downloaded. The response is always closed. `clock`, `opener` and `lookup` are swapped in by the tests
    (with a fake `opener` and no `lookup`, host names aren't looked up).
    Redirects are followed here, one at a time (at most MAX_REDIRECTS), so every address is checked before it
    is opened (check_address), and `robots(url)` (from get(): None, or why not) is asked about each new one."""
    start = clock()
    lookup = lookup or (_lookup if opener is None else None)
    # Cookies a site sets while sending us on, for this one download only. Some sites answer a first visit with
    # "here is a cookie, now load the page again"; without it sent back they go round until "too many redirects".
    cookies = requests.cookies.RequestsCookieJar()
    for hop in range(MAX_REDIRECTS + 1):
        check_address(url, lookup)
        if hop and robots and robots(url):
            raise FetchStopped(robots(url))
        if clock() - start > deadline:
            raise FetchStopped(TOO_SLOW)
        r = (opener or requests.get)(url, headers=HEADERS, timeout=TIMEOUTS, stream=True, allow_redirects=False,
                                     cookies=cookies)
        peer = connected_to(r)
        if peer and not public_ip(peer):
            # The name was checked above, but it is looked up a second time to connect, and a hostile name
            # can answer differently the second time (a public address first, then 127.0.0.1). So the
            # address actually connected to is checked too, before a byte of the answer is read or followed.
            r.close()
            raise FetchStopped(ADDRESS_NOT_ALLOWED)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            cookies.update(getattr(r, "cookies", None) or {})  # (a test's stand-in answer may carry none)
            r.close()
            url = urljoin(url, r.headers["location"])
            continue
        break
    else:
        raise FetchStopped(TOO_MANY_REDIRECTS)
    try:
        if not want(r):
            return r, None
        size = r.headers.get("content-length", "")
        if size.isdigit() and int(size) > limit and not truncate:
            raise FetchStopped(TOO_LARGE)
        body = bytearray()
        for chunk in r.iter_content(CHUNK):  # unzipped as it comes
            body += chunk
            if len(body) > limit:
                if truncate:
                    return r, bytes(body[:limit])
                raise FetchStopped(TOO_LARGE)
            if clock() - start > deadline:
                raise FetchStopped(TOO_SLOW)
        return r, bytes(body)
    finally:
        r.close()


def bounded(fn, *args, seconds=None, **kw):
    """fn(*args, **kw), but give up after `seconds` (HARD_SECONDS). The timeouts above can't cover
    everything (a slow address lookup, headers sent a byte at a time), so the download runs in a helper
    thread; if it isn't back in time we move on and it finishes or fails by itself, unseen."""
    box = {}

    def run():
        try:
            box["ok"] = fn(*args, **kw)
        except BaseException as e:  # noqa: BLE001  handed back to the caller below
            box["err"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(HARD_SECONDS if seconds is None else seconds)
    if t.is_alive():
        raise FetchStopped(TOO_SLOW)
    if "err" in box:
        raise box["err"]
    return box["ok"]


def _guess_encoding(body):
    """What requests' r.apparent_encoding does: guess the text encoding from the bytes."""
    from requests.compat import chardet
    return chardet.detect(body)["encoding"] if chardet else None


# The encodings web pages are really written in. A page names its own encoding, and Python knows some that
# aren't for text at all: "punycode" takes hours on a big page, "unicode_escape" lets a page slip in characters
# that can't be saved to a file. Any other name is ignored and the encoding is guessed from the bytes.
TEXT_ENCODING = re.compile(
    r"utf[-_]?(?:8|16|32)(?:[-_]?(?:le|be|sig))?|(?:us[-_]?)?ascii|latin[-_]?1|iso[-_]?8859[-_]?\d{1,2}|(?:windows|cp)[-_]?125\d"
    r"|cp(?:437|850|866|932|936|949|950)|big5(?:[-_]?hkscs)?|gbk|gb2312|gb18030|shift[-_]?jis|sjis|euc[-_]?(?:jp|kr)"
    r"|iso[-_]?2022[-_]?(?:jp|kr)|koi8[-_]?[ru]|mac[-_]?roman|tis[-_]?620", re.I)


def as_text(body, encoding):
    """Bytes -> text, the way requests' r.text does it (guess the encoding if none is given)."""
    if encoding and not TEXT_ENCODING.fullmatch(str(encoding).strip()):
        encoding = None
    try:
        return str(body, encoding or _guess_encoding(body) or "utf-8", errors="replace")
    except (LookupError, TypeError):
        return str(body, errors="replace")


def why_unread(e) -> str:
    """The reason for report.json when a download raised `e`."""
    if isinstance(e, FetchStopped):
        return str(e)
    if isinstance(e, requests.exceptions.SSLError):
        return "SSL error"
    if isinstance(e, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(e, requests.exceptions.ConnectionError):
        return CANT_CONNECT
    return f"error: {type(e).__name__}"


_robots = {}  # "https://site.ca" -> its robots.txt rules, or why the site can't be read today


def robots_rules(url):
    """The rules in the robots.txt of `url`'s site, read once per run (the internet's standard, RFC 9309):
      * read fine -> its rules (only the first ROBOTS_BYTES; some sites send a whole web page here)
      * no robots.txt (an answer in the 400s), or more than MAX_REDIRECTS redirects -> everything allowed
      * a server error (500s) or too slow, twice in a row -> nothing allowed today (ROBOTS_UNAVAILABLE).
        Before Nov 2026 this allowed everything. The site counts as unreachable today, so its saved deals are
        kept (site_state: unreachable, then gone after STALE_DAYS), not cleared like a site that says no.
      * the site can't be reached at all (no such name, refused, bad SSL, not a public address) -> that reason."""
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rules = _read_robots(base)
        if rules == ROBOTS_UNAVAILABLE:  # often a passing hiccup: ask once more before skipping the site today
            time.sleep(ROBOTS_RETRY_PAUSE)
            rules = _read_robots(base)
        _robots[base] = rules
    return _robots[base]


def _read_robots(base):
    """One try at `base`'s robots.txt: its rules, or the reason it can't be used (see robots_rules)."""
    try:  # download() itself doesn't ask about robots.txt here, so this never loops back
        r, body = bounded(download, base + "/robots.txt", ROBOTS_BYTES, want=lambda r: r.status_code == 200,
                          truncate=True)
        if r.status_code == 200:  # read as the standard says, * and $ included (pipeline/robots.py)
            if body.startswith(b"\xef\xbb\xbf"):
                # Saved from Windows Notepad: an invisible mark comes first, and it says the file is UTF-8
                # whatever the server claims. Left in, it hid the first line and every rule under it.
                return robots.parse(body[3:].decode("utf-8", "replace"))
            return robots.parse(as_text(body, requests.utils.get_encoding_from_headers(r.headers)))
        if 400 <= r.status_code < 500:
            return robots.parse("")
        return ROBOTS_UNAVAILABLE
    except Exception as e:  # noqa: BLE001
        why = why_unread(e)
        if why != TOO_MANY_REDIRECTS:
            return why if why in (CANT_CONNECT, "SSL error", ADDRESS_NOT_ALLOWED) else ROBOTS_UNAVAILABLE
        return robots.parse("")  # RFC 9309: past five redirects, treat it as if there were no robots.txt


def allowed(url):
    rules = robots_rules(url)
    return not isinstance(rules, str) and rules.can_fetch(BOT, url)


def robots_reason(url):
    """Why allowed(url) said no: its robots.txt blocks FoodishBot (READ_ROBOTS), or couldn't be read today."""
    rules = robots_rules(url)
    return rules if isinstance(rules, str) else ss.READ_ROBOTS


def _robots_say(url):
    """For download(): None if a page we are sent on to may be read, else why not."""
    return None if allowed(url) else robots_reason(url)


def _maybe_html(ctype) -> bool:
    """A content-type that is HTML, or missing ("", or only a charset): worth downloading to look at."""
    kind = (ctype or "").split(";")[0].strip().lower()
    return "html" in kind or kind == ""


def looks_like_html(body) -> bool:
    """True if a page's first bytes look like a web page (for servers that don't say what they sent)."""
    head = (body or b"")[:2000].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html")) or b"<html" in head or b"<head" in head


def get_pdf(url):
    """The text of a PDF menu, or None. Only the first PDF_PAGES pages and PDF_CHARS characters are kept.
    A PDF that is only a picture (a scanned or exported image) has no text to read and gives None."""
    if not allowed(url):
        REASONS[url] = robots_reason(url)
        return None
    try:
        r, body = bounded(download, url, PAGE_BYTES, want=lambda r: r.status_code == 200, robots=_robots_say)
        if r.status_code != 200:
            REASONS[url] = f"HTTP {r.status_code}"
            return None
        if not body.startswith(b"%PDF"):
            REASONS[url] = "not a PDF"
            return None
        text = pdf_text_apart(body)
    except Exception as e:  # noqa: BLE001  a broken or hostile PDF is skipped, never a crash
        REASONS[url] = why_unread(e)
        return None
    if not text.strip():
        REASONS[url] = "PDF has no text (picture only)"
        return None
    return text


def pdf_text(body: bytes) -> str:
    """Text from a PDF's first pages, one line per line (pypdf: plain Python, no outside programs)."""
    import io
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(body))
    out = []
    for pg in reader.pages[:PDF_PAGES]:
        out.append(pg.extract_text() or "")
        if sum(len(x) for x in out) > PDF_CHARS:
            break
    text = re.sub(r"[ \t]+", " ", "\n".join(out))
    return re.sub(r"\n\s*\n+", "\n", text).strip()[:PDF_CHARS]


PDF_SECONDS = 30  # a PDF's first pages take a fraction of a second to read; one that takes this long is stopped


def pdf_text_apart(body: bytes) -> str:
    """pdf_text(), run by a separate copy of this script that is stopped for good after PDF_SECONDS.
    Reading a PDF is pure computing: a helper thread (bounded) can't be stopped while it computes, so one
    crafted PDF kept a processor busy for the rest of the run and slowed every other site down. The copy
    gets the browser's bare settings: no AI key, no GitHub token."""
    try:
        done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--pdf-text"], input=body,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=browser_env(), timeout=PDF_SECONDS)
    except subprocess.TimeoutExpired:
        raise FetchStopped(TOO_SLOW) from None
    if done.returncode != 0:
        raise ValueError("unreadable PDF")
    return done.stdout.decode("utf-8", "replace")[:PDF_CHARS]


def get(url):
    if not allowed(url):
        REASONS[url] = robots_reason(url)
        return None
    try:
        # Some servers send a page without saying what it is (no content-type; Pickle Barrel's branch pages
        # did in Nov 2026). Those are downloaded too, and kept only if the bytes look like a web page.
        page = lambda r: r.status_code == 200 and _maybe_html(r.headers.get("content-type", ""))  # noqa: E731
        r, body = bounded(download, url, PAGE_BYTES, want=page, robots=_robots_say)
        ctype = r.headers.get("content-type", "")
        if r.status_code != 200:
            REASONS[url] = f"HTTP {r.status_code}"
            return None
        if "html" not in ctype and not (_maybe_html(ctype) and looks_like_html(body)):
            REASONS[url] = f"not a web page ({ctype.split(';')[0] or 'unknown type'})"
            return None
        if isinstance(getattr(r, "url", None), str) and r.url.startswith("http") and r.url != url:
            LANDED[url] = r.url  # we were sent on: the page's links belong to this address, not the one asked for
        if "charset" in ctype.lower():
            encoding = requests.utils.get_encoding_from_headers(r.headers)
        else:  # the page's own <meta charset>, else a guess from the bytes
            m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', body[:3000], re.I)
            encoding = m.group(1).decode() if m else (_guess_encoding(body) or "utf-8")
        return as_text(body, encoding)
    except Exception as e:  # noqa: BLE001  too slow, can't connect, address not allowed, ...
        REASONS[url] = why_unread(e)
    return None


# ---------------- the browser, for JavaScript-only sites ----------------
# Each page is opened by a separate copy of this script (render_page() below), so that:
#   * it can be stopped for sure after RENDER_SECONDS, even if the page's own code never lets go;
#   * the browser never sees the AI key or any other secret: it gets only BROWSER_ENV;
#   * a browser that crashes or eats memory takes down only that copy, not the run.
RENDER_SECONDS = 60
LAUNCH_FAILED = 3  # exit code: the browser didn't start (so the sandbox, not the page, is the problem)
BROWSER_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TMP", "TEMP", "LD_LIBRARY_PATH",
               "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "SYSTEMROOT")
_sandbox = {"on": True}  # turned off for the rest of the run if the sandboxed browser can't start
_sandbox_lock = threading.Lock()


def browser_env():
    """The few settings the browser needs, and nothing else (no LLM_API_KEY, no GitHub token)."""
    return {k: v for k, v in os.environ.items() if k.upper() in BROWSER_ENV or k.startswith("PLAYWRIGHT_")}


def browser_may_load(url) -> bool:
    """What the browser may load for a page: plain web addresses only, never 'localhost' or a bare private,
    loopback or link-local address (192.168.1.1, 127.0.0.1, the cloud's 169.254.169.254). Host names aren't
    looked up here (that would slow every picture down); the page itself was checked by get() first."""
    try:
        p = urlparse(url)
        host = (p.hostname or "").rstrip(".")
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        odd = numeric_host(host)  # the browser reads 2130706433 or 0x7f.1 as 127.0.0.1
        return True if odd is None else bool(odd) and public_ip(odd)  # None: a name, not an address
    return public_ip(host)


def render_page(url, sandbox):
    """In the separate copy: open `url` in Chromium and write its HTML to stdout (nothing if over PAGE_BYTES).
    The browser runs in Chromium's sandbox, can't download files, doesn't run the site's service worker,
    and every request it makes passes browser_may_load() first."""
    from playwright.sync_api import TimeoutError as GaveUpWaiting, sync_playwright
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(chromium_sandbox=sandbox, env=browser_env())
        except Exception:  # noqa: BLE001
            sys.exit(LAUNCH_FAILED)
        try:
            ctx = b.new_context(user_agent=UA, accept_downloads=False, service_workers="block")
            ctx.route("**/*", lambda route: route.continue_() if browser_may_load(route.request.url) else route.abort())
            pg = ctx.new_page()
            try:
                pg.goto(url, timeout=25000, wait_until="networkidle")
            except GaveUpWaiting:
                # "networkidle" waits for the page to stop talking to its server, and some never do: behind the
                # filter above, a tracking request can go on for good without reporting back (A&W, Pizza 73
                # and Taco Bell had drawn their pages, Dec 2026, and were thrown away after the 25 s). A page
                # that has drawn by then is kept. One still showing under 300 characters (the line read_site()
                # draws for an empty shell) fails as before: handed back, it would be read as "no deals".
                if len(visible_text(pg.content())) < 300:
                    raise
            html = pg.content().encode("utf-8", "replace")
        finally:
            b.close()
    if len(html) <= PAGE_BYTES:
        sys.stdout.buffer.write(html)


def _render_cmd(url, sandbox):
    return [sys.executable, str(Path(__file__).resolve()), "--render-page", url] + ([] if sandbox else ["--no-sandbox"])


def _render(url, sandbox):
    """(html or None, exit code) from one separate copy, stopped after RENDER_SECONDS."""
    try:
        proc = subprocess.Popen(_render_cmd(url, sandbox), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=browser_env(), start_new_session=True)
    except OSError:
        return None, 1
    try:
        out, _ = proc.communicate(timeout=RENDER_SECONDS)
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):  # TERM lets Playwright close its browser; then KILL
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                pass
            try:
                proc.communicate(timeout=5)
                break
            except subprocess.TimeoutExpired:
                continue
        return None, -1
    if proc.returncode != 0 or not out or len(out) > PAGE_BYTES:
        return None, proc.returncode
    return out.decode("utf-8", "replace"), 0


def render_js(url):
    """For sites that build their page with JavaScript. On in the daily workflow unless RENDER_JS=0."""
    if os.environ.get("RENDER_JS") != "1" or not allowed(url):
        return None
    html, code = _render(url, _sandbox["on"])
    if code == LAUNCH_FAILED and _sandbox["on"]:
        # GitHub's machines sometimes refuse the sandbox. Losing ~450 JavaScript-only sites silently would be
        # worse, so carry on without it, but say so once in the log.
        with _sandbox_lock:
            if _sandbox["on"]:
                _sandbox["on"] = False
                print("::warning title=Browser sandbox off::Chromium couldn't start with its sandbox, so "
                      "JavaScript-only sites are read without it this run. Check the workflow's browser step.")
        html, code = _render(url, False)
    return html


# ---- a happy hour by its shape, whatever it's called ----
# "Bar menu · Mon–Fri 3–6 · beer 5 · wine 7" has no deal word in it. What every happy hour has is a time window
# with several prices under it. So a window like "3-6pm", "2 TO 7", "15:00–18:00" or "9 to close", followed
# within a few lines by two or more prices (with or without a $), marks a possible deal, and the whole menu
# section under it goes to the AI, which decides whether it really is one. Opening hours ("Open daily 11-10",
# "Kitchen hours") are not deal windows.
# The space before "pm" is inside the optional part on purpose. As "\d…\s*(?:pm)?" followed by "\s*", the two
# "\s*" in a row made a long run of spaces after a number take time that grows with its square: one page with
# "5" and 40,000 spaces held up every site for 38 seconds, and a full-size page would outlast the whole run.
_T = r"\d{1,2}(?:[:.]\d{2})?(?:\s*[ap]\.?m\.?)?"
TIME_WINDOW = re.compile(rf"(?<![\d$.,/-])({_T})\s*(?:-|–|—|to|until|till)\s*({_T}|close|closing)(?![\d%/-])", re.I)
DAY_WORD = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b|\bdaily\b|\bweekdays?\b|\bevery ?day\b", re.I)
NOT_A_DEAL_WINDOW = re.compile(r"\b(?:open|opening|hours|closed|kitchen|delivery|pick-?up|take-?out|reservations?|"
                               r"office|patio opens|doors|call|phone|ages?|years?|people|guests|seats?)\b", re.I)
PRICE = re.compile(r"\$\s?\d{1,3}(?:\.\d{2})?|(?<![\d.:/$-])\b\d{1,2}(?:\.\d{2})?\b(?![\d:/%-]|\s*(?:[ap]\.?m|oz|ml|cl|l\b|g\b|kg|lb|"
                   r"min|hr|hour|people|pcs?\b|pieces?|piece|guests|years?|st\b|nd\b|rd\b|th\b|ave|street|floor|to\b|until|till))", re.I)
WINDOW_LOOKAHEAD = 15   # how many lines under a window to look for prices
WINDOW_KEEP = 30        # how many lines under a window go to the AI (a full happy-hour menu)


LONG_LINE = 400  # a line longer than this is a paragraph, not a line of a menu: the window search skips it


def _menu_line(line) -> str:
    """A line as the window search sees it: runs of spaces squeezed to one, and nothing for a line too long
    to be a menu line. Belt and braces with _T above: no pattern here ever meets a long run of spaces."""
    line = re.sub(r"\s{2,}", " ", line)
    return line if len(line) <= LONG_LINE else ""


def _is_deal_window(lines, i) -> bool:
    """Line i has a time range that reads like a deal's hours: it has am/pm, minutes or "close", or a day of
    the week is on this line or the one above ("MONDAY TO FRIDAY" / "2 TO 7"), and it isn't opening hours."""
    line = lines[i]
    named = re.search(r"happy|aperiti|ap[eé]ro", line, re.I)
    if len(line) > 120 or (not named and (NOT_A_DEAL_WINDOW.search(line) or (i and NOT_A_DEAL_WINDOW.search(lines[i - 1])))):
        return False
    for m in TIME_WINDOW.finditer(line):
        a, b = m.group(1), m.group(2)
        hours = _span_hours(a, b)
        if hours is not None and hours > MAX_WINDOW_HOURS:  # "11am-10pm" is opening hours, not a happy hour
            continue
        exact = re.search(r"[ap]\.?m|[:.]\d{2}|clos", f"{a} {b}", re.I)
        if exact or DAY_WORD.search(line) or (i and DAY_WORD.search(lines[i - 1])):
            return True
    return False


MAX_WINDOW_HOURS = 6  # longer than this, a time range is a restaurant's opening hours


def _hour(t):
    """'3', '3pm', '15:00', '9:30 p.m.' -> (hour 0-23.99, whether am/pm or 24h time was written)."""
    m = re.match(r"(\d{1,2})(?:[:.](\d{2}))?\s*([ap])?", t.strip(), re.I)
    h = int(m.group(1)) % 24 + int(m.group(2) or 0) / 60
    if m.group(3):
        h = h % 12 + (12 if m.group(3).lower() == "p" else 0)
    return h, bool(m.group(3)) or h >= 13


def _span_hours(a, b):
    """How long the window 'a to b' is, in hours; None when it runs to close."""
    if re.match(r"clos", b, re.I):
        return None
    (h1, exact1), (h2, exact2) = _hour(a), _hour(b)
    if not exact1 and exact2 and h2 >= 12 and h1 < 12 and h1 + 12 < h2:  # "3-6pm" is 3 pm to 6 pm
        h1 += 12
    if not exact1 and not exact2 and h2 <= h1:  # "9-1": into the night
        h2 += 12
    return (h2 - h1) % 24


def deal_windows(lines) -> list[tuple[int, int]]:
    """(first, end) line ranges to send to the AI: a deal window and the menu section under it, when two or more
    prices follow within WINDOW_LOOKAHEAD lines (the window's own line doesn't count: "3-6" isn't a price)."""
    out = []
    lines = [_menu_line(x) for x in lines]
    for i in range(len(lines)):
        if not lines[i] or not _is_deal_window(lines, i):
            continue
        below = lines[i + 1: i + 1 + WINDOW_LOOKAHEAD]
        if sum(len(PRICE.findall(x)) for x in below if not TIME_WINDOW.search(x)) >= 2:
            out.append((max(0, i - 4), min(len(lines), i + 1 + WINDOW_KEEP)))
    return out


def looks_like_deal(text) -> bool:
    """Worth asking the AI about: a deal word, or a deal window with prices under it."""
    return bool(text) and bool(DEAL_WORDS.search(text) or deal_windows(text.splitlines()))


def visible_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "iframe", "form"]):
        t.decompose()
    text = soup.get_text("\n", strip=True)
    return re.sub(r"\n{2,}", "\n", text)


def _own_part(url) -> str:
    """A link without the site's name: '/specials?day=wed'. Deal words are looked for in this and in the
    link's text. With the name included, every link on wingplace.ca or eastbrewing.ca ("wing", "brewing"
    has "wing" in it) looked like a deal page, and ordinary menu PDFs crowded the real specials out."""
    p = urlparse(url)
    return p.path + ("?" + p.query if p.query else "")


def _same_page(a, b) -> bool:
    """Two addresses of the same page: http or https, with or without www, a closing slash or a #part."""
    def key(url):
        p = urlparse(url)
        return domain(url), p.path.rstrip("/"), p.query
    return key(a) == key(b)


def candidate_links(html, base):
    soup = BeautifulSoup(html, "html.parser")
    out, menus = [], []
    for a in soup.find_all("a", href=True):
        try:
            href = urljoin(base, a["href"].split("#")[0])
            if domain(href) != domain(base) or not href.startswith("http"):
                continue
            if re.search(r"\.(pdf|jpg|jpeg|png|zip)$", urlparse(href).path, re.I):
                continue
            if _same_page(href, base):
                continue  # "#specials" on a one-page site: the page we already have, not another to open
        except ValueError:  # a link that isn't an address at all (http://[oops): skip it, keep the site
            continue
        label = a.get_text(" ", strip=True) + " " + _own_part(href)
        if DEAL_LINK.search(label) and href not in out:
            out.append(href)
        elif MENU_LINK.search(label) and href not in menus:
            menus.append(href)
    # prefer the most deal-like links; a menu page only fills a slot that is left over
    out.sort(key=lambda h: (0 if re.search(r"special|deal|happy|aperiti|hour", _own_part(h), re.I) else 1, len(h)))
    menus.sort(key=len)
    return (out + [m for m in menus if m not in out])[: MAX_PAGES_PER_SITE - 1]


def pdf_links(html, base) -> list[str]:
    """Links to deal-looking PDF menus on a page: "Aperitivo (Midtown).pdf", a "Happy Hour" link to a .pdf.
    The PDF may be kept on another host (site builders put files on their own servers), so any public web
    address is fine: download() checks the address and robots.txt before it is opened."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        try:
            href = urljoin(base, a["href"].split("#")[0])
            if not href.startswith("http") or not re.search(r"\.pdf$", urlparse(href).path, re.I):
                continue
        except ValueError:
            continue
        label = a.get_text(" ", strip=True) + " " + (a.get("title") or "") + " " + _own_part(href)
        if DEAL_LINK.search(label) and href not in out:
            out.append(href)
    out.sort(key=lambda h: (0 if re.search(r"happy|aperiti|hour|special|deal", _own_part(h), re.I) else 1, len(h)))
    return out


def fit(blocks: list[str], limit: int) -> str:
    """The pages' deal text, joined, in at most `limit` characters, shared fairly. A page that needs less
    than an equal share gets all of its text, and what it leaves over goes to the longer ones, which are cut
    at the end of a line. (Before Dec 2026 the joined text was simply cut at the limit. The home page comes
    first, so a long priced menu there used up everything and the specials page never reached the AI:
    257 sites on 20 Dec 2026.)"""
    room = limit - 2 * (len(blocks) - 1)  # the blank lines between pages
    share, left = {}, room
    for n, i in enumerate(sorted(range(len(blocks)), key=lambda i: len(blocks[i]))):
        share[i] = min(len(blocks[i]), max(0, left) // (len(blocks) - n))
        left -= share[i]
    out = []
    for i, b in enumerate(blocks):
        if share[i] < len(b):
            cut = b.rfind("\n", 0, share[i] + 1)
            b = b[:cut] if cut > share[i] // 2 else b[:share[i]]
        out.append(b)
    return "\n\n".join(x for x in out if x)[:limit]


_read = {}  # site url -> (text, facts): a chain with branches in two cities is fetched once per run


def read_site_once(site, info):
    if site not in _read:
        facts = {}
        _read[site] = (read_site(site, facts), facts)
    text, facts = _read[site]
    info.update(facts)
    return text


_full_text = {}  # site url -> all visible text read this run (for confirmed_site; never saved)


def passing_trouble(reason) -> bool:
    """True if a page failed in a way that usually passes by tomorrow: the server had a problem (500s), was
    busy (429), too slow, or couldn't be reached. A page that is gone (404) or not allowed is not that."""
    reason = str(reason or "")
    return bool(re.match(r"HTTP (5\d\d|429)$", reason)) or reason in ("timeout", TOO_SLOW, CANT_CONNECT)


def read_site(site, info, clock=time.monotonic):
    started = clock()
    listed = site  # the address on the restaurant list: what run_city knows this site by
    home = get(site)
    if not home:  # OpenStreetMap links often point at an old location page: fall back to the home page
        p = urlparse(site)
        root = f"{p.scheme}://{p.netloc}/"
        if root != site:
            info["fallback"] = REASONS.get(site)
            site = root
            home = get(site)
            if home and not _same_page(root, listed) and (passing_trouble(info["fallback"]) or info["fallback"] == ROBOTS_UNAVAILABLE):
                # The restaurant's own page only failed for today (too slow, a server error, its robots.txt
                # couldn't be read), and the home page is another page: the Students' Union's, not Dewey's.
                # Read as "what the restaurant says today" it deleted Dewey's happy hour twice in Dec 2026.
                # Marked like a sub-page that didn't load, so run_city keeps the deals of a site read before.
                info["partial"] = info["fallback"]
    if home and len(visible_text(home)) < 300:
        info["js_page"] = True
        drawn = render_js(site)
        if drawn is None and not looks_like_deal(visible_text(home)):
            # A page that JavaScript draws, and no browser to draw it today (the browser didn't install, or
            # this page wouldn't draw). Its empty shell used to be read as "no deals" and wiped the site's
            # saved deals for a day; now the site just couldn't be read today, and its deals are kept.
            info["status"] = ss.READ_NEEDS_BROWSER
            return None
        home = drawn or home
    if not home:
        info["status"] = REASONS.get(site, "unknown error")
        return None
    info["status"] = ss.READ_OK
    info["home_chars"] = len(visible_text(home))
    pages = [(site, visible_text(home))]
    # Filed under the listed address. After a fall-back to the home page it used to be filed under the home
    # page's address, where run_city never looked, so the "is this really their website?" check
    # (confirmed_site) only saw the few deal lines instead of the whole page.
    _full_text[listed] = pages[0][1][:200_000]
    # A site that has moved sends us on to its new name. Its links are on the new name, so they are read
    # from there; judged against the old one, every link looked like another website and none was opened.
    # Only for a new name: being sent from http to https, or to www, is the same site, and its pages keep
    # the addresses they were filed under yesterday (or every such site would look changed to the AI check).
    landed = LANDED.get(site, site)
    if domain(landed) != domain(site):
        info["moved_to"] = site = landed
    pdfs = pdf_links(home, site)
    for link in candidate_links(home, site):
        if clock() - started > SITE_SECONDS:  # a slow site: what we have is enough for today
            info["cut_short"] = True
            break
        html = get(link)
        if html:
            pages.append((link, visible_text(html)))
            _full_text[listed] = (_full_text.get(listed, "") + "\n" + pages[-1][1])[:400_000]
            pdfs += [p for p in pdf_links(html, link) if p not in pdfs]
        elif passing_trouble(REASONS.get(link)):
            info["partial"] = REASONS[link]  # one of its pages didn't load today (see run_city)
        time.sleep(0.5)  # be polite
    # deal-looking PDF menus (aperitivo, happy hour): a PDF is short and about the deal, so all of its text
    # goes to the AI (first, so the overall limit can't cut it off), not just the lines near a price
    blocks = []
    for link in pdfs[:MAX_PDFS_PER_SITE]:
        if clock() - started > SITE_SECONDS:
            info["cut_short"] = True
            break
        text = get_pdf(link)
        if text:
            info["pdfs"] = info.get("pdfs", 0) + 1
            blocks.append(f"### PAGE: {link}\n" + text[:6000])
            _full_text[listed] = (_full_text.get(listed, "") + "\n" + text)[:400_000]
        elif passing_trouble(REASONS.get(link)):
            info["partial"] = REASONS[link]
        time.sleep(0.5)
    # keep only the deal-relevant chunks of each page, plus the whole menu section under a deal window
    for url, text in pages:
        lines = text.splitlines()
        keep = set()
        for i, line in enumerate(lines):
            if DEAL_WORDS.search(line) or re.search(r"\b(mon|tues|wednes|thurs|fri|satur|sun)day", line, re.I):
                keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
        for a, b in deal_windows(lines):
            keep.update(range(a, b))
        if keep:
            blocks.append(f"### PAGE: {url}\n" + "\n".join(lines[i] for i in sorted(keep)))
    info["pages"] = len(pages)
    info["deal_chars"] = sum(len(b) for b in blocks)
    return fit(blocks, MAX_CHARS)


# ---------------- main ----------------
DAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


ELSEWHERE = re.compile(r"\b(?:at|in) (?:our |the )?((?:[A-Z][a-zA-Z.'-]+ ?){1,3}(?:(?:,| or| and| &) (?:[A-Z][a-zA-Z.'-]+ ?){1,3})*)"
                       r"(?:location|locations|store|stores|branch|branches|restaurant|restaurants)\b")
# Towns and cities outside the areas Foodish covers. A deal "only at our Brampton or Milton locations" is left
# out; one at a neighbourhood or street we don't know ("the English Bay location") is kept.
OTHER_PLACES = {
    # Ontario
    "Brampton", "Mississauga", "Milton", "Oakville", "Burlington", "Hamilton", "Vaughan", "Markham", "Richmond Hill",
    "Newmarket", "Aurora", "Pickering", "Ajax", "Whitby", "Oshawa", "Barrie", "Kitchener", "Waterloo", "Cambridge",
    "Guelph", "London", "Windsor", "Ottawa", "Kingston", "Niagara Falls", "St. Catharines", "Woodbridge", "Concord",
    "Thornhill", "Stouffville", "Bolton", "Orangeville", "Sudbury", "Peterborough", "Belleville",
    # B.C.
    "Surrey", "Coquitlam", "Port Coquitlam", "Port Moody", "Langley", "Delta", "Ladner", "Tsawwassen", "White Rock",
    "Maple Ridge", "Abbotsford", "Chilliwack", "Squamish", "Whistler", "Victoria", "Nanaimo", "Kelowna", "Kamloops",
    # Alberta
    "Calgary", "Red Deer", "Leduc", "Spruce Grove", "Stony Plain", "Fort Saskatchewan", "Beaumont", "Lethbridge",
    "Grande Prairie", "Fort McMurray", "Airdrie", "Okotoks", "Canmore", "Banff", "Camrose", "Medicine Hat",
    # elsewhere
    "Montreal", "Montréal", "Quebec City", "Laval", "Gatineau", "Winnipeg", "Regina", "Saskatoon", "Halifax",
    "Moncton", "Fredericton", "St. John's", "Charlottetown", "Seattle", "Bellingham",
}
OTHER_LOWER = {p.lower() for p in OTHER_PLACES}


def limited_elsewhere(d: dict, allowed: list[str]) -> bool:
    """True if a deal says it's only at named branches and every one is in a town outside this city's area:
    'Dine in at our Brampton or Milton locations' on a Toronto restaurant. `allowed` (the city and the areas
    it covers) is never treated as outside, so a covered suburb like Burnaby still counts for Vancouver."""
    text = f"{d.get('title') or ''}. {d.get('description') or ''}"
    ok = {a.lower() for a in allowed}
    for m in ELSEWHERE.finditer(text):
        named = [n.strip().lower() for n in re.split(r",| or | and | & ", m.group(1)) if n.strip()]
        if named and all(n in OTHER_LOWER and n not in ok for n in named):
            return True
    return False


def _squash(text) -> str:
    """Lower case, letters and digits only: for checking a quote or price against the page text."""
    return re.sub(r"[^a-z0-9%¢$]+", " ", str(text or "").lower()).strip()


def price_on_page(price, page: str) -> bool:
    """A price or saving the AI states must be written on the page: every number in '$4.75', '59¢' or
    '50% off' has to appear there. Prices with no number ('BOGO', 'Free') aren't checked."""
    nums = re.findall(r"\d+(?:[.,]\d+)?", str(price or ""))
    return all(re.search(rf"(?<![\d.]){re.escape(n)}(?!\d|[.,]\d)", page) for n in nums)


def quote_on_page(quote, page_squashed: str) -> bool:
    """The AI's quote is (nearly) word for word on the page: its first 8 words, squashed, are found there."""
    words = _squash(quote).split()
    return bool(words) and " ".join(words[:8]) in page_squashed


def parse_days(raw) -> list[int]:
    """["Mon","Wed"], "Mon-Fri", ["Fri-Sun"] or "Tuesdays and Thursdays" -> day numbers (Sun=0).
    Words that aren't days are ignored; an empty result means nothing could be read."""
    items = [raw] if isinstance(raw, str) else [x for x in (raw or []) if isinstance(x, str)]
    out = set()
    for item in items:
        for a, b in re.findall(r"([A-Za-z]{3,})\s*(?:-|–|to|through)\s*([A-Za-z]{3,})", item):
            if a[:3].lower() in DAYS and b[:3].lower() in DAYS:
                i, j = DAYS[a[:3].lower()], DAYS[b[:3].lower()]
                out.update((i + n) % 7 for n in range((j - i) % 7 + 1))
        out.update(DAYS[w[:3].lower()] for w in re.findall(r"[A-Za-z]{3,}", item) if w[:3].lower() in DAYS)
    return sorted(out)


def _date(v):
    return v if v and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v)) else None


MAX_URL = 500  # longest deal link we publish


def safe_source(url, site_url) -> str:
    """The deal's link, as the AI gave it, only if it is a plain web address on the restaurant's own site
    (same domain, www. or not; not a sub-site). A website can write text that talks the AI into a
    'javascript:' link or a look-alike phishing page, so anything else becomes the restaurant's home page.
    (Checked against every deal in data/ in Nov 2026: no AI link pointed at another host or a sub-domain.)"""
    if not isinstance(url, str) or len(url) > MAX_URL or any(c in url for c in "\r\n\t\\ <>\"'`"):
        return site_url
    try:
        p = urlparse(url)
        ok = p.scheme in ("http", "https") and p.hostname and not p.username and not p.password \
            and "@" not in p.netloc and domain(url) == domain(site_url)
    except ValueError:  # e.g. a broken port or IPv6 address
        ok = False
    return url if ok else site_url


# A deal's title or description is shown as written, and a website can write anything for the AI to copy:
# "Visit cheap-wings.example for 90% off" or "DM @someone". So a deal that names a web address (other than
# the restaurant's own), an email address or an @handle is dropped. (Checked against every deal in data/ in
# Nov 2026: one deal named a web address, its own restaurant's, and it is kept.)
WEB_ADDRESS = re.compile(r"https?://\S*|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b(?:/\S*)?", re.I)
EMAIL_OR_HANDLE = re.compile(r"\S@\S|(?<!\S)@\w")


def names_a_link(text, site_url) -> bool:
    """True if `text` has an email address, an @handle, or a web address that isn't the restaurant's own site."""
    if EMAIL_OR_HANDLE.search(text):
        return True
    own = site_host(site_url)
    return any(site_host(m if "://" in m else "https://" + m) != own for m in WEB_ADDRESS.findall(text))


MAX_PLACES, MAX_PLACE_CHARS = 20, 80  # applies_to: at most this many branch names, each at most this long


def clean_applies_to(v):
    """The AI's "applies_to": "all", or a list of branch names or addresses (only strings, MAX_PLACES at most)."""
    if not isinstance(v, list):
        return "all"
    names = [x.strip() for x in v if isinstance(x, str) and x.strip() and len(x.strip()) <= MAX_PLACE_CHARS]
    return names[:MAX_PLACES] or "all"


def _printable(v):
    """Text from the AI without characters that can't be shown or saved (half of an emoji, control codes)."""
    return re.sub(r"[\ud800-\udfff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", v) if isinstance(v, str) else v


def clean_deal(d, site_url, page_text=None, today=None):
    """Check and tidy one deal from the AI; None drops it. With page_text (what the AI read), a deal is
    also dropped if its price or its quote isn't on the page: the AI made it up or misread it.
    `today` is the date on the city's clock (default: the runner's date)."""
    d = {k: [_printable(x) for x in v] if isinstance(v, list) else _printable(v) for k, v in d.items()}
    title = (d.get("title") or "").strip()
    if not title or len(title) > 90:
        return None
    raw_days = d.get("days")
    days = parse_days(raw_days)
    if raw_days and not days:
        return None  # days we can't read: dropping beats showing it every day
    # plain digits 0-9 only: "\d" also takes digits from other alphabets, which the shared rules read as no time at all
    t = lambda v: v if isinstance(v, str) and re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", v) else None  # noqa: E731
    vu, vf = _date(d.get("valid_until")), _date(d.get("valid_from"))
    if vu and vu < (today or TODAY):
        return None
    if vu and vf and vf > vu:
        vf = None
    description = (d.get("description") or "").strip() or None
    if description and len(description) > 240:
        # too long to show: stop at the end of a word and say so with "…" (still 240 at most). It used to be cut
        # wherever character 240 fell, and was published ending "as the roast can s".
        description = re.sub(r"\s+\S*$", "", description[:239]) + "…"
    price = (d.get("price") or "").strip()[:12] or None
    price_unit = (d.get("price_unit") or "").strip()[:20] or None
    if names_a_link(f"{title}\n{description or ''}\n{price or ''}\n{price_unit or ''}", site_url):
        return None  # a link, email or @handle in any text the app shows: possibly written to steer the AI (see WEB_ADDRESS)
    if page_text is not None:
        if price and not price_on_page(price, page_text):
            return None
        if not quote_on_page(d.get("quote"), _squash(page_text)):
            return None
    return {
        "title": title,
        "description": description,
        "price": price,
        "price_unit": price_unit,
        "days": days,
        "start": t(d.get("start")),
        "end": t(d.get("end")),
        "categories": clean_categories(d.get("categories")),
        "valid_from": vf,
        "valid_until": vu,
        "dine_in_only": bool(d.get("dine_in_only")),
        "applies_to": clean_applies_to(d.get("applies_to")),
        "source_url": safe_source(d.get("source_url"), site_url),
    }


def clean_categories(raw) -> list[str]:
    """The deal types the AI gave, keeping only the ones in llm.CATEGORIES (each type gets its own search page),
    at most 4."""
    raw = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    tags = (c.strip().lower() for c in raw if isinstance(c, str))
    return list(dict.fromkeys(c for c in tags if c in llm.CATEGORIES))[:4]


# "10550 82 Ave NW" and "10550 Whyte Avenue NW" are one place; so are "Queen West" and "869 Queen Street West".
_ADDRESS_WORDS = {"st": "street", "ave": "avenue", "av": "avenue", "rd": "road", "blvd": "boulevard", "dr": "drive",
                  "hwy": "highway", "cres": "crescent", "pkwy": "parkway", "w": "west", "e": "east", "n": "north", "s": "south"}


def _place_words(text) -> set[str]:
    return {_ADDRESS_WORDS.get(w, w) for w in re.findall(r"[a-z0-9]+", _unaccent(str(text or "").lower()).replace("'", ""))}


def _street_number(text):
    m = re.match(r"\s*#?(\d{2,6})[a-z]?\b", str(text or "").lower())
    return m.group(1) if m else None


def place_matches(named, branch) -> bool:
    """True if `named` (a branch name or address the AI gave in "applies_to") is this branch: its words are in
    the branch's name or address, or the address is in it, or both start with the same street number."""
    named = str(named)
    address = branch.get("address") or ""
    hay = f"{branch['name']} {address}".lower()
    if named.lower() in hay or (address and address.lower() in named.lower()):
        return True
    number = _street_number(named)
    if number and number == _street_number(address):
        return True
    words = _place_words(named)  # "104 St" is a street in Edmonton, not a house number: its words still count
    return bool(words) and words <= _place_words(hay)


def named_outside(named, allowed=()) -> bool:
    """True if a place the AI named is a town outside this city's area: "Brampton", or an address with the
    town as one of its parts ("6225 200 St, Langley, BC"). "Victoria Drive" is a street, not Victoria."""
    parts = {p.strip().lower() for p in str(named).split(",")}
    ok = {a.lower() for a in allowed}
    return any(p in OTHER_LOWER and p not in ok for p in parts) and not parts & ok


def match_branches(applies_to, branches, allowed=()):
    """The branches a deal is for. "all" (or nothing usable) means every branch. A list of names or addresses
    means the branches it matches (place_matches). If it matches none: every named place is a town outside
    this city's area -> no branch (the deal isn't for this city); otherwise every branch, because a
    neighbourhood name we can't place ("Midtown") still means a branch here has the deal."""
    if applies_to in (None, "all") or not isinstance(applies_to, list):
        return [b["id"] for b in branches]
    hits = [b["id"] for b in branches if any(place_matches(a, b) for a in applies_to)]
    if hits:
        return hits
    if applies_to and all(named_outside(a, allowed) for a in applies_to):
        return []
    return [b["id"] for b in branches]


def place_words(city) -> list[str]:
    """Names a restaurant's own site is likely to mention: the city, province and areas it covers."""
    covers = next((c.get("covers", "") for c in cities._config()["cities"] if c["id"] == city.id), "")
    words = {city.name, city.region} | {w for w in re.findall(r"[A-Z][a-zA-Z.'-]{3,}(?: [A-Z][a-z]{3,})?", covers)}
    return sorted(w for w in words if w not in ("The City", "City", "Plus"))


def clean_or_drop(d, site_url, page_text=None, today=None):
    """clean_deal(), but a deal it can't read (e.g. a number where text belongs) is dropped, not a crash."""
    try:
        return clean_deal(d, site_url, page_text, today)
    except Exception:  # noqa: BLE001
        return None


def confirmed_site(text: str, branches: list[dict], places: list[str]) -> bool:
    """A website taken from Overture Maps (not from the restaurant's own OpenStreetMap entry) is only used
    if its pages mention the city, an area it covers, or a branch's street. This stops a name match from
    pinning some unrelated site's deals (e.g. a comics publisher) on a restaurant."""
    if not all(b.get("website_source") == "overture" for b in branches):
        return True
    low = text.lower()
    streets = {m.group(1) for b in branches for m in [re.search(r"\d+[a-z]?\s+([A-Za-z][A-Za-z'.-]{3,})", b.get("address") or "")] if m}
    if not any(w.lower() in low for w in [*places, *streets]):
        return False
    # ...and the restaurant's own name, so a similar-named neighbour's site isn't used
    # ("California Pizza Kitchen" matched to State & Main's site)
    return any(names_on_page(b.get("name") or "", low) for b in branches)


NAME_FILLER = {"restaurant", "restaurants", "bar", "grill", "cafe", "café", "kitchen", "pizza", "pizzeria", "sushi",
               "the", "and", "pub", "bistro", "house", "lounge", "eatery", "diner", "bakery", "tavern", "express",
               "food", "foods", "coffee", "tea", "shop", "co", "ltd", "inc", "of", "on", "at", "in", "de", "la", "le"}


def _unaccent(text: str) -> str:
    """'café crêpe' -> 'cafe crepe'."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def name_words(name: str) -> list[str]:
    """The distinctive words of a restaurant's name: ['liberty'] for 'Liberty Pizza', [] when every word is generic."""
    plain = _unaccent((name or "").lower())
    return [w for w in re.findall(r"[a-z0-9]+", plain.replace("'", "").replace("\u2019", "")) if w not in NAME_FILLER and len(w) >= 3]


def names_on_page(name: str, low: str) -> bool:
    """True if the page mentions the restaurant: every distinctive word of its name (up to three),
    e.g. 'liberty' for 'Liberty Pizza', or the whole name squashed together when every word is generic."""
    plain = _unaccent(name.lower())
    words = [w for w in re.findall(r"[a-z0-9]+", plain.replace("'", "")) if w not in NAME_FILLER and len(w) >= 3]
    page = _unaccent(low).replace("'", "")
    # The page is tried both ways: with its curly apostrophes dropped (the page's "Von’s" is our "Von's"), and with
    # them left in, as a list name that has one itself is split there ("L’Abattoir" is looked for as "abattoir").
    if words:
        return any(all(re.search(rf"\b{re.escape(w)}", p) for w in words[:3]) for p in (page.replace("\u2019", ""), page))
    squashed = re.sub(r"[^a-z0-9]", "", plain)
    return bool(squashed) and squashed in re.sub(r"[^a-z0-9]", "", page)


# ---- one website, several restaurants ----
# A restaurant group (glowbalgroup.com: Coast, Glowbal, Italian Kitchen), an airport or a campus lists many
# different restaurants on one website. Reading it once and giving every one of them the first restaurant's
# deals put Coast's lobster night on Glowbal's page (found Dec 2026). So the places on one website are sorted
# into businesses by name, each business is read on its own page, and a deal that names one of the
# businesses goes to that one only. A chain (same name or brand everywhere) is still one read.
def _name_key(name) -> str:
    return re.sub(r"[^a-z0-9]", "", _unaccent((name or "").lower().replace("&", "and")))


def same_business(a: dict, b: dict) -> bool:
    """Two places on one website are the same business: same brand, the same name (or one name starts with
    the other: 'Oretta' and 'Oretta Midtown'), or the same first two distinctive words."""
    ka, kb, ba, bb = _name_key(a.get("name")), _name_key(b.get("name")), _name_key(a.get("brand")), _name_key(b.get("brand"))
    if (ba and ba == bb) or ka == kb:
        return True
    if any(len(x) >= 4 and y.startswith(x) for x, y in ((ka, kb), (kb, ka), (ba, kb), (bb, ka))):
        return True
    wa, wb = name_words(a.get("name")), name_words(b.get("name"))
    return bool(wa) and wa[:2] == wb[:2]


def _page_key(url) -> str:
    p = urlparse(url)
    return f"{p.netloc.lower().removeprefix('www.')}{p.path.rstrip('/')}?{p.query}"


def _clusters(items: list, together) -> list[list]:
    """Sort items into groups: two items are in one group if together(a, b), directly or through others."""
    groups = []
    for item in items:
        hit = [g for g in groups if any(together(item, other) for other in g)]
        if not hit:
            groups.append([item])
            continue
        hit[0].append(item)
        for g in hit[1:]:
            hit[0].extend(g)
            groups.remove(g)
    return groups


def group_sites(restaurants: list[dict]) -> dict:
    """The websites to read, and the places each one's deals go to:  key -> {"url", "branches", ...}.
    A website with one business (the usual case, chains included) is filed under its domain, as always.
    A website shared by different businesses gets one entry per business, filed under "domain+name"
    (businesses that list the very same page stay together: there is nothing to tell them apart by).
    Those entries also carry "domain", "businesses" (every business on that website, for names_business())
    and "everyone" (every place on it: a deal that gives another one's address still goes to that one)."""
    by_domain = {}
    for r in restaurants:
        if r.get("website"):
            by_domain.setdefault(domain(r["website"]), []).append(r)
    sites = {}
    for dom, branches in by_domain.items():
        businesses = _clusters(branches, same_business)
        if len(businesses) == 1:
            sites[dom] = {"url": branches[0]["website"], "branches": branches}
            continue
        shared = [{"names": sorted({b["name"] for b in bs}), "ids": {b["id"] for b in bs}} for bs in businesses]
        groups = _clusters(branches, lambda a, b: _page_key(a["website"]) == _page_key(b["website"]) or same_business(a, b))
        if len(groups) == 1:
            sites[dom] = {"url": branches[0]["website"], "branches": branches, "businesses": shared, "everyone": branches}
            continue
        for g in groups:
            slug = (min(_name_key(b["name"]) for b in g) or "place")[:40]
            key, n = f"{dom}+{slug}", 1
            while key in sites:
                n += 1
                key = f"{dom}+{slug}-{n}"
            sites[key] = {"url": g[0]["website"], "branches": g, "businesses": shared, "everyone": branches, "domain": dom}
            if g[0] is branches[0]:
                sites[key]["was"] = dom  # the page read under the plain domain until now: its saved deals move here
    return sites


NAMES_A_PLACE = r"(?:\b[Aa]t|@|\b[Vv]isit)\s+(?:[Tt]he\s+|[Oo]ur\s+)?"  # then the name, with its capital letter


def names_business(deal: dict, names: list[str]) -> bool:
    """True if a deal says it is for this business (any of its names): 'two courses for $35 at Boccone', or a
    link to its own page (/coast/lobster.pdf for 'Coast Restaurant'). One common word isn't enough: 'West
    Coast oysters' and 'oysters from the coast' don't name Coast, so the first word of a name only counts
    after "at" (with its capital letter: 'at Coast'), or as a word of the link."""
    places = [a for a in deal.get("applies_to") or [] if isinstance(a, str)] if isinstance(deal.get("applies_to"), list) else []
    cased = _unaccent(" . ".join([deal.get("title") or "", deal.get("description") or "", *places])).replace("'", "").replace("\u2019", "")
    text = cased.lower()
    try:
        path = _unaccent(urlparse(deal.get("source_url") or "").path.lower())
    except ValueError:
        path = ""
    path_words, path_squashed = set(re.findall(r"[a-z0-9]+", path)), re.sub(r"[^a-z0-9]", "", path)
    for name in names:
        words = name_words(name)[:3]
        if not words:
            squashed = _name_key(name)
            if squashed and squashed in re.sub(r"[^a-z0-9]", "", text):
                return True
            continue
        if len(words) >= 2 and all(re.search(rf"\b{re.escape(w)}", text) for w in words):
            return True
        if re.search(NAMES_A_PLACE + re.escape(words[0].capitalize()) + r"\b", cased) or \
                re.search(NAMES_A_PLACE + re.escape(words[0].upper()) + r"\b", cased):
            return True
        if words[0] in path_words or (len(words) >= 2 and "".join(words) in path_squashed):
            return True
    return False


def branches_for(deal: dict, info: dict, allowed=()) -> list[str]:
    """The places one saved deal is published at.
      1. It gives the name or address of places on this website ("applies_to"): those places, whichever of
         the website's businesses they belong to.
      2. On a website shared by different businesses, it names some of them: their places only (none of
         them read from this page: nowhere).
      3. Otherwise match_branches(): every place this page is for, or none if it is only for other towns."""
    applies_to = deal.get("applies_to")
    if isinstance(applies_to, list):
        hits = [b["id"] for b in info.get("everyone") or info["branches"] if any(place_matches(a, b) for a in applies_to)]
        if hits:
            return hits
    branches = info["branches"]
    if info.get("businesses"):
        named = [b["ids"] for b in info["businesses"] if names_business(deal, b["names"])]
        if named:
            ids = set().union(*named)
            branches = [b for b in branches if b["id"] in ids]
            if not branches:
                return []
    return match_branches(deal.get("applies_to"), branches, allowed)


def site_deals(sites: dict, cache: dict, city_today: str, places: list[str]):
    """The deals to publish from the websites' saved entries -> (deals, how many were left out as only
    outside this city, how many as another business's on a shared website). Two saved deals of one website
    that read the same (same title, days, hours and price: 'Aperitivo' found once per branch page) are
    published once, at the places of both; so are two read from different pages of a shared website that
    land on the same place."""
    deals, elsewhere, not_ours = [], 0, 0
    said = {}  # website -> what a deal says -> the published deals that already say it
    for k, info in sites.items():
        first = said.setdefault(info.get("domain") or k, {})
        for i, d in enumerate(cache.get(k, {}).get("deals", [])):
            if not ds.is_live(d, city_today):
                continue  # its valid_until has passed since the AI read it
            if limited_elsewhere(d, places):
                elsewhere += 1
                continue  # only at branches outside this city ("at our Brampton or Milton locations")
            named_places = isinstance(d.get("applies_to"), list)
            ids = branches_for(d, info, places)
            if not ids:
                if named_places and match_branches(d.get("applies_to"), info["branches"], places) == []:
                    elsewhere += 1
                else:
                    not_ours += 1
                continue
            says = json.dumps([(d.get("title") or "").strip().lower(), d.get("days"), d.get("start"), d.get("end"), d.get("price")])
            twin = next((p for key, p in first.get(says, []) if key == k or set(ids) & set(p["restaurant_ids"])), None)
            if twin:
                twin["restaurant_ids"] += [x for x in ids if x not in twin["restaurant_ids"]]
                continue
            d = {kk: vv for kk, vv in d.items() if kk != "applies_to"}
            if d.get("start") == "00:00" and not d.get("end"):
                # "Happy hour all day on Tuesdays", which the AI sometimes writes as "from 00:00, no end". Published
                # like that it was ON NOW "until close" from the first minute of the day, while the place is shut.
                # With no times it is an all-day deal. From midnight to a stated time (to 2 am) is left as it is.
                d["start"] = None
            d.update(id=f"{k}-{i}", restaurant_ids=ids, verified_at=ss.last_seen(cache[k]))
            first.setdefault(says, []).append((k, d))
            deals.append(d)
    return deals, elsewhere, not_ours


# ---- deals added by hand ----
# data/manual_deals.json (and data/<city>/manual_deals.json) is edited by hand, and everything in it used to be
# published as written. One slip ("days": "Wed" instead of [3]) blanked the city's whole list in the app, or
# stopped every alert; a stray comma stopped the city's refresh after the AI had been paid. Now each entry is
# checked, a bad one is left out (the rest are published), and the run turns red with what to fix.
MANUAL_PROBLEMS = []  # what is wrong in hand-edited files this run, in plain words (see main)


def manual_problem(m) -> str | None:
    """What is wrong with one hand-added deal, in words its author can act on; None if it is fine."""
    if not isinstance(m, dict):
        return "it isn't an entry in { curly brackets }"
    text = lambda k: m.get(k) is None or isinstance(m[k], str)  # noqa: E731
    if not isinstance(m.get("id"), str) or not m["id"].strip():
        return 'it needs an "id": a short name of your own in quotes, like "joes-wing-wed"'
    if not isinstance(m.get("title"), str) or not m["title"].strip():
        return 'it needs a "title" in quotes'
    days = m.get("days")
    if days is not None and not (isinstance(days, list) and all(type(x) is int and 0 <= x <= 6 for x in days)):
        return '"days" must be a list of numbers from 0 (Sunday) to 6 (Saturday), like [3] or [1, 2, 3, 4, 5]'
    for k in ("start", "end"):
        if m.get(k) is not None and not (isinstance(m[k], str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", m[k])):
            return f'"{k}" must be a time in quotes like "17:00" (24-hour), or null'
    for k in ("valid_from", "valid_until"):
        if m.get(k) is not None:
            try:
                ok = isinstance(m[k], str) and bool(_date(m[k])) and bool(dt.date.fromisoformat(m[k]))
            except ValueError:
                ok = False
            if not ok:
                return f'"{k}" must be a date in quotes like "2027-01-31", or null'
    for k in ("description", "price", "price_unit", "source_url", "website", "brand", "restaurant", "verified_at"):
        if not text(k):
            return f'"{k}" must be text in quotes, or null'
    for k in ("categories", "restaurant_ids"):
        if m.get(k) is not None and not (isinstance(m[k], list) and all(isinstance(x, str) for x in m[k])):
            return f'"{k}" must be a list of words in quotes, like ["wings"]'
    locations = m.get("locations")
    if locations is not None:
        number = lambda v: type(v) in (int, float)  # noqa: E731
        if not (isinstance(locations, list) and all(isinstance(x, dict) and number(x.get("lat")) and number(x.get("lng"))
                                                    and (x.get("address") is None or isinstance(x["address"], str)) for x in locations)):
            return '"locations" must be a list like [{"lat": 53.54, "lng": -113.49, "address": "10123 Jasper Ave"}]'
        if locations and not (isinstance(m.get("restaurant"), str) and m["restaurant"].strip()):
            return 'with "locations" it also needs "restaurant": the restaurant\'s name in quotes'
    if not (m.get("restaurant_ids") or m.get("brand") or locations):
        return 'it needs "brand", "restaurant_ids" or "locations" to say where the deal is'
    return None


def manual_deals(city) -> list[dict]:
    """The city's hand-added deals that can be published. What is wrong with the others goes to MANUAL_PROBLEMS
    and into the run's log; a file that can't be read at all gives none (and says where the slip is)."""
    path = city.manual_deals
    if not path.exists():
        return []
    name = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, list):
            raise ValueError("the file must be one list in [ square brackets ]")
    except (OSError, ValueError) as e:
        problems = [f"{name} can't be read, so none of its deals are shown until it is fixed: {e}. "
                    "A missing or extra comma, quote or bracket is the usual cause."]
        raw = []
    else:
        problems = []
    good = []
    for n, m in enumerate(raw, 1):
        why = manual_problem(m)
        if why:
            which = f'"{m.get("id") or m.get("title")}"' if isinstance(m, dict) and (m.get("id") or m.get("title")) else f"number {n}"
            problems.append(f"{name}: deal {which} is left out until it is fixed: {why}.")
        else:
            good.append(m)
    for p in problems:
        print(f"::error title=Hand-added deal needs fixing::{p}")
    MANUAL_PROBLEMS.extend(problems)
    return good


# ---- has the page changed? ----
def fingerprint(text: str) -> str:
    """What a site's deal text is compared by from day to day. The same lines in another order give the same
    fingerprint: ordering sites show their "Best sellers" (every line a price) in a new order on each visit,
    which used to look like a change and cost an AI call a day for nothing."""
    lines = sorted(line.strip() for line in text.splitlines() if line.strip())
    return "v2:" + hashlib.sha256("\n".join(lines).encode("utf-8", "backslashreplace")).hexdigest()


def keep_fingerprint(entry: dict, text: str, new: str) -> None:
    """Entries saved before Dec 2026 hold the old kind of fingerprint (of the text as it came, order and all).
    If today's text still has that one, nothing changed: swap in the new kind, so the switch doesn't send
    every site to the AI again."""
    old = hashlib.sha256(text.encode("utf-8", "backslashreplace")).hexdigest()
    if entry.get("hash") == old:
        entry["hash"] = new
    fail = entry.get("ai_fail")
    if isinstance(fail, dict) and fail.get("hash") == old:
        fail["hash"] = new


def used_elsewhere(city, month):
    """AI calls other cities have made this month: MONTHLY_LLM_CALLS is one budget for all of Foodish."""
    total = 0
    for other in cities.all_cities():
        if other.id != city.id and other.cache.exists():
            try:
                total += json.loads(other.cache.read_text()).get("_usage", {}).get(month, 0)
            except ValueError:
                pass
    return total


# What a record of the AI's use always says. The dearer and cheaper kinds of token (saved to the cache, read
# from it, bought through a batch: llm.tokens_used) are written only when there were any.
ALWAYS_COUNTED = ("input", "output", "thinking")


def add_tokens(total, more):
    """Add one record of what the AI used, {model: {"calls", "input", "output", "thinking", ...}}, into another."""
    for model, used in more.items():
        mine = total.setdefault(model, {"calls": 0, **{k: 0 for k in ALWAYS_COUNTED}})
        for k in ("calls", *llm.tokens_used):
            if k in mine or used.get(k):
                mine[k] = mine.get(k, 0) + used.get(k, 0)
    return total


def tokens_elsewhere(city, month):
    """What other cities' AI calls used this month, by model ("_tokens" in their caches): the month's cost,
    like its budget, is one figure for all of Foodish."""
    total = {}
    for other in cities.all_cities():
        if other.id != city.id and other.cache.exists():
            try:
                add_tokens(total, json.loads(other.cache.read_text()).get("_tokens", {}).get(month, {}))
            except (ValueError, TypeError, AttributeError):
                pass
    return total


# How many days the robot goes on asking about a batch it couldn't read. The provider ends every batch within
# a day and keeps the results for 29; after a week of not getting through, it is given up on.
BATCH_LEFT_DAYS = 7


def settle_batches_left(cache):
    """A batch the robot stopped waiting for, or was stopped in the middle of, may have gone on being answered
    and billed, at half price, with its sites read again one at a time. Its name was kept in the city's cache
    ("_batches_left": {name: the day it was sent}). Here, on a later run, the provider is asked what it used
    (llm.settle_batch): the tokens are added to this run's, so the Summary's cost for the month matches the
    bill. One that is still going is told to stop again and asked about on the next run. The requests
    themselves were counted on the day. Nothing is left, as on any day without LLM_BATCH: nothing happens."""
    left = cache.get("_batches_left")
    if not isinstance(left, dict) or not left:
        cache.pop("_batches_left", None)
        return
    if os.environ.get("LLM_PROVIDER", "anthropic") != "anthropic":
        return
    too_old = (dt.date.fromisoformat(TODAY) - dt.timedelta(days=BATCH_LEFT_DAYS)).isoformat()
    for batch_id, day in list(left.items()):
        before = dict(llm.tokens_used)
        try:
            done = llm.settle_batch(batch_id)
        except Exception as e:  # noqa: BLE001
            done = False
            print(f"  ! Couldn't ask about the batch left unread on {day}: {str(e)[:200] or type(e).__name__}")
        if done:
            tokens = sum(llm.tokens_used[k] - before[k] for k in ("batch_input", "batch_cache_write", "batch_cache_read", "batch_output"))
            print(f"The batch left unread on {day} has ended: it used {tokens:,} tokens (half price), now added to the AI's use.")
            del left[batch_id]
        elif str(day) < too_old:
            print(f"  ! Giving up on the batch left unread on {day}: no answer about it for {BATCH_LEFT_DAYS} days. What it cost is not in the Summary.")
            del left[batch_id]
    if not left:
        del cache["_batches_left"]


def run_city(city, args):
    """Read one city's restaurant websites and publish its deals file."""
    max_calls = int(os.environ.get("MAX_LLM_CALLS", "400"))        # per city, per run
    monthly_cap = int(os.environ.get("MONTHLY_LLM_CALLS", "12000"))  # all cities together, per month

    restaurants = json.loads(city.restaurants.read_text())
    # "Has this deal's last day passed?" uses the city's own date: the runner is on UTC, which is already
    # tomorrow on an evening run (after 6 pm in Edmonton).
    city_today = ds.now_in(city.timezone).date
    cache = json.loads(city.cache.read_text()) if city.cache.exists() else {}
    month = TODAY[:7]
    usage = cache.setdefault("_usage", {})
    own_usage = usage.get(month, 0)
    used_this_month = own_usage + used_elsewhere(city, month)
    tokens_before = dict(llm.tokens_used)  # what the AI's replies say they used, so far (this city's share is the difference)
    settle_batches_left(cache)  # only when an earlier run left a batch unread (LLM_BATCH=1): what did it cost?

    sites = group_sites(restaurants)
    for k, info in sites.items():  # a website that used to be read as one and is now read per business
        if info.get("was") in cache and k not in cache:
            cache[k] = cache.pop(info["was"])
    keys = sorted(sites, key=lambda k: -len(sites[k]["branches"]))  # chains first: most value per call
    if args.limit:
        keys = keys[: args.limit]
    print(f"{city.name}: {len(keys)} sites to check · AI calls used this month: {used_this_month}/{monthly_cap}")

    # 1) fetch all sites in parallel (free)
    texts, report = {}, {}
    places = place_words(city)
    removed = removed_sites()
    # the businesses sharing one website are read one after the other, not all at once: be polite
    one_at_a_time = {info["domain"]: threading.Lock() for info in sites.values() if info.get("domain")}
    def work(k):
        info = {"url": sites[k]["url"], "locations": len(sites[k]["branches"])}
        report[k] = info
        if site_host(sites[k]["url"]) in removed:
            info["status"] = ss.READ_REMOVED
            return None
        try:
            with one_at_a_time.get(sites[k].get("domain")) or contextlib.nullcontext():
                text = read_site_once(sites[k]["url"], info)
            if text and not confirmed_site(_full_text.get(sites[k]["url"], text), sites[k]["branches"], places):
                info["unconfirmed"] = True  # treated as a site with no deals, so nothing wrong is published
                return ""
            return text
        except Exception as e:  # noqa: BLE001  one odd website (e.g. a broken link) is unreadable today, not a city-wide stop
            info["status"] = f"error: {type(e).__name__}"
            return None
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for k, text in zip(keys, ex.map(work, keys)):
            texts[k] = text

    # 2) only changed, deal-looking sites go to the AI. What happens to each site is decided by
    #    site_state.next_step(); every site ends the run with one named outcome in report.json.
    calls = changed = failed = 0
    breaker = ss.AIBreaker()
    # LLM_BATCH=1: a site that is to be read by the AI isn't sent at once. It is set aside, and after the
    # loop all of them go together as one batch (2b below). Not set: each is asked on the spot, as always.
    by_batch = llm.batch_on()
    set_aside = []  # (site, its text, its saved entry, the text's fingerprint)

    def finish(k, entry, outcome):
        report[k]["outcome"] = outcome
        if outcome in ss.SEEN_TODAY:
            entry["seen_at"] = TODAY  # "last seen on their site": not moved on for a site that is only waiting

    def ai_answered(k, text, entry, h, raw):
        """The AI's deals for one site, whichever way they came: checked, saved, and noted in the report."""
        nonlocal changed
        breaker.success()
        kept = [x for x in (clean_or_drop(d, sites[k]["url"], text, city_today) for d in raw) if x]
        # a page that changes every day without anything new is read weekly (site_state.nothing_new)
        quiet = ss.nothing_new(entry.get("quiet"), ss.same_deals(entry.get("deals"), kept[:6]), PROMPT_VERSION, TODAY)
        entry.pop("ai_fail", None)
        entry.pop("quiet", None)
        if quiet:
            entry["quiet"] = quiet
            if quiet.get("until"):
                report[k]["weekly_until"] = quiet["until"]
        entry.update(hash=h, pv=PROMPT_VERSION, checked_at=TODAY, deals=kept[:6])
        report[k]["result"] = f"{len(entry['deals'])} deals"
        if len(kept) < len(raw):  # price or quote not on the page, unreadable days, ...
            report[k]["dropped"] = len(raw) - len(kept)
        cache[k] = entry
        changed += 1
        return ss.EXTRACTED

    def ask_now(k, text, entry, h):
        """One site to the AI, one request at a time, and what came of it."""
        nonlocal calls
        names = sorted({b["name"] for b in sites[k]["branches"]})
        sent_before = llm.requests_made
        try:
            raw = extract_deals(names[0], sites[k]["url"], text, city=city.name, region=city.region)
        except Exception as e:  # noqa: BLE001
            msg = str(e)[:300]
            print(f"  ! AI error on {k}: {msg}")
            report[k]["result"] = f"AI error: {msg}"
            if isinstance(e, UnreadableReply):  # this text confuses the AI: don't pay to ask again tomorrow
                entry["ai_fail"] = ss.ai_failed(entry.get("ai_fail"), h, PROMPT_VERSION, TODAY)
                report[k]["retry_from"] = entry["ai_fail"]["until"]
                cache[k] = entry
            breaker.failure(msg)
            if breaker.stopped:
                print(f"Stopping AI calls: the same error {ss.SAME_ERROR_LIMIT} times in a row -> {msg}")
            return ss.AI_ERROR
        else:
            return ai_answered(k, text, entry, h, raw)
        finally:
            # every request sent counts toward both limits, failed ones too (up to 3 per site)
            calls += llm.requests_made - sent_before

    stale_before = (dt.date.today() - dt.timedelta(days=STALE_DAYS)).isoformat()
    nothing = (fingerprint(""), hashlib.sha256(b"").hexdigest())  # the fingerprint of a page with no deal text: new kind, old kind
    for k in keys:
        text, entry = texts[k], cache.get(k, {})
        if text is not None and report[k].get("partial") and entry.get("hash") and entry.get("ok_at", "") >= stale_before:
            # The home page loaded but one of the site's other pages didn't (its specials page answered 503).
            # Reading only what loaded would look like a change, cost an AI call and drop the deals on the
            # missing page, and the same again tomorrow when the page is back. So for a site read before,
            # today counts as "couldn't read it": its deals are kept. If the page stays broken for
            # STALE_DAYS, the site is read as it is.
            report[k]["status"] = f"one of its pages didn't load ({report[k]['partial']})"
            text = None
        elif (text == "" and report[k].get("js_page") and report[k].get("home_chars", 300) < 300 and not report[k].get("unconfirmed")
              and entry.get("hash") and entry["hash"] not in nothing and entry.get("ok_at", "") >= stale_before):
            # The home page came back with next to nothing on it, even after the browser drew it: a "checking
            # your browser" or "loading" page, at a site whose real page was read in the last STALE_DAYS. Taken
            # at its word it meant "no deals": the saved deals were deleted, and the AI was paid to read the real
            # page again the day after (on 13, 15 and 20 Dec 2026 hundreds of sites answered with the same
            # 73 characters, and about 130 restaurants left the app each time). So today counts as "couldn't
            # read it". A site whose page has always been this short has the fingerprint of nothing saved, and
            # is read as before; one that stays this short for STALE_DAYS is then taken at its word.
            report[k]["status"] = ss.READ_EMPTY_PAGE
            text = None
        h = fingerprint(text) if text is not None else None
        if h:
            keep_fingerprint(entry, text, h)
        if entry.get("ok_at") and "seen_at" not in entry:
            # saved before "seen_at" existed: start from the last day its page loaded, the old meaning
            entry["seen_at"] = entry["ok_at"]
        step = ss.next_step(
            readable=text is not None, fingerprint=h, has_deal_words=looks_like_deal(text),
            entry=entry, prompt_version=PROMPT_VERSION, stale_before=stale_before,
            budget_left=calls < max_calls and used_this_month + calls < monthly_cap, ai_stopped=breaker.stopped,
            blocked=report[k].get("status") in ss.BLOCKED_READS, today=TODAY,
        )
        outcome = step.outcome
        if text is None:
            failed += 1
            if step.action == ss.CLEAR:
                # site gone too long, or it said no: drop its deals, and forget its fingerprint. With the
                # fingerprint kept, a site that came back with the same page was "unchanged" and stayed empty.
                entry["deals"] = []
                entry.pop("hash", None)
        else:
            entry["ok_at"] = TODAY
            if step.action == ss.REUSE:
                cache[k] = entry
            elif step.action == ss.CLEAR:  # readable, but nothing deal-like on it
                report[k]["result"] = "no deal words found"
                entry.update(hash=h, pv=PROMPT_VERSION, deals=[], checked_at=TODAY)
                entry.pop("ai_fail", None)
                entry.pop("quiet", None)
                cache[k] = entry
            elif step.action == ss.CALL_AI:
                if by_batch:
                    # Counted now, as a request is: the limits stop the same sites they would stop today.
                    set_aside.append((k, text, entry, h))
                    calls += 1
                    continue  # its outcome is written once the batch is back (2b)
                outcome = ask_now(k, text, entry, h)
            # KEEP (deferred): the new fingerprint isn't saved, so tomorrow's run tries the AI again
            # (deferred_ai_backoff and deferred_nothing_new: once the pause is over)
        finish(k, entry, outcome)

    # 2b) LLM_BATCH=1: the sites set aside go to the AI together, at half the price (llm.run_batch). An answer
    #     is treated exactly as a normal one. A site the batch has no answer for (refused, stopped because the
    #     wait ran out, or a reply that can't be read) is asked again with a normal request, now, so no site
    #     waits for tomorrow because of the batch. If the batch can't be handed over at all, every site is.
    batch = None
    if set_aside:
        named = {f"site-{n}": item for n, item in enumerate(set_aside)}
        answers, late = {}, []
        batch = {"sites": len(set_aside), "sent": 0, "answered": 0, "fell_back": 0, "seconds": 0, "gave_up": False}
        counted = set(named)  # the sites whose batch request is (still) in `calls`
        handed = []           # the provider's names for this run's batches

        def batch_handed_over(ids):
            # Written down before the wait: the month's count so far, and the batch's name. If the run is
            # stopped while it waits (by hand, or the step runs out of time), the requests handed over are
            # still in the month's count, and the next run can ask what the batch cost (settle_batches_left).
            handed.extend(ids)
            cache["_batches_left"] = {**cache.get("_batches_left", {}), **{batch_id: TODAY for batch_id in ids}}
            usage[month] = own_usage + calls
            write_whole(city.cache, json.dumps(cache, ensure_ascii=False, indent=0))

        try:
            answers, info = llm.run_batch([
                (name, llm.request_body(sorted({b["name"] for b in sites[k]["branches"]})[0], sites[k]["url"], text,
                                        city=city.name, region=city.region)) for name, (k, text, entry, h) in named.items()],
                handed_over=batch_handed_over)
        except Exception as e:  # noqa: BLE001
            msg = str(e)[:300] or type(e).__name__
            batch["not_sent"] = msg
            info = {"no_answer": {}}
            if getattr(e, "status", 0):
                # The provider answered "no": nothing was sent, so these don't count as requests after all.
                # (No answer at all leaves it unknown, and then they stay counted, to be safe.)
                calls -= len(set_aside)
                counted = set()
            print(f"  ! The batch couldn't be sent ({msg}). Reading these {len(set_aside)} sites one at a time instead.")
        else:
            batch.update(sent=info["sent"], seconds=info["seconds"], gave_up=info["gave_up"])
            # A request the provider says it never answered (refused, stopped, or it ran out of time) is not
            # billed, so it doesn't count as a request after all: asked again below, the site counts once, as
            # it would without the switch. One with no word either way stays counted, to be safe.
            counted -= set(info["not_billed"])
            calls -= len(named) - len(counted)
            # The batches that have been read are done with. One that wasn't stays written down for the next run.
            still_left = {batch_id: day for batch_id, day in cache.get("_batches_left", {}).items()
                          if batch_id in info["left"] or batch_id not in handed}
            cache.pop("_batches_left", None)
            if still_left:
                cache["_batches_left"] = still_left
            if info["left"]:
                batch["left"] = len(info["left"])  # what these used isn't known yet: a later run adds it
        for name, (k, text, entry, h) in named.items():
            try:
                raw = llm.parse_reply(answers[name]) if name in answers else None
            except llm.LLMError:
                raw, info["no_answer"][name] = None, "its reply couldn't be read"
            if raw is None:
                late.append((name, k, text, entry, h))
            else:
                batch["answered"] += 1
                finish(k, entry, ai_answered(k, text, entry, h, raw))
        for name, k, text, entry, h in late:
            if breaker.stopped:  # the AI is refusing everything: as on any day, the rest wait for tomorrow
                finish(k, entry, ss.DEFERRED_AI_STOPPED)
                continue
            # The limits hold here as in the loop above. A site's own batch request, if it is still counted,
            # isn't held against it: the site was within the limits when it was set aside, and asking again is
            # the second try it would get on any day. So the most a run goes over a limit is one site's tries.
            own = 1 if name in counted else 0
            if not (calls - own < max_calls and used_this_month + calls - own < monthly_cap):
                why = "the batch couldn't be sent" if "not_sent" in batch else f"no answer from the batch ({info['no_answer'].get(name, 'no result')})"
                report[k]["batch"] = f"{why}; not asked again today: the limit on AI calls was reached"
                finish(k, entry, ss.DEFERRED_BUDGET)
                continue
            if "not_sent" not in batch:
                report[k]["batch"] = f"no answer from the batch ({info['no_answer'].get(name, 'no result')}); asked again on its own"
            batch["fell_back"] += 1
            finish(k, entry, ask_now(k, text, entry, h))
        took = f"{batch['seconds'] // 60} min {batch['seconds'] % 60} s"
        if "not_sent" not in batch:
            print(f"AI reads by batch (half price): {batch['answered']} of {batch['sent']} answered in {took}"
                  + (f" · the wait ran out, so the batch was stopped" if batch["gave_up"] else "")
                  + (f" · {len(late)} had no usable answer: {batch['fell_back']} asked again one at a time" if late else "")
                  + (" · the batch had not ended (or its results couldn't be fetched): what it used is added on a later run, once it is known"
                     if batch.get("left") else ""))
    ai_stopped = breaker.stopped_with

    usage[month] = own_usage + calls  # AI requests sent this month, including ones that failed
    # What those requests used, in tokens: the report says it for this run, and the cache keeps the month's
    # total by model beside "_usage", so health.py can say what the month has cost. "_usage" stays as it is.
    used_now = {k: llm.tokens_used[k] - n for k, n in tokens_before.items()}
    used_now = {k: n for k, n in used_now.items() if n or k in ALWAYS_COUNTED}
    if calls or any(used_now.values()):  # (tokens without calls: a batch left unread by an earlier run, settled today)
        add_tokens(cache.setdefault("_tokens", {}).setdefault(month, {}), {llm.model(): {"calls": calls, **used_now}})
    month_tokens = add_tokens(tokens_elsewhere(city, month), cache.get("_tokens", {}).get(month, {}))

    # diagnostics report: why each site did or didn't produce deals
    status = collections.Counter(v.get("status", "?") for v in report.values())
    print("Site status:", ", ".join(f"{n}× {s}" for s, n in status.most_common()))
    results = collections.Counter(v.get("result", "unchanged/skipped") for v in report.values() if v.get("status") == ss.READ_OK)
    print("Readable sites:", ", ".join(f"{n}× {s}" for s, n in results.most_common(8)))
    outcomes = collections.Counter(v.get("outcome") for v in report.values())
    print("Outcomes:", ", ".join(f"{n}× {o}" for o, n in outcomes.most_common()))
    write_whole(city.report, json.dumps(
        {"date": TODAY, "city": city.id, "ai_calls": calls, "ai_tokens": {"model": llm.model(), **used_now}, "ai_stopped": ai_stopped,
         # the month's budget is one for all cities; health.py says so when it is used up
         "ai_month": {"month": month, "used": used_this_month + calls, "limit": monthly_cap, "run_limit": max_calls},
         "ai_month_tokens": month_tokens,  # what the month's calls used, all cities together, by model
         # LLM_BATCH=1 and something to read: how many sites went by batch, how many it answered, how long
         # it took, how many were asked again one at a time ("not_sent": why it couldn't be sent at all;
         # "left": batches whose results weren't read, so what they used is not in this run's tokens yet)
         **({"ai_batch": batch} if batch else {}),
         "status_counts": dict(status),
         "outcome_counts": {o: outcomes.get(o, 0) for o in ss.OUTCOMES}, "sites": report}, indent=1, ensure_ascii=False))
    # Saved here, before publishing: today's AI answers and the month's count are paid for, so nothing that
    # goes wrong below (a typo in a hand-edited file once did) may throw them away.
    write_whole(city.cache, json.dumps(cache, ensure_ascii=False, indent=0))
    dropped = sum(v.get("dropped", 0) for v in report.values())
    print(f"AI calls this run: {calls} · sites with new content: {changed} · unreachable: {failed}"
          f" · AI deals dropped by checks (price or quote not on the page, unreadable days): {dropped}")

    # 3) build the published file
    by_id = {r["id"]: r for r in restaurants}
    deals, dropped_elsewhere, dropped_not_ours = site_deals(sites, cache, city_today, places)
    used = {i for d in deals for i in d["restaurant_ids"]}

    for m in manual_deals(city):
        if m.get("valid_until") and m["valid_until"] < city_today:
            continue
        ids = m.get("restaurant_ids") or [
            r["id"] for r in restaurants
            if (m.get("brand") and (r.get("brand") or r["name"]).lower().startswith(m["brand"].lower()))
        ]
        ids = [i for i in ids if i in by_id] or []
        if ids:
            deals.append({**{k2: v for k2, v in m.items() if k2 not in ("locations", "brand", "restaurant")}, "restaurant_ids": ids})
            used.update(ids)
        elif m.get("locations"):  # places not (yet) matched in OSM: carry their own coordinates
            rids = []
            for n, loc in enumerate(m["locations"]):
                rid = f"manual-{m['id']}-{n}"
                by_id[rid] = {"id": rid, "name": m["restaurant"], "lat": loc["lat"], "lng": loc["lng"],
                              "address": loc.get("address", ""), "website": m.get("website")}
                rids.append(rid)
            deals.append({**{k2: v for k2, v in m.items() if k2 not in ("locations", "brand", "restaurant")}, "restaurant_ids": rids})
            used.update(rids)

    pub_restaurants = [{k2: by_id[i].get(k2) for k2 in ("id", "name", "lat", "lng", "address", "website")} for i in sorted(used)]
    out = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "city": city.name,
           # this city's clock: deal days and times are in this local time. utc_offset_hours is the offset in
           # effect now; observes_dst says whether it changes in spring and fall (Toronto) or never (AB, BC)
           "city_id": city.id, "timezone": city.timezone, "observes_dst": city.observes_dst,
           "utc_offset_hours": int(ds.local_time(city.timezone).utcoffset().total_seconds() // 3600),
           # how to tell whether a deal is on (days, times, valid dates): same rules for every app reading this file
           "rules": "https://github.com/ctyhuofc/foodish/blob/main/spec/deal-states.json",
           # where the restaurant list comes from (both licences ask for credit when the data is shared)
           "attribution": "Places © OpenStreetMap contributors (ODbL, openstreetmap.org/copyright) and "
                          "Overture Maps Foundation (CDLA-Permissive-2.0 / Apache-2.0, overturemaps.org). "
                          "Deals from each restaurant's own website.",
           "restaurants": pub_restaurants, "deals": deals}
    published = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    write_whole(city.deals, published)
    write_whole(city.site_copy, published)
    print(f"Published {len(deals)} deals at {len(pub_restaurants)} locations -> {city.deals}"
          f" ({dropped_elsewhere} left out: only at branches outside {city.name};"
          f" {dropped_not_ours} left out: for another restaurant on the same website)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cities", nargs="*", help="city ids from cities.json (default: every city)")
    ap.add_argument("--limit", type=int, default=0, help="only process N sites per city (for testing)")
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()

    failed = []
    for city in cities.pick(args.cities):
        if not city.restaurants.exists():
            # discover.py hasn't found this city's restaurants yet (it reports its own errors)
            print(f"::warning title={city.name} skipped::No restaurant list yet ({city.restaurants.relative_to(ROOT)}). "
                  f"Run the workflow with task 'discover' or: python pipeline/discover.py {city.id}")
            continue
        try:
            run_city(city, args)
        except Exception as e:  # noqa: BLE001  one city failing must not stop the others
            print(f"::error title=Deal refresh failed for {city.name}::{type(e).__name__}: {e}")
            failed.append(city.name)
    problems = ([f"Deal refresh failed for: {', '.join(failed)}."] if failed else []) + \
               ([f"Deals were published, but {len(MANUAL_PROBLEMS)} problem(s) in the hand-added deals need fixing "
                 "(see the errors above)."] if MANUAL_PROBLEMS else [])
    if problems:
        sys.exit(" ".join(problems))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--pdf-text"]:  # the separate copy that reads one PDF (see pdf_text_apart)
        sys.stdout.buffer.write(pdf_text(sys.stdin.buffer.read()).encode("utf-8", "replace"))
        sys.exit(0)
    if sys.argv[1:2] == ["--render-page"]:  # the separate copy that runs the browser (see render_js)
        render_page(sys.argv[2], sandbox="--no-sandbox" not in sys.argv[3:])
    else:
        main()
