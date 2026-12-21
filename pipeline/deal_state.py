"""When is a deal "on"? The single rulebook, Python side.

Every part of Foodish that asks "does this deal count right now / today / on Friday?" calls this module,
and site/deal-state.js does the same in the browser. Both are checked against the same cases in
spec/deal-states.json, so they can't drift apart.

    from deal_state import deal_state, now_in
    deal_state(deal, now_in(city.timezone))   # -> "on_now", "later", "all_day", "ended", ...
    deal_state(deal, Moment("2026-11-13", 5)) # a future day with no time -> "scheduled" / "all_day" / "not_today"

States (also listed in spec/deal-states.json):
  expired      valid_until is before today (a late deal's last night still runs to its end after midnight)
  upcoming     valid_from is after today
  not_today    doesn't run on this day
  all_day      runs that day with no start/end time (never shown as "on now": opening hours unknown)
  later        runs today, starts later
  on_now       its window is open (including the after-midnight tail of yesterday's late deal)
  ended        ran earlier today and is over
  scheduled    runs on that day at a set time, when no time of day is given

How a deal's values are read is part of the rulebook too ("reading" and "values" in the spec): to_mins(),
days_of() and date_of() accept exactly the same text and numbers as the browser's toMins(), daysOf() and
dateOf(), and nothing here raises on an odd value. A hand-typed deal can't make alerts and the app disagree.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

EVERY_DAY = tuple(range(7))  # 0 = Sunday ... 6 = Saturday
MIDNIGHT = 24 * 60

EXPIRED, UPCOMING, NOT_TODAY = "expired", "upcoming", "not_today"
ALL_DAY, LATER, ON_NOW, ENDED, SCHEDULED = "all_day", "later", "on_now", "ended", "scheduled"
STATES = (EXPIRED, UPCOMING, NOT_TODAY, ALL_DAY, LATER, ON_NOW, ENDED, SCHEDULED)

# Plain digits 0-9 only, written out: Python's \d also takes digits from other scripts and the browser's doesn't.
_HHMM = re.compile(r"([01]?[0-9]|2[0-3]):([0-5][0-9])")
_DATE = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])(?![0-9])")
_YMD = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_BLANKS = " \t\n\r"  # the only characters trimmed from around a time or date (the same four in the browser)


@dataclass(frozen=True)
class Moment:
    """A wall-clock moment in the deal's own city. mins=None means 'that day, no particular time'."""
    date: str          # "YYYY-MM-DD"
    day: int           # 0 = Sunday ... 6 = Saturday
    mins: int | None = None


# Alberta and British Columbia both stopped changing their clocks in 2026. Many computers' and phones'
# time-zone data still expect the old November fall-back, which would put every "on now" an hour off,
# so from that moment we use each zone's fixed offset instead of trusting local tz data.
# Zones not listed here (e.g. America/Toronto, which still changes clocks) use normal tz data.
#   zone -> (the old fall-back moment in UTC, permanent offset in hours)
FIXED_OFFSETS = {
    "America/Edmonton": (dt.datetime(2026, 11, 1, 8, 0, tzinfo=dt.timezone.utc), -6),   # Alberta: UTC-6 all year
    "America/Vancouver": (dt.datetime(2026, 11, 1, 9, 0, tzinfo=dt.timezone.utc), -7),  # B.C.: UTC-7 all year
}
DEFAULT_ZONE = "America/Edmonton"


def local_time(zone: str = DEFAULT_ZONE, now: dt.datetime | None = None) -> dt.datetime:
    """The wall-clock time in a city's zone (e.g. "America/Vancouver")."""
    t = now or dt.datetime.now(dt.timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    fixed = FIXED_OFFSETS.get(zone)
    if fixed and t >= fixed[0]:
        return t.astimezone(dt.timezone(dt.timedelta(hours=fixed[1])))
    return t.astimezone(ZoneInfo(zone))


def now_in(zone: str = DEFAULT_ZONE, now: dt.datetime | None = None) -> Moment:
    """Right now in a city's zone, as a Moment for deal_state()."""
    t = local_time(zone, now)
    return Moment(t.date().isoformat(), (t.weekday() + 1) % 7, t.hour * 60 + t.minute)


# Edmonton shortcut (used by the clock tests)
def edmonton_now(now: dt.datetime | None = None) -> Moment:
    return now_in("America/Edmonton", now)


def moment_from_local(text: str) -> Moment:
    """'2026-11-11T17:40' or '2026-11-11' (the city's wall clock) -> Moment. Used by the test cases."""
    date, _, clock = text.partition("T")
    d = dt.date.fromisoformat(date)
    mins = None
    if clock:
        h, m = clock.split(":")[:2]
        mins = int(h) * 60 + int(m)
    return Moment(date, (d.weekday() + 1) % 7, mins)


def to_mins(hhmm) -> int | None:
    """"15:00" -> 900. Anything that isn't H:MM or HH:MM in plain digits is no time at all (None)."""
    if not isinstance(hhmm, str):
        return None
    m = _HHMM.fullmatch(hhmm.strip(_BLANKS))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def date_of(value) -> str | None:
    """The day in a valid_from / valid_until value, as "YYYY-MM-DD". A time written after it is left off
    ("2026-11-11T00:00" is the 11th). Anything else can't be read and counts as no date (None)."""
    if not isinstance(value, str):
        return None
    m = _DATE.match(value.strip(_BLANKS))
    return m.group(0) if m else None


def days_of(deal: dict) -> tuple[int, ...]:
    """The weekdays a deal runs on. Missing, null or an empty list: every day. A list: its whole numbers 0-6.
    A days value that can't be read (not a list, or a list with no usable day in it, like ["Wed"]) gives
    no days at all: the deal is shown on none, because guessing "every day" would advertise a Wednesday
    deal all week."""
    raw = deal.get("days") if isinstance(deal, dict) else ""
    if raw is None:
        return EVERY_DAY
    if not isinstance(raw, list):
        return ()
    if not raw:
        return EVERY_DAY
    # 3.0 is the same number as 3 in a JSON file; true and false are not day numbers
    return tuple(int(d) for d in raw if type(d) in (int, float) and d in EVERY_DAY)


def runs_on(deal: dict, day: int) -> bool:
    return day in days_of(deal)


def is_live(deal: dict, date: str) -> bool:
    """Inside its valid_from / valid_until dates (both inclusive). `date` is "YYYY-MM-DD"."""
    if not isinstance(deal, dict):
        return False
    if not isinstance(date, str):
        return True
    until, since = date_of(deal.get("valid_until")), date_of(deal.get("valid_from"))
    return not (until and until < date) and not (since and since > date)


def day_before(date: str) -> str:
    """The calendar day before "YYYY-MM-DD". Plain arithmetic, the same in the browser."""
    m = _YMD.fullmatch(date) if isinstance(date, str) else None
    if not m:
        return date
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if d > 1:
        return f"{y:04d}-{mo:02d}-{d - 1:02d}"
    y, mo = (y, mo - 1) if mo > 1 else (y - 1, 12)
    if y < 1:
        return date
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    last = 29 if mo == 2 and leap else (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[mo - 1 if 1 <= mo <= 12 else 0]
    return f"{y:04d}-{mo:02d}-{last:02d}"


# A deal with an end but no start ("lunch until 4 pm") starts this long before its end, but no later than
# 11:00 (and no earlier than midnight). We don't know opening hours; "from midnight" lit lunch deals at 6 am.
ASSUMED_LEAD = 4 * 60
LATEST_ASSUMED_START = 11 * 60


def start_of(deal: dict) -> int | None:
    """When the deal starts, in minutes after midnight: its start time, or the assumed start for an end-only deal."""
    if not isinstance(deal, dict):
        return None
    start, end = to_mins(deal.get("start")), to_mins(deal.get("end"))
    if start is None and end is not None:
        # an end of 00:00 with no start is "until midnight": the end of the day, not its first minute
        return max(0, min(LATEST_ASSUMED_START, (end or MIDNIGHT) - ASSUMED_LEAD))
    return start


def deal_state(deal: dict, at: Moment) -> str:
    if not isinstance(deal, dict):
        return NOT_TODAY  # not a deal at all (a stray null in the file): shown on no day
    days = days_of(deal)
    start, end = to_mins(deal.get("start")), to_mins(deal.get("end"))
    overnight = start is not None and end is not None and end <= start

    # After midnight, last night's late deal may still be running. That tail belongs to the night it
    # started on, so it is YESTERDAY's date that must be inside valid_from / valid_until: a 9 pm-2 am deal
    # valid until 31 Dec is still on at 1 am on 1 Jan, and one valid from the 16th is not on at 1 am on the 16th.
    if (at.mins is not None and overnight and at.mins < end and (at.day + 6) % 7 in days
            and is_live(deal, day_before(at.date))):
        return ON_NOW
    until, since = date_of(deal.get("valid_until")), date_of(deal.get("valid_from"))
    if until and until < at.date:
        return EXPIRED
    if since and since > at.date:
        return UPCOMING

    if at.mins is None:
        if at.day not in days:
            return NOT_TODAY
        return ALL_DAY if start is None and end is None else SCHEDULED
    if at.day not in days:
        return NOT_TODAY
    if start is None and end is None:
        return ALL_DAY
    window_start = start_of(deal) or 0
    window_end = MIDNIGHT if overnight or not end else end  # no end, or an end of 00:00: until midnight
    if at.mins < window_start:
        return LATER
    if at.mins < window_end:
        return ON_NOW
    return ENDED
