"""What happens to one restaurant website on a daily run: the per-site lifecycle, in one place.

scrape.py reads every site, then asks `next_step()` what to do with it. The answer names the
outcome (written to data/cache/report.json as "outcome", and summed up by health.py) and the
action to take on the site's saved deals. No network, no files: easy to test (tests/test_site_state.py).

Outcomes                what it means                                         saved deals
  unchanged             same page text as last time, same AI instructions      reused, no AI call
  extracted             new or changed text; the AI read it                     replaced
  no_deals              readable, but nothing that looks like a deal            cleared
  blocked               its robots.txt blocks FoodishBot, or the restaurant     cleared, fingerprint forgotten
                        asked to be removed (data/removed.json)
  unreachable           couldn't load the site today                            kept (up to STALE_DAYS)
  gone                  unreachable for more than STALE_DAYS                    cleared, fingerprint forgotten
                                                                                (so it is read afresh if it returns)
  deferred_budget       changed, but today's/this month's AI limit is used up   kept; retried tomorrow
  ai_error              the AI call failed for this site                        kept; retried tomorrow
  deferred_ai_stopped   the AI kept failing the same way, so the run stopped    kept; retried tomorrow
                        calling it for the remaining sites
  deferred_ai_backoff   the AI couldn't make sense of this same text before,    kept; retried after a pause
                        so it isn't asked again until the pause is over         (or at once if the text changes)
  deferred_nothing_new  the text changed again, but the last few AI reads of    kept; read again once a week
                        this site found no deal it hadn't had before            (with no deals: after 2, then 4 weeks)

"Retried tomorrow" works because the new text's fingerprint is only saved once the AI has read it.
A site whose text keeps getting an unreadable AI reply would be retried (and paid for) every day, forever;
`ai_failed()` notes it on the site's saved entry ("ai_fail") and `next_step()` waits BACKOFF_DAYS first.

Some pages look changed every day without saying anything new: a "Best sellers" list that is shown in a
different order on each visit, a date, a rotating banner. Each "change" used to cost an AI call, every day
(in Nov-Dec 2026 about 240 such sites used 40% of the AI budget, which ran out mid-month). `nothing_new()`
counts AI reads in a row that found no deal that is new at this site ("quiet" on the site's entry); after
QUIET_AFTER of them the site is read once every QUIET_DAYS instead, and a site with no deals at all less
and less often (QUIET_DAYS_MOST).

"New at this site" is `no_new_deals()`: a deal the AI hasn't given for this site before ("known" on the entry,
kept by `remember()`). Until Dec 2026 it meant "not the same list as the read before", and the AI's list is
rarely the same twice: a pizza place with a special for each day of the week has seven, the robot keeps six,
and the AI kept a different six on each read. Measured by replaying 4 to 16 Dec 2026 through this code: 36
sites were read by the AI on 10 or more of the 13 days, and 9 with this rule. A site whose answer gives the
same deal different dates on each read still counts as new every time, and is still read.

"Last seen on their site" (each deal's `verified_at`, which the app turns into "May be out of date" after
30 days) is the last day the robot KNEW what the site said: an outcome in SEEN_TODAY. A site that is only
waiting (its page changed and nobody has read it yet, or it couldn't be loaded) keeps its old date. Until
Dec 2026 the date moved on whenever the page merely loaded, so a deal the robot hadn't re-read for weeks
still looked fresh: 667 of 2,748 deals on 20 Dec, while the AI budget was used up.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass

UNCHANGED, EXTRACTED, NO_DEALS = "unchanged", "extracted", "no_deals"
UNREACHABLE, GONE, BLOCKED = "unreachable", "gone", "blocked"
DEFERRED_BUDGET, AI_ERROR, DEFERRED_AI_STOPPED = "deferred_budget", "ai_error", "deferred_ai_stopped"
DEFERRED_AI_BACKOFF = "deferred_ai_backoff"
DEFERRED_NOTHING_NEW = "deferred_nothing_new"
OUTCOMES = (UNCHANGED, EXTRACTED, NO_DEALS, UNREACHABLE, GONE, BLOCKED, DEFERRED_BUDGET, AI_ERROR, DEFERRED_AI_STOPPED,
            DEFERRED_AI_BACKOFF, DEFERRED_NOTHING_NEW)
RETRY_TOMORROW = (DEFERRED_BUDGET, AI_ERROR, DEFERRED_AI_STOPPED)
# Today the robot knows what the site says: the page is the one it read before, or the AI has just read it,
# or there is nothing deal-like on it. Every other outcome leaves the "last seen" date where it was.
SEEN_TODAY = (UNCHANGED, EXTRACTED, NO_DEALS)

# After an unreadable AI reply, wait this many days before asking about the same text again:
# 3 after the first failure, 14 once it has failed more than once in a row.
BACKOFF_DAYS = (3, 14)

# A site whose text keeps changing while its deals don't: after this many AI reads in a row that found no
# deal that is new at this site, it is read once every QUIET_DAYS instead of on every change.
QUIET_AFTER = 3
QUIET_DAYS = 7
# A site where the AI finds no deals at all waits twice as long after each further read with nothing new:
# 7, then 14, then this many days, and never more. (About 900 sites have prices and deal words on their pages
# and have never had a deal; read every 7 days for ever, they were about half of the AI reads still being
# made in a replay of 4 to 16 Dec 2026.) A site that has deals always waits QUIET_DAYS: longer, and its
# deals' "last seen" date would near the 30 days at which the app says "May be out of date".
QUIET_DAYS_MOST = 28
# How many different deals a site's entry remembers having had ("known"); the oldest are forgotten first.
KNOWN_MOST = 40

# Actions on the saved entry
KEEP, REUSE, CLEAR, CALL_AI = "keep", "reuse", "clear", "call_ai"

SAME_ERROR_LIMIT = 3  # stop calling the AI after this many identical errors in a row
ANY_ERROR_LIMIT = 10  # or this many errors in a row of any kind (a failed connection words itself differently each time)

# Whether a site could be read today ("status" in report.json, before the outcome above is decided).
# Other statuses are free-text errors ("error 404", "timeout", ...). These values are in old reports: don't change them.
READ_OK = "ok"
READ_REMOVED = "removed by request"        # listed in data/removed.json
READ_ROBOTS = "blocked by robots.txt"
READ_NEEDS_BROWSER = "needs a browser, and there was none today"  # a JavaScript-only page; unreachable today, deals kept
READ_EMPTY_PAGE = "its page came back nearly empty today"  # a "checking your browser" page at a site read in full before; unreachable today, deals kept
BLOCKED_READS = (READ_REMOVED, READ_ROBOTS)  # -> outcome BLOCKED, deals cleared at once


@dataclass(frozen=True)
class Step:
    outcome: str | None  # None while the AI call is still to be made (CALL_AI)
    action: str


def next_step(*, readable: bool, fingerprint: str | None, has_deal_words: bool, entry: dict,
              prompt_version: int, stale_before: str, budget_left: bool, ai_stopped: bool,
              blocked: bool = False, today: str = "") -> Step:
    """Decide what to do with one site. `stale_before` is the ISO date before which a site counts as gone.
    `blocked`: the site said no (robots.txt) or asked to be removed; its deals go at once, not after STALE_DAYS.
    `today` (ISO date) is only needed for the pause after an unreadable AI reply (see ai_failed)."""
    if blocked:
        return Step(BLOCKED, CLEAR)
    if not readable:
        if entry and entry.get("ok_at", "9999") < stale_before:
            return Step(GONE, CLEAR)
        return Step(UNREACHABLE, KEEP)
    if entry.get("hash") == fingerprint and entry.get("pv") == prompt_version:
        return Step(UNCHANGED, REUSE)
    if not has_deal_words:
        return Step(NO_DEALS, CLEAR)
    fail = entry.get("ai_fail") or {}
    if fail.get("hash") == fingerprint and fail.get("pv") == prompt_version and today and today < str(fail.get("until", "")):
        return Step(DEFERRED_AI_BACKOFF, KEEP)  # same text the AI couldn't read: wait until "until"
    quiet = entry.get("quiet") or {}
    if quiet.get("pv") == prompt_version and today and today < str(quiet.get("until", "")):
        return Step(DEFERRED_NOTHING_NEW, KEEP)  # changes every day, never anything new: wait until "until"
    if ai_stopped:
        return Step(DEFERRED_AI_STOPPED, KEEP)
    if not budget_left:
        return Step(DEFERRED_BUDGET, KEEP)
    return Step(None, CALL_AI)


def last_seen(entry: dict) -> str | None:
    """The date to publish as a deal's `verified_at`: when the robot last knew what this site said.
    ("ok_at", the last day the page loaded, is only for entries saved before "seen_at" existed.)"""
    return entry.get("seen_at") or entry.get("ok_at")


def ai_failed(previous: dict | None, fingerprint: str, prompt_version: int, today: str) -> dict:
    """The "ai_fail" note to save on a site's entry after an unreadable AI reply: which text (fingerprint and
    AI instructions), when, how many times in a row, and the first day to try again. Only for unreadable
    replies: an AI outage or a credit problem isn't this site's fault and is retried tomorrow as before."""
    count = (previous or {}).get("count", 0) + 1
    wait = BACKOFF_DAYS[0] if count == 1 else BACKOFF_DAYS[1]
    until = (dt.date.fromisoformat(today) + dt.timedelta(days=wait)).isoformat()
    return {"hash": fingerprint, "pv": prompt_version, "at": today, "count": count, "until": until}


def shapes(deals: list | None) -> list:
    """What each of a site's deals says, as text that can be compared: its days, hours, price and dates.
    Titles and descriptions are left out, because the AI words them a little differently on each read."""
    return [json.dumps([d.get("days"), d.get("start"), d.get("end"), d.get("price"), d.get("valid_from"),
                        d.get("valid_until")], sort_keys=True) for d in deals or [] if isinstance(d, dict)]


def known_deals(entry: dict, prompt_version: int) -> list:
    """The deals (shapes) the AI has given for this site under these AI instructions, oldest first."""
    known = entry.get("known") or {}
    return list(known.get("deals") or []) if known.get("pv") == prompt_version else []


def no_new_deals(entry: dict, found: list, prompt_version: int) -> bool:
    """True if the deals the AI has just found say nothing new for this site: each of them was in the read
    before (the entry's deals), or in an earlier read under the same AI instructions ("known" on the entry).
    The AI's list differs a little on almost every read (a different six of seven daily specials, two days
    put together as one deal), so "the same list as last time" was hardly ever true and such a site was
    read, and paid for, every day.
    Finding no deals where there were some is always a change: one bad answer mustn't start a pause that
    hides a restaurant. No deals where there were none is nothing new."""
    before, after = shapes(entry.get("deals")), shapes(found)
    if not after:
        return not before
    seen = set(before) | set(known_deals(entry, prompt_version))
    return all(shape in seen for shape in after)


def remember(entry: dict, found: list, prompt_version: int) -> dict:
    """The "known" note to save on a site's entry after the AI has read it: the different deals it has given
    for this site, the KNOWN_MOST most recent, latest last. Call it before the entry's deals are replaced:
    an entry saved before the note existed starts it from its saved deals and what was just found.
    Tied to the AI instructions, like "quiet": new instructions start it afresh. It is kept when something
    new is found (only the count in "quiet" starts again)."""
    saved = shapes(entry.get("deals")) if entry.get("pv") == prompt_version else []
    latest_first = dict.fromkeys(reversed(known_deals(entry, prompt_version) + saved + shapes(found)))
    return {"pv": prompt_version, "deals": list(latest_first)[:KNOWN_MOST][::-1]}


def nothing_new(previous: dict | None, same: bool, prompt_version: int, today: str, has_deals: bool = True) -> dict | None:
    """The "quiet" note to save on a site's entry after the AI has read it. `same`: the AI found no deal that
    is new at this site (no_new_deals). A read that found something new clears the note (None). After QUIET_AFTER
    reads in a row with nothing new the note gets "until": no AI read before that day, unless the AI
    instructions change. When the pause is over the site is read again; still nothing new, another pause.
    `has_deals`: the AI found deals this time. With none, each pause is twice the one before, up to
    QUIET_DAYS_MOST; with deals it is always QUIET_DAYS."""
    if not same:
        return None
    count = ((previous or {}).get("count", 0) if (previous or {}).get("pv") == prompt_version else 0) + 1
    note = {"pv": prompt_version, "count": count}
    if count >= QUIET_AFTER:
        wait = QUIET_DAYS if has_deals else min(QUIET_DAYS * 2 ** (count - QUIET_AFTER), QUIET_DAYS_MOST)
        note["until"] = (dt.date.fromisoformat(today) + dt.timedelta(days=wait)).isoformat()
    return note


def error_kind(message: str) -> str:
    """An AI error without the part that changes from site to site: "unreadable AI reply: 'Sorry, I…'"
    becomes "unreadable AI reply", so three of them in a row are seen as the same problem."""
    return re.sub(r"^(unreadable AI reply):.*", r"\1", str(message), flags=re.S)


class AIBreaker:
    """Stops AI calls for the rest of the run once the last SAME_ERROR_LIMIT AI calls in a row all failed
    the same way (e.g. "credit balance too low" three times): more calls would only fail the same way.
    "The same way" ignores the quoted reply in "unreadable AI reply: ..." (error_kind). A call that works
    starts the count again, so a few odd websites spread through a run can't stop the AI for everyone:
    only three different sites in a row (each already asked twice) getting unreadable replies can, and
    that means the AI itself is misbehaving.
    ANY_ERROR_LIMIT failures in a row stop it too, whatever they say: a connection that can't be made
    names a different internal address in every message, so those never looked "the same", every site
    was tried (and counted against the budget), and the run ended with a green tick."""

    def __init__(self, limit: int = SAME_ERROR_LIMIT, any_limit: int = ANY_ERROR_LIMIT):
        self.limit, self.any_limit, self.errors, self.stopped_with = limit, any_limit, [], None

    @property
    def stopped(self) -> bool:
        return self.stopped_with is not None

    def failure(self, message: str) -> None:
        self.errors.append(error_kind(message))
        tail = self.errors[-self.limit:]
        if (len(tail) == self.limit and len(set(tail)) == 1) or len(self.errors) >= self.any_limit:
            self.stopped_with = message  # the full message: health.py reads it for the fix to suggest

    def success(self) -> None:
        self.errors.clear()
