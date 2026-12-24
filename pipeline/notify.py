"""Step 3 (daily, ~3:45 pm Edmonton / 2:45 pm Vancouver / 4:45 or 5:45 pm Toronto): send each alert subscriber a push for today's
deals near them. Deals from every city are considered; "near" is the subscriber's own radius.
Only deals still on or still to come today (on that city's clock) count: one that already ended is left out.

Needs: API_URL, ADMIN_TOKEN, VAPID_PRIVATE_KEY, VAPID_SUBJECT (e.g. mailto:you@foodish.ca)

One bad sign-up can't stop the others: each subscriber is tried on its own, with a 10-second limit, and the
whole send stops after 10 minutes. Endpoints are personal data and the Actions log is public, so the log only
ever shows counts and error types.

Once a day: when a send finishes, the time is noted in data/alerts_sent.json (cities.ALERTS_SENT) and the
workflow saves it. GitHub's own late backup run reads that note (pipeline/plan.py) and doesn't send again.
"""
import base64
import binascii
import datetime as dt
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.asymmetric import ec  # comes with pywebpush
from pywebpush import WebPushException, webpush

import cities
import deal_state as ds  # the shared deal-timing rules (spec/deal-states.json)

ROOT = Path(__file__).resolve().parent.parent


def _api_url():
    """The alerts service address: the API_URL variable if set, else the one the app uses (site/config.js)."""
    if os.environ.get("API_URL"):
        return os.environ["API_URL"]
    m = re.search(r'API_URL:\s*"([^"]*)"', (ROOT / "site" / "config.js").read_text())
    return m.group(1) if m else ""


API = _api_url().rstrip("/")
AUTH = {"Authorization": f"Bearer {os.environ.get('ADMIN_TOKEN', '')}"}
SEND_TIMEOUT = 10        # seconds per push service call
BUDGET = 10 * 60         # seconds for all the sends together, well inside the workflow's time limit
LIST_TRIES = 3           # times to ask for a page of sign-ups before giving up on it
LIST_WAIT = 5            # seconds between those tries
MAX_PAGES = 100          # pages of sign-ups to follow (500 each); far more than the service will store

# The push services real browsers use; same list as worker/worker.js (tests/test_notify.py checks they match).
PUSH_HOSTS = ["fcm.googleapis.com"]
PUSH_HOST_ENDINGS = [".push.services.mozilla.com", ".notify.windows.com", ".push.apple.com"]


def _key_bytes(s):
    """A browser key (base64url or base64, padding optional) as bytes, or None if it isn't one."""
    if not isinstance(s, str) or len(s) > 200 or not re.fullmatch(r"[A-Za-z0-9_+/-]+={0,2}", s):
        return None
    t = s.rstrip("=").replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(t + "=" * (-len(t) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None


def good_subscription(sub):
    """Is this a real browser push sign-up (a known push service, proper keys)? Same rules as the worker."""
    if not isinstance(sub, dict):
        return False
    e = sub.get("endpoint")
    if not isinstance(e, str) or len(e) > 1000 or not re.fullmatch(r"[\x21-\x7e]+", e):
        return False
    try:
        u = urlsplit(e)
        host, port = u.hostname or "", u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username is not None or u.password is not None or port is not None:
        return False
    if host not in PUSH_HOSTS and not any(host.endswith(end) for end in PUSH_HOST_ENDINGS):
        return False
    if not e.startswith(f"https://{host}/"):
        return False
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    p256dh, auth = _key_bytes(keys.get("p256dh")), _key_bytes(keys.get("auth"))
    if not (p256dh and len(p256dh) == 65 and p256dh[0] == 4 and auth and len(auth) == 16):
        return False
    try:  # the browser's key must be a real point on the P-256 curve, or the alert can't be encrypted for it
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
        return True
    except ValueError:
        return False


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _unsubscribe(endpoint):
    """Ask the worker to forget a sign-up. A failure here never stops the run.
    The admin token goes along so the service doesn't count this clean-up against its hourly limit."""
    try:
        requests.post(f"{API}/unsubscribe", json={"endpoint": endpoint}, headers=AUTH, timeout=15)
    except Exception:  # noqa: BLE001
        pass


class _ListTrouble(Exception):
    """A page of sign-ups couldn't be read; the text says why, in one line (never the token or the reply's headers)."""


def _why(code):
    """What an error answer from the alerts service means, in words the owner can act on."""
    if code in (401, 403, 404):  # the service answers "not found" to a wrong or missing password
        return f"the alerts service said {code} (check ADMIN_TOKEN and API_URL)"
    if code == 400:  # the service from before Dec 2026 says this for its own trouble too
        return ("the alerts service said 400. An older copy of the service says that when its own storage fails, or when "
                "the list has grown too long for it: update it (GitHub → Actions → Set up alerts service → Run workflow)")
    return (f"the alerts service had a problem of its own (it said {code}). ADMIN_TOKEN and API_URL are fine; "
            "this usually clears by itself")


def _page(cursor):
    """One page of sign-ups, as the service sent it. Trouble that may pass is tried again a couple of times."""
    params = {"paged": "1", **({"cursor": cursor} if cursor else {})}
    why = ""
    for attempt in range(LIST_TRIES):
        if attempt:
            time.sleep(LIST_WAIT)
        try:
            r = requests.get(f"{API}/subscriptions", headers=AUTH, params=params, timeout=30)
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as e:
            why = _why(e.response.status_code)
            if e.response.status_code in (401, 403, 404):
                break  # asking again won't change a wrong password or address
        except (requests.RequestException, ValueError) as e:
            why = type(e).__name__
    raise _ListTrouble(why)


def fetch_subscriptions():
    """The stored sign-ups, and whether that is all of them: (list, True or False).

    The service sends them in pages ({"subscriptions": [...], "cursor": ...}) and this follows the cursor to
    the end, so the list can be any length. A service from before pages sends one plain list: that works too.
    If the first page can't be read, the run stops with a one-line reason. If a later one can't, the people
    already read still get their alert and the second value is False."""
    subs, cursor, seen = [], None, set()
    for _ in range(MAX_PAGES):
        try:
            data = _page(cursor)
        except _ListTrouble as e:
            if not subs:
                sys.exit(f"Couldn't read alert sign-ups: {e}.")
            print(f"::warning title=Only part of the sign-up list could be read::{e}.")
            return subs, False
        if isinstance(data, list):
            return subs + data, True
        page = data.get("subscriptions") if isinstance(data, dict) else None
        if not isinstance(page, list):
            if not subs:
                sys.exit("Couldn't read alert sign-ups: the alerts service didn't send a list.")
            return subs, False
        subs += page
        cursor = data.get("cursor")
        if not cursor:
            return subs, True
        if not isinstance(cursor, str) or cursor in seen:
            return subs, False  # going round in circles: stop with what there is
        seen.add(cursor)
    return subs, False


def km(a_lat, a_lng, b_lat, b_lng):
    r = math.radians
    h = math.sin(r(b_lat - a_lat) / 2) ** 2 + math.cos(r(a_lat)) * math.cos(r(b_lat)) * math.sin(r(b_lng - a_lng) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def still_to_come(deals, now):
    """The deals that are on now, start later today, or run all day, at the city's moment `now`."""
    return [d for d in deals if ds.deal_state(d, now) in (ds.ON_NOW, ds.LATER, ds.ALL_DAY)]


def wanted_kind(kinds, categories):
    """The "only these kinds" box: no kinds listed means every kind.
    The box is free text and the deals only ever carry a short list of kinds, mostly plurals ("burgers",
    "tacos", "happy hour"). Someone who typed "burger", "taco" or "happy hour." matched nothing and got no
    alerts from a switch that showed on. So a typed kind counts when a deal's kind starts with it, or it
    starts with a deal's kind, punctuation at its ends aside. Not "anywhere inside": "tea" is inside "steak".
    site/app-state.js (wantedKind) reads the box the same way for the "near a deal" alerts: change both together."""
    want = [k for k in (str(k or "").strip(" \t\r\n.,;:!?'\"") for k in kinds or []) if k]
    return not want or any(isinstance(c, str) and c != "" and (c.startswith(k) or k.startswith(c))
                           for c in categories or [] for k in want)


def alert_for(s, todays, by_id, today):
    """The push message for one subscriber (JSON text), or None if no deal today is near them."""
    near = []
    for d in todays:
        if not wanted_kind(s.get("categories"), d.get("categories")):
            continue
        # the closest of this deal's places that we actually know, with its name
        places = [(km(s["lat"], s["lng"], by_id[i]["lat"], by_id[i]["lng"]), by_id[i]["name"])
                  for i in d.get("restaurant_ids") or [] if i in by_id]
        if places:
            dist, name = min(places, key=lambda x: x[0])
            if dist <= s.get("radius_km", 5):
                near.append((dist, d, name))
    if not near:
        return None
    near.sort(key=lambda x: x[0])
    top = near[0]
    body = f"{top[1]['title']} at {top[2]}" + (f" + {len(near) - 1} more near you" if len(near) > 1 else "")
    return json.dumps({"title": f"{len(near)} deal{'s' if len(near) > 1 else ''} near you today", "body": body,
                       "url": "https://www.foodish.ca/", "tag": f"daily-{today}"})


def note_sent(now=None):
    """Write down that today's alerts went out, for the backup run to read. Only the time: no counts, no people."""
    now = now or dt.datetime.now(dt.timezone.utc)
    note = {"about": "When the daily alerts last went out. Written by the robot (pipeline/notify.py) so the "
                     "backup run doesn't send them a second time (pipeline/plan.py). Don't edit by hand.",
            "sent_at": now.isoformat(timespec="seconds")}
    path = cities.ALERTS_SENT
    tmp = path.with_name(f".{path.name}.tmp")
    try:  # whole file or nothing, like the deals files
        tmp.write_text(json.dumps(note, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def main():
    if not API or not os.environ.get("VAPID_PRIVATE_KEY"):
        print("Push alerts aren't set up yet (README step 6) — skipping.")
        return
    by_id, todays = {}, []
    for city in cities.all_cities():
        if not city.deals.exists():
            continue
        data = json.loads(city.deals.read_text())
        by_id.update({r["id"]: r for r in data["restaurants"]})
        now = ds.now_in(city.timezone)  # the time on that city's own clock
        # deals still on or still to come today, within their valid dates (same rules as the app)
        todays += still_to_come(data["deals"], now)
    today = ds.now_in().date

    subs, whole_list = fetch_subscriptions()
    sent = gone = skipped = 0
    failed = {}  # error type -> how many
    started, left = time.monotonic(), 0
    session = requests.Session()
    session.max_redirects = 0  # push services answer directly; never follow a redirect somewhere else
    for n, s in enumerate(subs):
        if time.monotonic() - started > BUDGET:
            left = len(subs) - n
            break
        if not isinstance(s, dict) or not good_subscription(s.get("subscription")):
            skipped += 1  # junk sign-up (e.g. stored before the worker checked them): clean it up
            if isinstance(s, dict) and isinstance(s.get("subscription"), dict) and isinstance(s["subscription"].get("endpoint"), str):
                _unsubscribe(s["subscription"]["endpoint"])
            continue
        if not (_number(s.get("lat")) and _number(s.get("lng")) and _number(s.get("radius_km", 5))):
            skipped += 1
            continue
        try:
            payload = alert_for(s, todays, by_id, today)
            if payload is None:
                continue
            webpush(s["subscription"], payload, vapid_private_key=os.environ["VAPID_PRIVATE_KEY"],
                    vapid_claims={"sub": os.environ.get("VAPID_SUBJECT", "mailto:yates@foodish.ca")}, ttl=6 * 3600,
                    timeout=SEND_TIMEOUT, requests_session=session)
            sent += 1
        except WebPushException as e:
            if e.response is not None and e.response.status_code in (404, 410):  # subscriber uninstalled / revoked
                _unsubscribe(s["subscription"]["endpoint"])
                gone += 1
            else:
                failed["WebPushException"] = failed.get("WebPushException", 0) + 1
        except Exception as e:  # noqa: BLE001  one subscriber's problem never stops the others
            failed[type(e).__name__] = failed.get(type(e).__name__, 0) + 1
    nfail = sum(failed.values())
    why = " (" + ", ".join(f"{k} {v}" for k, v in sorted(failed.items())) + ")" if failed else ""
    print(f"{len(subs)} subscribers · {sent} alerts sent · {gone} expired removed · {skipped} skipped (bad sign-up)"
          f" · {nfail} failed{why}" + (f" · {left} not tried (out of time)" if left else "")
          + ("" if whole_list else " · the rest of the sign-up list couldn't be read"))
    # Red only when nothing at all got through although there were alerts to send: one bad sign-up
    # mustn't turn the daily run red, but a broken key or a push outage should. A list that couldn't be
    # read to the end counts the same way: with nothing sent, there may well have been alerts to send.
    if sent == 0 and (nfail or left or not whole_list):
        sys.exit("No alerts could be sent today.")  # no note: the backup run tries again
    note_sent()


if __name__ == "__main__":
    main()
