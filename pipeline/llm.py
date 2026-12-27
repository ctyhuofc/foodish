"""Turns a restaurant's website text into structured deals using a small, cheap AI model.

Pick a provider with environment variables:
  LLM_PROVIDER=anthropic (default)  LLM_API_KEY=...  LLM_MODEL=claude-haiku-5-5
  LLM_PROVIDER=openai-compatible    LLM_API_KEY=...  LLM_MODEL=<model>  LLM_BASE_URL=https://api.x.ai/v1   (xAI / Grok API, OpenAI, etc.)

Three switches make a read cheaper (anthropic only; each does nothing when it is not set: see switches()):
  LLM_EFFORT=low|medium|high   how hard the model works on each read (it thinks less at "low")
  LLM_THINKING=off             the model answers without thinking first
  LLM_CACHE=1                  the fixed instructions are billed at the cache price after the first read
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
_SWITCHES = {"LLM_EFFORT": ("low", "medium", "high"), "LLM_THINKING": ("off",), "LLM_CACHE": ("1",)}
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
        # the restaurant follows in the message. A city's reads come one after another, so all but the first
        # find the instructions already there.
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
        headers={"x-api-key": os.environ["LLM_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json=body,
        timeout=90,
    )
    _check(r)
    reply = r.json()
    count_anthropic_reply(reply)
    return "".join(b.get("text", "") for b in reply["content"])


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
