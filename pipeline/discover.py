"""Step 1 (weekly): find every restaurant / bar / café in each city from OpenStreetMap.

Free, no API key. Writes each city's restaurants.json (Edmonton: data/restaurants.json,
others: data/<city>/restaurants.json). The area searched is the city's "bbox" in cities.json.

Usage:  python pipeline/discover.py              (every city)
        python pipeline/discover.py vancouver    (one city)
"""
import calendar
import collections
import json
import os
import unicodedata
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

import cities

ROOT = Path(__file__).resolve().parent.parent
BRAND_SITES = ROOT / "data" / "brand_sites.json"       # brand -> website overrides (optional, shared by all cities)

AMENITIES = "restaurant|fast_food|pub|bar|cafe|biergarten|ice_cream"
# Free public OpenStreetMap query servers, run by different people. Each is sometimes full or down, so a
# query goes to the next one when one fails. (overpass.kumi.systems was dropped in Dec 2026: its
# database was gone and it sent an error page instead of data.)
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
ROUNDS = 3             # how many times the list of servers is gone through for one city
ROUND_WAIT = 30        # seconds before the second round; twice that before the third
SECOND_TRY_WAIT = 120  # seconds before a city that failed is tried once more, after the other cities
UA = "FoodishBot/1.0 (+https://www.foodish.ca/bot)"



def query(bbox) -> str:
    box = ",".join(str(x) for x in bbox)  # south, west, north, east
    return f"""
[out:json][timeout:180];
(
  node["amenity"~"^({AMENITIES})$"]["name"]({box});
  way["amenity"~"^({AMENITIES})$"]["name"]({box});
);
out center tags;
"""


# Links that aren't a restaurant's own website (social pages, directories, delivery and booking apps).
# Matched on whole domain labels, so "x.com" never blocks "x.company.ca" and "yelp" never blocks "yelpizza.ca".
NOT_A_RESTAURANT_SITE = {
    "facebook", "instagram", "linktr", "tiktok", "twitter", "x", "youtube", "linkedin", "foursquare",
    "doordash", "skipthedishes", "ubereats", "grubhub", "fantuan", "ritual", "yelp", "tripadvisor",
    "pagesjaunes", "yellowpages", "google", "goo", "opentable", "zomato", "allmenus", "menupages", "mapquest",
    # shared listing / guide / menu-hosting sites that many unrelated places link to
    "timeout", "blogto", "zomi",
}


def not_restaurant_site(host: str) -> bool:
    labels = host.lower().split(":")[0].removeprefix("www.").split(".")
    # the site's own name is the label before the ending: yelp.ca, m.facebook.com, tripadvisor.co.uk
    end = 2 if len(labels) > 2 and labels[-2] in {"co", "com", "org", "net"} else 1
    return len(labels) > end and labels[-end - 1] in NOT_A_RESTAURANT_SITE


def norm_site(url):
    """A website as we save it, or None if it isn't one we should visit. Anyone can edit OpenStreetMap, so an
    address that points somewhere a restaurant's site never is (a bare number like 127.0.0.1, a machine on a
    private network, a hidden login like www.timhortons.com@evil.ca, an odd port) is left off."""
    if not url:
        return None
    url = url.strip().split(";")[0]
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        p = urlparse(url)
        host, port = (p.hostname or "").rstrip("."), p.port
    except ValueError:  # a broken port or IPv6 address
        return None
    if not host or p.username is not None or "@" in p.netloc or not_restaurant_site(host):
        return None  # social pages, directories and delivery apps: not the restaurant's own site
    if ":" in host or not re.fullmatch(r"[a-z][a-z0-9-]*", host.split(".")[-1]) or "." not in host \
            or host.endswith((".local", ".internal", ".localhost")):
        return None  # a bare number (IP address), or a name that only works inside a private network
    scheme = p.scheme.lower()
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        return None
    return f"{scheme}://{host}{p.path.rstrip('/') or ''}"


def place_name(name: str) -> str:
    """OpenStreetMap sometimes lists two spellings joined by ";" ("The Canadian Brew House;The Canadian Brewhouse"):
    keep the first."""
    return name.split(";")[0].strip() or name


def address(t):
    num, street = t.get("addr:housenumber"), t.get("addr:street")
    if num and street:
        return f"{num} {street}"
    return t.get("addr:full") or street or ""


# A copy of the map up to a week old is still newer than last Sunday's list; an older one would undo it.
MAX_MAP_AGE_DAYS = 7


def places_in(r) -> list:
    """The places in one server's answer. Raises, in plain words, if the answer can't be used: a full
    server answers with an error code, a broken one with a web page, one that ran out of time with
    an empty or partial list and a "remark" saying so, and one that has fallen behind with a copy of the
    map that is weeks old (14 and 20 Dec 2026: closed places came back and the newest were marked missing)."""
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        raise RuntimeError("sent an error page instead of data") from None
    if not isinstance(body, dict) or not isinstance(body.get("elements"), list):
        raise RuntimeError("sent an answer with no list of places")
    remark = str(body.get("remark") or "")
    if "error" in remark.lower():
        raise RuntimeError(f"gave up part-way: {remark[:120]}")
    try:  # every answer says when its copy of the map was last brought up to date; no date, no check
        updated = calendar.timegm(time.strptime(body["osm3s"]["timestamp_osm_base"], "%Y-%m-%dT%H:%M:%SZ"))
    except (KeyError, TypeError, ValueError):
        updated = None
    if updated is not None and time.time() - updated > MAX_MAP_AGE_DAYS * 86400:
        raise RuntimeError(f"its copy of the map is {int((time.time() - updated) // 86400)} days old")
    return body["elements"]


def fetch(bbox):
    problems = {}  # server -> what went wrong on its latest try
    for attempt in range(ROUNDS):
        if attempt:
            time.sleep(ROUND_WAIT * attempt)
        for url in OVERPASS:
            try:
                r = requests.post(url, data={"data": query(bbox)}, headers={"User-Agent": UA}, timeout=240)
                return places_in(r)
            except Exception as e:  # noqa: BLE001
                problems[urlparse(url).netloc] = str(e)
    raise RuntimeError("OpenStreetMap (Overpass) didn't answer: " + "; ".join(f"{h}: {p}" for h, p in problems.items()))


# Names too generic to treat as one business: two "Café"s in a city are usually unrelated.
GENERIC_NAMES = {"cafe", "coffee", "coffeeshop", "restaurant", "pizza", "sushi", "pho", "bar", "pub", "grill",
                 "kitchen", "deli", "bakery", "cafeteria", "foodcourt", "bistro", "diner", "tea", "bubbletea",
                 "shawarma", "donair", "burger", "burgers", "noodles", "ramen", "takeout", "snackbar", "canteen"}


def name_key(name: str | None) -> str:
    """'Thaï Express', 'thai express!' and 'Thai-Express' all become 'thaiexpress'."""
    s = unicodedata.normalize("NFKD", (name or "").lower().replace("&", "and"))
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in s if not unicodedata.combining(c)))


def load_brand_sites() -> dict:
    """data/brand_sites.json: chain name -> website, for chains whose branches have none on OpenStreetMap.
    Keys starting with "_" are notes. Shared by every city, so list only real chains, not common names."""
    raw = json.loads(BRAND_SITES.read_text()) if BRAND_SITES.exists() else {}
    return {name_key(k): v for k, v in raw.items() if not k.startswith("_")}


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def shared_site(urls: list[str]) -> str | None:
    """The one website a chain's branches agree on, or None if they don't.
    Counts by domain, so one odd branch (a Starbucks inside a Mac's that lists macs.ca) can't win:
    the domain must be listed by more than half of the branches that list one. Shares the page most
    of them list, or the domain's home page when each branch lists its own store page."""
    hosts = collections.Counter(_host(u) for u in urls)
    host, n = hosts.most_common(1)[0]
    if n * 2 <= len(urls):
        return None  # branches disagree: better no website than the wrong restaurant's
    on_host = collections.Counter(u for u in urls if _host(u) == host)
    url, count = min(on_host.items(), key=lambda kv: (-kv[1], len(kv[0])))
    if count == 1 and len(on_host) > 1:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}"
    return url


# A lone branch's website is replaced by its chain's only when at least this many branches agree on the chain's.
CHAIN_AGREES = 3


def _site_name(host: str) -> str:
    """'order.blenz.com' and 'www.blenz.ca' -> 'blenz': the part of a domain that names the business."""
    parts = host.split(".")
    return parts[-2] if len(parts) >= 2 else host


def _odd_one_out(site: str, chain_site: str, keys: set[str], urls: list[str]) -> bool:
    """True when a branch lists another business's website: its chain's branches agree on a different site,
    no other branch lists this domain, and the domain names neither the chain (blenz.ca vs blenz.com is kept)
    nor this place's own name or brand (a franchise's bostonpizza-whyte.ca is kept).
    Example: one Toronto Starbucks inside a Mac's lists macs.ca."""
    host, chain_host = _host(site), _host(chain_site)
    hosts = collections.Counter(_host(u) for u in urls)
    if hosts[chain_host] < CHAIN_AGREES or hosts[host] != 1:
        return False
    if _site_name(host) == _site_name(chain_host) or _site_name(chain_host) in name_key(host):
        return False
    return not any(k in name_key(host) for k in keys)


def link_websites(rows: list[dict], brand_sites: dict) -> int:
    """Give branches with no website one they can share, and correct a branch whose listed website is another
    business's (see _odd_one_out). Any other listed website is kept.
      1. the chain is in brand_sites.json (the owner's list: it always wins, see `chosen` below)
      2. other branches in this city with the same brand tag or the same (non-generic) name agree on one
         (see shared_site; if they disagree, the gap is left)
    Returns how many places got a website (filled or corrected)."""
    listed = collections.defaultdict(list)
    for r in rows:
        if r.get("website"):
            for k in {name_key(r.get("brand")), name_key(r["name"])} - {""}:
                listed[k].append(r["website"])
    known = {k: shared_site(urls) for k, urls in listed.items()}
    # Websites nobody on OpenStreetMap vouches for: every place that lists one got it as a guess from Overture.
    # A branch that is given such a site here is marked as a guess too, so scrape.py still checks that the
    # site really is theirs (confirmed_site). Unmarked, the copy made the check skip the whole site.
    vouched = {_host(r["website"]) for r in rows if r.get("website") and r.get("website_source") != "overture"}
    guessed = {_host(r["website"]) for r in rows if r.get("website") and r.get("website_source") == "overture"} - vouched
    # The owner's own list wins over what branches on OpenStreetMap agree on: anyone can edit OpenStreetMap,
    # so three made-up "Dairy Queen" entries listing another site must not repoint every Dairy Queen.
    chosen = {k: s for k, s in ((k, norm_site(v)) for k, v in brand_sites.items()) if s}
    filled = 0
    for r in rows:
        if r.get("website"):
            keys = {name_key(r.get("brand")), name_key(r["name"])} - {""}
            for k in keys - GENERIC_NAMES:
                if k in chosen and _host(chosen[k]) != _host(known.get(k) or ""):
                    break  # branches agree on a site the owner's list doesn't name: change nothing
                if known.get(k) and _odd_one_out(r["website"], known[k], keys, listed[k]):
                    r["website"] = known[k]
                    if k not in chosen and _host(known[k]) in guessed:
                        r["website_source"] = "overture"
                    filled += 1
                    break
            continue
        for k in [name_key(r.get("brand")), name_key(r["name"])]:
            if not k or k in GENERIC_NAMES:
                continue
            site = chosen.get(k) or known.get(k)
            if site:
                r["website"] = site
                if k not in chosen and _host(site) in guessed:
                    r["website_source"] = "overture"  # a copy of a guess is still a guess (the owner's list isn't)
                filled += 1
                break
    return filled


def add_overture(city: cities.City, rows: list[dict]) -> None:
    """Fill remaining gaps from Overture Maps, then share those sites with same-name branches.
    Optional: if Overture can't be reached, the websites it gave last time are kept (keep_overture);
    with OVERTURE=0 it is skipped altogether."""
    if os.environ.get("OVERTURE") == "0":
        return
    try:
        import overture
        n = overture.fill_websites(city, rows)
        n += link_websites(rows, load_brand_sites())  # the owner's list still wins over shared sites
        print(f"{city.name}: Overture Maps filled {n} more websites")
    except Exception as e:  # noqa: BLE001
        kept = keep_overture(city, rows)
        print(f"::warning title=Overture skipped for {city.name}::{type(e).__name__}: {str(e)[:200]} "
              f"({kept} websites found through Overture before were kept)")


def keep_overture(city: cities.City, rows: list[dict]) -> int:
    """Overture couldn't be reached this week. The list is rebuilt from OpenStreetMap every week, so without
    this every website that only Overture knows would be gone from it, and those restaurants' deals with them
    (724 deals across the three cities in Dec 2026) until a later week worked. Places that got their website
    from Overture last time keep it, and it is shared with same-name branches as usual. Returns how many."""
    try:
        previous = {r["id"]: r for r in json.loads(city.restaurants.read_text())}
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    kept = 0
    for r in rows:
        old = previous.get(r["id"]) or {}
        if not r.get("website") and old.get("website") and old.get("website_source") == "overture":
            r["website"], r["website_source"] = old["website"], "overture"
            kept += 1
    return kept + link_websites(rows, load_brand_sites()) if kept else 0


KEEP_MISSING_DAYS = 21  # OpenStreetMap can answer with an incomplete list: keep a vanished place this long
SAME_SPOT_METRES = 50   # a same-name place this close is the vanished one re-drawn (a point turned into a building's centre moves this far)


def keep_missing(rows: list[dict], city: cities.City, today: str | None = None) -> list[dict]:
    """Places on the previous list that OpenStreetMap didn't return this time are kept, marked
    missing_since, for KEEP_MISSING_DAYS; then they're dropped (closed or deleted for real).
    Places that come back lose the mark.
    A place that was re-drawn on OpenStreetMap comes back under a new id: when this time's list has a place
    with the same name on the same spot, the old entry is not kept, or the restaurant would be listed twice
    (Vancouver, Dec 2026: 56 places, and the app said "Also at 1 more location" outside one-location bars)."""
    from overture import metres
    today = today or time.strftime("%Y-%m-%d")
    try:
        previous = json.loads(city.restaurants.read_text())
    except (OSError, ValueError):
        return rows
    seen = {r["id"] for r in rows}
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.mktime(time.strptime(today, "%Y-%m-%d")) - KEEP_MISSING_DAYS * 86400))
    here = collections.defaultdict(list)  # this time's places by name; without coordinates, never "the same spot"
    for r in rows:
        if r.get("lat") is not None and r.get("lng") is not None:
            here[name_key(r["name"])].append(r)
    kept = []
    for r in previous:
        if r["id"] in seen or not str(r["id"]).startswith("osm-"):  # hand-added places are re-read from their file
            continue
        if r.get("lat") is not None and r.get("lng") is not None and any(
                metres(r, n) <= SAME_SPOT_METRES for n in here[name_key(r.get("name"))]):
            continue  # re-drawn, not gone: it is already on this time's list under its new id
        since = r.get("missing_since") or today
        if since > cutoff:
            kept.append({**r, "missing_since": since})
    if kept:
        print(f"{city.name}: {len(kept)} places missing from OpenStreetMap this time; kept until they've been gone {KEEP_MISSING_DAYS} days")
    return rows + kept


def relink(city: cities.City) -> None:
    """Re-apply link_websites() to a city's saved list without asking OpenStreetMap again."""
    rows = json.loads(city.restaurants.read_text())
    before = sum(1 for r in rows if r.get("website"))
    n = link_websites(rows, load_brand_sites())
    city.restaurants.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    after = sum(1 for r in rows if r.get("website"))
    print(f"{city.name}: {n} websites filled or corrected ({before} -> {after} of {len(rows)} places have one)")


def discover(city: cities.City) -> None:
    els = fetch(city.bbox)
    rows = []
    for e in els:
        t = e.get("tags", {})
        lat = e.get("lat") or e.get("center", {}).get("lat")
        lng = e.get("lon") or e.get("center", {}).get("lon")
        if lat is None or lng is None:
            continue
        brand = t.get("brand") or None
        site = norm_site(t.get("website") or t.get("contact:website") or t.get("brand:website"))
        rows.append({
            "id": f"osm-{e['type'][0]}{e['id']}",
            "name": place_name(t["name"]),
            "brand": brand,
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "address": address(t),
            "website": site,
            "cuisine": t.get("cuisine"),
            "kind": t.get("amenity"),
        })

    link_websites(rows, load_brand_sites())
    add_overture(city, rows)

    rows = keep_missing(rows, city)

    if city.extra_restaurants.exists():
        rows.extend(json.loads(city.extra_restaurants.read_text()))

    if not rows:
        raise RuntimeError("OpenStreetMap returned no places; keeping the existing list")
    rows.sort(key=lambda r: r["name"].lower())
    city.restaurants.parent.mkdir(parents=True, exist_ok=True)
    city.restaurants.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    with_site = sum(1 for r in rows if r["website"])
    sites = len({urlparse(r["website"]).netloc for r in rows if r["website"]})
    print(f"{city.name}: {len(rows)} places found, {with_site} with a website ({sites} unique sites) -> {city.restaurants}")


def discover_all(todo: list) -> list[str]:
    """Discover every city in `todo`. One city failing must not stop the others, and a city that fails
    gets one more try after the rest: the servers are usually only full for a few minutes. Returns the
    names of the cities that failed both times (they keep their previous list)."""
    again = []
    for city in todo:
        try:
            discover(city)
        except Exception as e:  # noqa: BLE001
            print(f"{city.name}: couldn't find restaurants ({e}). Trying once more after the other cities.")
            again.append(city)
    if again:
        time.sleep(SECOND_TRY_WAIT)
    failed = []
    for city in again:
        try:
            discover(city)
        except Exception as e:  # noqa: BLE001
            print(f"::error title=Couldn't find restaurants in {city.name}::{e}")
            failed.append(city.name)
    return failed


def main():
    args = sys.argv[1:]
    if "--relink" in args:  # fill websites from brand_sites.json and same-name branches, no OpenStreetMap query
        for city in cities.pick([a for a in args if a != "--relink"]):
            relink(city)
        return
    failed = discover_all(cities.pick(args))
    if failed:
        sys.exit(f"Restaurant discovery failed for: {', '.join(failed)}. Other cities were updated; a city that failed keeps its previous list.")


if __name__ == "__main__":
    main()
