"""Turns a restaurant's website text into structured deals using a small, cheap AI model.

Pick a provider with environment variables:
  LLM_PROVIDER=anthropic (default)  LLM_API_KEY=...  LLM_MODEL=claude-haiku-5-5
  LLM_PROVIDER=openai-compatible    LLM_API_KEY=...  LLM_MODEL=<model>  LLM_BASE_URL=https://api.x.ai/v1   (xAI / Grok API, OpenAI, etc.)

Three switches make a read cheaper (anthropic only; each does nothing when it is not set: see switches()):
  LLM_EFFORT=low|medium|high   how hard the model works on each read (it thinks less at "low")
  LLM_THINKING=off             the model answers without thinking first
  LLM_CACHE=1                  the fixed instructions are billed at the cache price after the first read

A fourth sends a city's reads together instead of one at a time, at half the price (anthropic only; see run_batch()):
  LLM_BATCH=1                  scrape.py sets a city's changed sites aside and sends them as one batch
  LLM_BATCH_WAIT_MIN=15        the longest it waits for that batch, in minutes (1 to 20), before reading the
                               sites that have no answer yet one at a time, as always
"""
import datetime as dt
import json
import os
import re
import time

import requests

PROMPT_VERSION = 7  # bump when the instructions change, so every site is re-read once

# The deal types the AI may tag a deal with. The prompt lists exactly these, and scrape.py's clean_deal()
# drops any other tag, so a website can't talk the AI into a made-up type (each type becomes a search page).
# Changing this list changes the instructions: bump PROMPT_VERSION too.
CATEGORIES = ("wings", "burgers", "pizza", "tacos", "sushi", "pasta", "steak", "breakfast", "brunch", "chicken", "seafood",
              "appetizers", "dessert", "drinks", "happy hour", "kids", "family", "coffee", "lunch", "late night", "vegetarian")

PROMPT = """You extract restaurant DEALS for a deals app in {city}, {region}. Today is {today}.

Restaurant: {name}
Website: {url}

Below is text pulled from the restaurant's website (several pages, each starting with "### PAGE: <url>").
List every current deal a customer can use: daily/weekly specials (e.g. "Wing Wednesday 59¢ wings"),
happy hours, BOGO, kids-eat-free, discounts, limited-time offers with a price or saving.

Do NOT include: normal menu items/prices or regular combos/bundles with no stated saving, gift-card promos,
catering, events with no food/drink saving, contests, job postings, loyalty/rewards sign-up bonuses, points
programs, birthday freebies, app-download or first-order offers, membership/student/CAA/first-responder
discounts, delivery-fee offers, non-food activities, or deals that have clearly expired.
Regular menu or coupon-menu pricing (e.g. a chain's list of pizza combos at everyday prices) is NOT a deal unless
the text presents it as a special, a daily/weekly feature, or a limited-time offer.
This app is for diners in the {city} area. If the text limits a deal to other provinces, other cities, or
named locations outside the {city} area, leave it out (e.g. "at our Brampton or Milton locations" is not a
Toronto deal). Deals with no stated place are fine.
Leave out offers for the United States or other countries (US-only promos, prices in US dollars, US app deals):
only deals a diner can use in Canada count.
Leave out deals that depend on an event rather than the day of the week, such as game-day or "during the
Oilers game" specials, because the app would show them every day.
Return at most 6 deals per restaurant: the ones a diner would most want to know about.
If there are no deals, return {{"deals": []}}.

ACCURACY RULES (very important — people will drive to the restaurant based on this):
- Only state a price or saving that is written in the text. NEVER infer one. If a day has a featured item
  but no price/saving is written (e.g. "Tuesday: Wings"), set "price": null and title it as a feature
  (e.g. "Tuesday Wing Feature"), never "Half-Price" or "Cheap".
- Only use days and times that are written in the text. If a general note says e.g. "features after 2PM",
  apply it. Don't invent times.
- If a limited-time offer mentions a holiday, long weekend or season, set valid_until to its last day.
- If a deal starts on a later date ("starting Nov 30", "from December 1"), set valid_from to that date.
- If an offer is for one date only (a New Year's Eve dinner, Christmas Day, "December 31 only"), set valid_from
  and valid_until both to that date.
- Every deal needs "quote": the exact words from the text that show it is a deal, copied character for
  character (max 160 chars), including the price or saving if there is one. If you can't quote text that
  shows a special, a feature or a saving, it is not a deal: leave it out.

Return ONLY JSON in exactly this shape:
{{"deals": [{{
  "title": "short name of the deal, max 40 chars, WITHOUT the price and without day names or times (those have their own fields), e.g. 'Wing night', 'Half-price wine bottles', 'Happy hour pints'. Keep a day name only when it is the deal's own name, like 'Taco Tuesday'",
  "description": "one customer-facing sentence with the conditions (min purchase, dine-in only, with drink, etc.). Write it like a menu blurb. Never mention 'the text', 'the website', 'the page', or what isn't stated",
  "price": "the headline price or saving, max 8 chars: '59¢', '$10', '$4.75', '50% off', '$2 off', 'BOGO', 'Free', or null if none is written",
  "price_unit": "what the price buys, max 14 chars, e.g. 'per wing', 'pints', 'per taco', 'wine bottles', 'kids meal', or null",
  "days": ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"]  (only the days it runs; all 7 if every day),
  "start": "HH:MM 24h or null", "end": "HH:MM 24h or null (null = until close)",
  "categories": 1-3 lowercase tags from: {categories},
  "valid_from": "YYYY-MM-DD if it starts on a later date or is for one date only, else null",
  "valid_until": "YYYY-MM-DD if a limited-time end date is stated, else null",
  "dine_in_only": true/false,
  "applies_to": "all" or a list of specific location names/addresses if only some locations offer it,
  "source_url": "the PAGE url the deal came from",
  "quote": "the exact words from the text this deal is based on"
}}]}}

WEBSITE TEXT:
{text}
"""


class LLMError(Exception):
    """An AI request was refused; the message is the provider's own explanation."""


class UnreadableReply(LLMError):
    """The AI answered, but not with the deals list we asked for (cut off, not JSON, wrong shape)."""


# Every request sent to the AI provider, this run, whether it worked or not. scrape.py adds these up for
# the per-run and monthly limits, so a failed request counts as much as a good one. Requests that never
# got there (no connection) or were turned away (bad key, "too busy") are counted too: we can't always
# tell which ones were billed, and counting too many is the safe side.
requests_made = 0

# What the provider says its replies used, this run: the bill is made of these, not of requests. Each reply
# carries the figures; they used to be thrown away, so nobody could see what a run cost without opening the
# provider's console. The five kinds are priced differently (health.py turns them into dollars):
#   input        the part of what we sent that was billed at the normal price
#   cache_write  the part that was saved to the provider's cache (LLM_CACHE=1): a quarter dearer, once
#   cache_read   the part that was read back from that cache: a tenth of the price
#   output       what is billed as output. It already includes the model's thinking
#   thinking     the part of output that was thinking, so never add the two together
# The same five again with "batch_" in front are the tokens bought through a batch (half price for all of
# them). scrape.py writes them into the report and the month's record.
TOKEN_KINDS = ("input", "cache_write", "cache_read", "output", "thinking")
tokens_used = {prefix + kind: 0 for prefix in ("", "batch_") for kind in TOKEN_KINDS}

# The name each provider's reply gives each kind ("usage" in the reply). Anthropic's "input_tokens" leaves
# out what was written to or read from the cache; those two have their own figures.
_ANTHROPIC_USAGE = {"input": "input_tokens", "cache_write": "cache_creation_input_tokens",
                    "cache_read": "cache_read_input_tokens", "output": "output_tokens"}
_OPENAI_USAGE = {"input": "prompt_tokens", "output": "completion_tokens"}  # this kind of provider gives no thinking figure


def model():
    """The model name the requests ask for: what the tokens are filed under."""
    if os.environ.get("LLM_PROVIDER", "anthropic") != "anthropic":
        return os.environ.get("LLM_MODEL") or "unknown"
    return os.environ.get("LLM_MODEL") or "claude-haiku-5-5"


def _count_tokens(body, names, batch=False):
    """Add one reply's tokens to tokens_used. Called as soon as the reply arrives, before its text is read: a
    reply that then turns out to be unreadable was still billed. A reply that doesn't say what it used, or
    says it with something other than whole numbers, adds nothing."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return
    def whole(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0
    prefix = "batch_" if batch else ""
    for kind, name in names.items():
        tokens_used[prefix + kind] += whole(usage.get(name))
    details = usage.get("output_tokens_details")
    if isinstance(details, dict):
        tokens_used[prefix + "thinking"] += whole(details.get("thinking_tokens"))


def count_anthropic_reply(body, batch=False):
    """Add what one Anthropic reply says it used to tokens_used. batch=True for a reply that came back from
    a batch, which is billed at half price."""
    _count_tokens(body, _ANTHROPIC_USAGE, batch)


# The switches that make a read cheaper, and the values each one takes. Anything else is treated as "not
# set" and said once in the run's output, so a typo in a GitHub variable never stops the robot.
_SWITCHES = {"LLM_EFFORT": ("low", "medium", "high"), "LLM_THINKING": ("off",), "LLM_CACHE": ("1",), "LLM_BATCH": ("1",)}
_noted = set()  # the switches whose odd value has been mentioned already this run


def _switch(name):
    value = (os.environ.get(name) or "").strip().lower()
    if not value or value in _SWITCHES[name]:
        return value or None
    if name not in _noted:
        _noted.add(name)
        print(f"  ! {name} is set to {value[:20]!r}, which isn't one of: {', '.join(_SWITCHES[name])}. Carrying on as if it were not set.")
    return None


def switches():
    """The cheaper-read switches as they are set now: {"effort": "low"/"medium"/"high" or None,
    "thinking_off": bool, "cache": bool}. Not set means None or False, and the request is as it always was."""
    return {"effort": _switch("LLM_EFFORT"), "thinking_off": _switch("LLM_THINKING") == "off", "cache": _switch("LLM_CACHE") == "1"}


# For LLM_CACHE: the two places where PROMPT is about one restaurant. Everything else in it is the same for
# every restaurant of a city on one day, so the provider can keep it and bill it at the cache price.
_ABOUT = "\nRestaurant: {name}\nWebsite: {url}\n"
_TEXT = "\nWEBSITE TEXT:\n{text}\n"


def split_prompt():
    """PROMPT in two parts, with not a word changed: (the fixed instructions, the part about one restaurant).
    The first holds the city, region, date and deal types, and never a restaurant's name, website or text.
    None if PROMPT no longer has the two places it is cut at (then nothing is cached)."""
    if PROMPT.count(_ABOUT) != 1 or not PROMPT.endswith(_TEXT):
        return None
    return PROMPT[:-len(_TEXT)].replace(_ABOUT, ""), _ABOUT.lstrip("\n") + _TEXT


def request_body(name, url, text, city="Edmonton", region="Alberta"):
    """The JSON body that asks Anthropic for one restaurant's deals: what a normal call sends, and what a
    batch sends as that restaurant's "params". With no switch set it is exactly what was always sent."""
    fill = dict(today=dt.date.today().isoformat(), name=name, url=url, text=text, city=city, region=region,
                categories=", ".join(CATEGORIES))
    on = switches()
    # Haiku 5.5 rejects temperature/top_p/top_k, so none are sent. Its thinking counts toward
    # max_tokens, so leave generous room for the JSON answer.
    body = {"model": os.environ.get("LLM_MODEL") or "claude-haiku-5-5", "max_tokens": 6000}
    parts = split_prompt() if on["cache"] else None
    if parts:
        # The instructions go first, marked to be kept for 5 minutes (each read within that time renews it);
        # the restaurant follows in the message. Read one at a time, a city's reads come one after another, so
        # all but the first find the instructions already there. In a batch (LLM_BATCH=1) the provider works
        # on many reads at once, and one that starts before the first has begun to answer pays to save the
        # instructions again (a quarter dearer) instead of reading them back (a tenth): the provider says
        # 30 to 98 reads in 100 find them, and below about 22 in 100 the instructions cost more than with
        # LLM_CACHE not set. The Summary's cache figures show what a run really got.
        body["system"] = [{"type": "text", "text": parts[0].format(**fill), "cache_control": {"type": "ephemeral"}}]
        body["messages"] = [{"role": "user", "content": parts[1].format(**fill)}]
    else:
        body["messages"] = [{"role": "user", "content": PROMPT.format(**fill)}]
    if on["effort"]:
        body["output_config"] = {"effort": on["effort"]}
    if on["thinking_off"]:  # Haiku 5.5 accepts this at effort "high" or lower, which is all LLM_EFFORT allows
        body["thinking"] = {"type": "disabled"}
    return body


def _check(r):
    if r.status_code >= 400:
        try:
            err = r.json().get("error", {})
            msg = err.get("message") if isinstance(err, dict) else str(err)
            kind = err.get("type", "") if isinstance(err, dict) else ""
        except ValueError:
            msg, kind = r.text[:300], ""
        e = LLMError(f"HTTP {r.status_code} {kind}: {msg}".strip())
        e.status = r.status_code
        raise e


def _call_anthropic(body):
    """Send one request_body() and give back the text of the answer."""
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers=_anthropic_headers(),
        json=body,
        timeout=90,
    )
    _check(r)
    reply = r.json()
    count_anthropic_reply(reply)
    return "".join(b.get("text", "") for b in reply["content"])


# ---- a city's reads sent together (LLM_BATCH=1): half the price, and the answers come some minutes later ----
# Anthropic's "Message Batches": one request hands over many ordinary requests, each with a name of ours
# ("custom_id"). They are worked through in the background. We ask how the batch is doing until its
# "processing_status" is "ended", then fetch the results: one line of JSON per request, in any order, each with
# our name and a result that "succeeded" (the reply, as a normal call gives it), "errored", was "canceled" or
# "expired". Only the ones that succeeded are billed. A batch that is told to stop ("cancel") still ends, a
# little later, with the results it had got to.
NOT_BILLED = ("errored", "canceled", "expired")  # the provider's page says of each: "You aren't billed for these requests"
BATCHES = "https://api.anthropic.com/v1/messages/batches"
# How long to wait for one city's batch, in minutes, when LLM_BATCH_WAIT_MIN doesn't say. The provider says
# most batches are done in less than an hour (it does not say "a few minutes"), and only promises "within a
# day". The robot's reading step has 160 minutes for all the cities (daily.yml) and the longest run so far took
# 87. On the worst day every city waits this long, then BATCH_STOP_SECONDS more, and then reads every site one
# at a time as it does today: with three cities that is 3 x 18 = 54 minutes on top, which still fits. So does
# the most that is allowed: 3 x 23 = 69 minutes on top. At 22 minutes a city or more it would not fit on such
# a day: the step would be stopped partway through a city and that city's morning lost
# (tests/test_ai_batch.py checks the sum).
BATCH_WAIT_MIN = 15
BATCH_WAIT_MOST = 20        # LLM_BATCH_WAIT_MIN is never taken as more than this
BATCH_CHECK_SECONDS = 20    # how often the robot asks whether the batch has ended
BATCH_STOP_SECONDS = 180    # after telling a batch to stop, how long to wait for it to end with what it has
BATCH_MOST_REQUESTS = 100_000    # the provider's limits for one batch: this many requests,
BATCH_MOST_BYTES = 200_000_000   # and 256 MB (kept well under). A city's reads are a few MB at most.
_clock = time.monotonic     # the clock the wait is measured on (the tests put their own here)
_BATCH_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")  # a batch's name goes into an address: nothing else is let in


def _anthropic_headers():
    return {"x-api-key": os.environ["LLM_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"}


def batch_on():
    """True when a city's reads are to go as one batch: LLM_BATCH=1, and the provider is Anthropic (the
    other kind of provider is asked one request at a time whatever this says)."""
    return os.environ.get("LLM_PROVIDER", "anthropic") == "anthropic" and _switch("LLM_BATCH") == "1"


def batch_wait_minutes():
    """LLM_BATCH_WAIT_MIN as a number from 1 to BATCH_WAIT_MOST. Not set, or not a number: BATCH_WAIT_MIN."""
    raw = (os.environ.get("LLM_BATCH_WAIT_MIN") or "").strip()
    if not raw:
        return BATCH_WAIT_MIN
    try:
        minutes = float(raw)
        if minutes != minutes:  # "nan"
            raise ValueError(raw)
    except ValueError:
        if "LLM_BATCH_WAIT_MIN" not in _noted:
            _noted.add("LLM_BATCH_WAIT_MIN")
            print(f"  ! LLM_BATCH_WAIT_MIN is set to {raw[:20]!r}, which isn't a number of minutes. Waiting {BATCH_WAIT_MIN} minutes, as if it were not set.")
        return BATCH_WAIT_MIN
    return min(max(minutes, 1), BATCH_WAIT_MOST)


def _batch_parts(entries):
    """The requests in as few batches as the provider's size limits allow: one, for any city so far."""
    parts, size = [[]], 0
    for custom_id, body in entries:
        n = len(json.dumps(body)) + 100
        if parts[-1] and (len(parts[-1]) >= BATCH_MOST_REQUESTS or size + n > BATCH_MOST_BYTES):
            parts.append([])
            size = 0
        parts[-1].append({"custom_id": custom_id, "params": body})
        size += n
    return parts


def _batch_address(batch_id, more=""):
    if not isinstance(batch_id, str) or not _BATCH_ID.fullmatch(batch_id):
        raise LLMError(f"the AI provider gave the batch a name we can't use: {str(batch_id)[:40]!r}")
    return f"{BATCHES}/{batch_id}{more}"


def create_batch(part):
    """Hand one batch over -> the provider's name for it. Refused, or no usable answer: LLMError."""
    r = requests.post(BATCHES, headers=_anthropic_headers(), json={"requests": part}, timeout=120)
    _check(r)
    try:
        batch_id = r.json().get("id")
    except (ValueError, AttributeError):
        batch_id = None
    _batch_address(batch_id)
    return batch_id


def batch_ended(batch_id):
    """Ask how a batch is doing -> True once every request in it has an outcome."""
    r = requests.get(_batch_address(batch_id), headers=_anthropic_headers(), timeout=30)
    _check(r)
    return r.json().get("processing_status") == "ended"


def cancel_batch(batch_id):
    """Tell a batch to stop. It ends a little later, keeping the answers it already has."""
    _check(requests.post(_batch_address(batch_id, "/cancel"), headers=_anthropic_headers(), timeout=30))


def batch_results(batch_id):
    """The results of a batch that has ended -> {our name for the request: its result}. A line that isn't a
    result is skipped: that request then has no answer, and is read the normal way."""
    r = requests.get(_batch_address(batch_id, "/results"), headers=_anthropic_headers(), timeout=120, stream=True)
    _check(r)
    results = {}
    for line in r.iter_lines():
        try:
            one = json.loads(line) if line and line.strip() else None
        except ValueError:
            continue
        if isinstance(one, dict) and isinstance(one.get("custom_id"), str) and isinstance(one.get("result"), dict):
            results[one["custom_id"]] = one["result"]
    return results


def _no_answer(result):
    """Why a request in a batch has no reply, in a few plain words, for the report."""
    kind = str(result.get("type") or "no result")[:30]
    if kind == "errored":
        error = result.get("error")
        error = error.get("error", error) if isinstance(error, dict) else {}
        if isinstance(error, dict) and (error.get("type") or error.get("message")):
            return f"refused: {error.get('type') or ''} {str(error.get('message') or '')[:120]}".strip()
        return "refused"
    return {"canceled": "stopped before the AI got to it", "expired": "the AI never got to it"}.get(kind, kind)


def run_batch(entries, wait_minutes=None, handed_over=None):
    """Send many request_body()s as one batch and wait for the answers. `entries` is a list of (name, body);
    a name is 1 to 64 letters, digits, "-" or "_", and no two the same.
    `handed_over`, if given, is called once with the provider's names for the batches, as soon as they are
    handed over and before the wait: the caller's chance to write them down in case the run is stopped.
    Gives back (answers, info):
      answers  {name: the text of the reply}, only for requests the AI answered. Their tokens have been added
               to tokens_used as batch tokens (half price). The text still has to go through parse_reply().
      info     {"sent": how many requests were handed over, "seconds": how long it took,
                "gave_up": True if the wait ran out and the batch was told to stop,
                "no_answer": {name: why}, for every request without a reply,
                "not_billed": the names the provider says it did not answer and does not bill (NOT_BILLED),
                "left": the batches whose results were not read (still not ended when the robot stopped
                        waiting, or the results couldn't be fetched): what they cost is not known yet, and
                        settle_batch() finds out on a later run}
    Raises (LLMError, or whatever the connection raised) only if nothing could be handed over at all; then
    nothing was sent. After that, trouble is never raised: a request simply has no answer, and the caller reads
    that site with a normal request. requests_made is not touched: the caller counts each request it hands over.
    If the run itself is stopped during the wait (by hand, or out of time), the batch is told to stop first."""
    wait = batch_wait_minutes() if wait_minutes is None else wait_minutes
    clock = _clock
    started = clock()
    ids, sent = [], 0
    for part in _batch_parts(entries):
        try:
            ids.append(create_batch(part))
            sent += len(part)
        except Exception:  # noqa: BLE001
            if not ids:
                raise
            break  # (only ever with more than one batch) the rest have no answer
    if handed_over:
        try:
            handed_over(list(ids))
        except Exception as e:  # noqa: BLE001  not being able to write the names down doesn't stop the reads
            print(f"  ! Couldn't note the batch before waiting for it: {type(e).__name__}")
    running, give_up_at, stop_at, told = list(ids), started + wait * 60, None, set()

    def tell_to_stop():
        for batch_id in running:
            if batch_id not in told:
                try:
                    cancel_batch(batch_id)
                    told.add(batch_id)
                except Exception:  # noqa: BLE001  it may have ended this very moment (the next check says); if not, it is told again then
                    pass

    try:
        while running:
            time.sleep(BATCH_CHECK_SECONDS)
            still = []
            for batch_id in running:
                try:
                    if not batch_ended(batch_id):
                        still.append(batch_id)
                except Exception:  # noqa: BLE001  couldn't ask just now: ask again next time
                    still.append(batch_id)
            running = still
            now = clock()
            if running and stop_at is None and now >= give_up_at:
                tell_to_stop()
                stop_at = now + BATCH_STOP_SECONDS
            elif running and stop_at is not None and now >= stop_at:
                tell_to_stop()  # once more, if it never heard
                break  # still not ended: its sites are read the normal way
            elif running and stop_at is not None:
                tell_to_stop()  # only the ones that couldn't be told before
    except BaseException:
        # The run is being stopped (by hand, or the step ran out of time). A batch left alone would go on being
        # answered and billed with nobody to read it: tell it to stop on the way out.
        tell_to_stop()
        raise
    answers, no_answer, not_billed, left = {}, {}, [], list(running)
    for batch_id in ids:
        if batch_id in running:
            continue
        results = None
        for _ in range(2):  # the answers are paid for: if they can't be fetched, ask once more
            try:
                results = batch_results(batch_id)
                break
            except Exception:  # noqa: BLE001
                pass
        if results is None:
            left.append(batch_id)
            continue
        for name, result in results.items():
            message = result.get("message")
            if result.get("type") == "succeeded" and isinstance(message, dict) and isinstance(message.get("content"), list):
                count_anthropic_reply(message, batch=True)
                answers[name] = "".join(b.get("text", "") for b in message["content"] if isinstance(b, dict) and isinstance(b.get("text"), str))
            else:
                no_answer[name] = _no_answer(result)
                if result.get("type") in NOT_BILLED:
                    not_billed.append(name)
    for name, _ in entries:
        if name not in answers and name not in no_answer:
            no_answer[name] = "no answer in time" if stop_at is not None else "no result"
    return answers, {"sent": sent, "seconds": int(clock() - started), "gave_up": stop_at is not None, "no_answer": no_answer,
                     "not_billed": not_billed, "left": left}


def settle_batch(batch_id):
    """A batch from an earlier run whose results were never read (run_batch's "left", or a run that was stopped
    during the wait): find out what it cost. Ended -> its answered requests' tokens are added to tokens_used as
    batch tokens, and True. Still going -> it is told to stop again, and False (ask on the next run). The
    answers themselves are not used: those sites have been read since. Raises if the provider can't be asked."""
    if not batch_ended(batch_id):
        cancel_batch(batch_id)
        return False
    for result in batch_results(batch_id).values():
        message = result.get("message")
        if result.get("type") == "succeeded" and isinstance(message, dict):
            count_anthropic_reply(message, batch=True)
    return True


def _base_url():
    """The OpenAI-compatible provider's address. Only https://, so the API key is never sent unencrypted."""
    base = (os.environ.get("LLM_BASE_URL") or "https://api.x.ai/v1").strip().rstrip("/")
    if not base.lower().startswith("https://"):
        raise LLMError("LLM_BASE_URL must start with https:// (an http:// address would send the API key unencrypted)")
    return base


def _call_openai_compatible(prompt):
    base = _base_url()
    r = requests.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {os.environ['LLM_API_KEY']}", "content-type": "application/json"},
        json={"model": os.environ["LLM_MODEL"], "temperature": 0, "max_tokens": 2000,
              "response_format": {"type": "json_object"},
              "messages": [{"role": "user", "content": prompt}]},
        timeout=90,
    )
    _check(r)
    reply = r.json()
    _count_tokens(reply, _OPENAI_USAGE)
    return reply["choices"][0]["message"]["content"]


def parse_reply(out):
    """The deals list from the AI's reply. An empty list only when the AI really said {"deals": []}.
    A reply we can't read (cut off, not JSON, wrong shape) raises LLMError, so the site's saved deals
    are kept and it is retried tomorrow, instead of being saved as "no deals"."""
    m = re.search(r"\{.*\}", out or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        data = None
    deals = data.get("deals") if isinstance(data, dict) else None
    if not isinstance(deals, list):
        raise UnreadableReply(f"unreadable AI reply: {(out or '').strip()[:80]!r}")
    return [d for d in deals if isinstance(d, dict)]


def extract_deals(name, url, text, city="Edmonton", region="Alberta"):
    call = _call_openai_compatible if os.environ.get("LLM_PROVIDER", "anthropic") != "anthropic" else _call_anthropic
    if call is _call_openai_compatible:
        _base_url()  # a plain http:// address is refused before anything is sent (or counted)
        # this kind of provider gets the one prompt as always: the cheaper-read switches are Anthropic's
        prompt = PROMPT.format(today=dt.date.today().isoformat(), name=name, url=url, text=text, city=city, region=region,
                               categories=", ".join(CATEGORIES))
    else:
        prompt = request_body(name, url, text, city=city, region=region)  # the whole request, not only its words
    global requests_made
    unreadable = None
    for attempt in range(3):
        try:
            requests_made += 1  # counted before sending: see requests_made above
            return parse_reply(call(prompt))
        except LLMError as e:
            status = getattr(e, "status", 0)
            if status in (429, 500, 502, 503, 529):
                time.sleep(10 * (attempt + 1))
                continue
            if not status and unreadable is None:  # unreadable reply: ask once more
                unreadable = e
                continue
            raise
    # Out of tries, and not with two unreadable replies (that is raised above). One unreadable reply and then
    # a busy AI says nothing about the page: it used to be filed as "this page confuses the AI" and paused
    # for days. A busy AI is tried again tomorrow.
    raise LLMError("AI busy: gave up after 3 tries")
