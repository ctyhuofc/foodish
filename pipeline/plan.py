"""Which jobs does this GitHub Actions run do? One place that decides, instead of cron strings
copied into every step's `if:`.

The workflow (.github/workflows/daily.yml) runs this first and then each step just reads
`steps.plan.outputs.<job>`. To change a schedule, edit `on.schedule` in daily.yml AND the
SCHEDULES table below; tests/test_plan.py fails if the two disagree.

Try it locally:
    python pipeline/plan.py --event schedule --schedule "47 11 * * *"
    python pipeline/plan.py --event workflow_dispatch --task notify

Jobs:  discover (find restaurants on OpenStreetMap)  ·  scrape (read websites, publish deals)
       notify (send daily push alerts)
The decision is made per city (cities.json), from that city's own files: a new city with no
restaurant list gets discovered first, and a backup run only refreshes cities whose deals are old.
Alerts go to every city's subscribers in one send, so there is one note for all of them
(cities.ALERTS_SENT, written by notify.py): the backup alert run reads it and sends only if the
exact 3:45 pm trigger didn't.
Outputs: discover / scrape / notify (true|false) and discover_cities / scrape_cities (city ids).
The search pages and the health check run on every run (they only read each city's deals.json).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import cities

ROOT = Path(__file__).resolve().parent.parent

# GitHub cron (UTC) -> what that schedule is for. Edmonton is UTC-6 year-round since Nov 2026.
DAILY, BACKUP, NOTIFY, WEEKLY = "daily", "backup", "notify", "weekly"
SCHEDULES = {
    "17 10 * * *": DAILY,    # 4:17 am Edmonton: refresh deals
    "47 11 * * *": BACKUP,   # 5:47 am: refresh only if the 4 am run didn't happen (GitHub can drop or delay runs)
    "23 13 * * *": BACKUP,   # 7:23 am: same rule
    "15 22 * * *": NOTIFY,   # 4:15 pm: send daily alerts, only if the exact 3:45 pm trigger (worker/cron) didn't
    "5 9 * * 0": WEEKLY,     # Sunday 3:05 am: re-discover restaurants; refresh deals only if the 4 am run hasn't
}
# Times daily.yml used to list. GitHub can start a run hours after its time, so one queued for an old
# time may still turn up after the change: it does nothing, instead of failing as "unknown".
RETIRED = {"45 21 * * *"}  # the alerts backup until Dec 2026, the same minute as the exact trigger
TASKS = ("all", "discover", "scrape", "notify", "pages")  # manual "Run workflow" choices
BACKUP_FRESH_HOURS = 12  # a backup run skips the refresh if deals are newer than this (or made since the last 4 am: see below)
# The 4:17 run skips if the exact 4 am trigger (worker/cron) already refreshed. GitHub starts its own schedules
# hours late (the 4:17 one around 9:30 am in Dec 2026), so this has to cover a long wait: at 3 hours every
# site was read twice a day, and changed sites were sent to the AI twice.
DAILY_FRESH_HOURS = 12
# 12 hours is not always enough: GitHub has started the 4:17 schedule the next night (04:44 UTC on 16 Dec 2026,
# 18.5 h late), a few hours before the next 4 am read. So deals made since the most recent 4:00 am (10:00 UTC)
# also count as refreshed, for the morning, backup and weekly schedules alike. The 12 hours stay as they are:
# when the 4 am trigger isn't working, yesterday's 16-hour-old refresh must still be redone by a run on time.
# The 4:15 pm alert run is a backup for the exact 3:45 pm trigger, and GitHub starts it hours late too.
# Until Dec 2026 it sent a second alert every day: at 6-8 pm on good days, and between midnight and 6 am
# Edmonton time on 10 days out of 30 (22 Nov - 21 Dec).
ALERTS_FRESH_HOURS = 12  # it skips if alerts already went out in the last 12 hours
ALERTS_LATE_HOURS = 3.5  # and if GitHub starts it more than this late: after 7:45 pm Edmonton, 9:45 pm Toronto in summer


@dataclass(frozen=True)
class Plan:
    discover: bool
    scrape: bool
    notify: bool
    why: str


def decide(event: str, schedule: str = "", task: str = "", *, restaurants_empty: bool = False,
           deals_age_hours: float | None = None, alerts_age_hours: float | None = None,
           hours_late: float | None = None, hours_since_4am: float | None = None) -> Plan:
    """Pure decision table. `deals_age_hours` = hours since data/deals.json was generated,
    `alerts_age_hours` = hours since the daily alerts last went out, `hours_late` = how long after its
    own time GitHub started this schedule, `hours_since_4am` = hours since the most recent 10:00 UTC,
    when the exact 4 am trigger reads the websites (each None if unknown)."""
    if event == "schedule":
        role = SCHEDULES.get(schedule)
        if role is None and schedule in RETIRED:
            return Plan(False, False, False, "a schedule Foodish no longer uses: nothing to do")
        if role is None:
            raise ValueError(f"Unknown schedule {schedule!r}: add it to SCHEDULES in pipeline/plan.py")
        # "The day's read is done": deals newer than 12 h, or made since the last 4:00 am (10:00 UTC).
        window = max(BACKUP_FRESH_HOURS if role == BACKUP else DAILY_FRESH_HOURS, hours_since_4am or 0)
        fresh = deals_age_hours is not None and deals_age_hours < window
        if role == WEEKLY:
            # GitHub starts this hours after the exact 4 am trigger (9 am to 7 pm in Dec 2026), and it used to read
            # every site a second time each Sunday. Newly found restaurants are read at the next 4 am run.
            if fresh:
                return Plan(True, False, False,
                            f"weekly: find restaurants (deals already refreshed {deals_age_hours:.1f} h ago)")
            return Plan(True, True, False, "weekly: find restaurants, then refresh deals")
        if role == NOTIFY:
            if alerts_age_hours is not None and 0 <= alerts_age_hours < ALERTS_FRESH_HOURS:
                return Plan(restaurants_empty, False, False,
                            f"alerts backup: today's alerts already went out {alerts_age_hours:.1f} h ago")
            if hours_late is not None and hours_late > ALERTS_LATE_HOURS:
                return Plan(restaurants_empty, False, False,
                            f"alerts backup: GitHub started this {hours_late:.1f} h late, too late in the day to send")
            return Plan(restaurants_empty, False, True, "alerts backup: the 3:45 pm trigger hadn't sent them")
        if role == BACKUP and fresh:
            return Plan(restaurants_empty, False, False,
                        f"backup: deals refreshed {int(deals_age_hours)} h ago, nothing to do")
        if role == DAILY and fresh:
            return Plan(restaurants_empty, False, False,
                        f"morning: the 4 am trigger already refreshed deals {deals_age_hours:.1f} h ago")
        return Plan(restaurants_empty, True, False, "backup: the morning refresh hadn't run" if role == BACKUP else "morning: refresh deals")

    if event != "workflow_dispatch":
        # Only a schedule or a run started by hand (or by the exact-time trigger) is planned. Anything else
        # used to count as a manual "all": a push trigger added one day would have re-read every website
        # and sent alerts on every change to the code.
        raise ValueError(f"Unknown event {event!r}: pipeline/plan.py plans 'schedule' and 'workflow_dispatch' runs only")
    task = (task or "all").strip().lower()
    if task not in TASKS:
        raise ValueError(f"Unknown task {task!r}: choose one of {', '.join(TASKS)}")
    scrape = task in ("all", "scrape")
    discover = task in ("all", "discover") or (restaurants_empty and scrape)
    return Plan(discover, scrape, task in ("all", "notify"), f"manual run: {task}")


def _facts(city: cities.City) -> dict:
    facts = {"restaurants_empty": True, "deals_age_hours": None}
    try:
        facts["restaurants_empty"] = not json.loads(city.restaurants.read_text())
    except (OSError, ValueError, TypeError):
        pass
    try:
        g = dt.datetime.fromisoformat(json.loads(city.deals.read_text())["generated_at"])
        facts["deals_age_hours"] = (dt.datetime.now(dt.timezone.utc) - g).total_seconds() / 3600
    except (OSError, ValueError, KeyError, TypeError):
        pass  # no file, or one whose date can't be read (not text, no time zone): age unknown, so it is refreshed
    return facts


def hours_late(schedule: str, now: dt.datetime) -> float | None:
    """How long after its own time of day (UTC) this schedule is starting, in hours: 0 to 24.
    None for a schedule without one fixed time ("*/15 * * * *")."""
    minute, hour = (schedule.split() + ["", ""])[:2]
    if not (minute.isdigit() and hour.isdigit()):
        return None
    now = now.astimezone(dt.timezone.utc)
    return ((now.hour - int(hour)) * 60 + now.minute - int(minute)) % (24 * 60) / 60


def _alert_facts(schedule: str, now: dt.datetime) -> dict:
    facts = {"alerts_age_hours": None, "hours_late": hours_late(schedule, now)}
    try:
        sent = dt.datetime.fromisoformat(json.loads(cities.ALERTS_SENT.read_text())["sent_at"])
        facts["alerts_age_hours"] = (now - sent).total_seconds() / 3600
    except (OSError, ValueError, KeyError, TypeError):
        pass  # no note, or one that can't be read: the backup sends
    return facts


def main(argv=None, now: dt.datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--event", default=os.environ.get("PLAN_EVENT", "workflow_dispatch"))
    ap.add_argument("--schedule", default=os.environ.get("PLAN_SCHEDULE", ""))
    ap.add_argument("--task", default=os.environ.get("PLAN_TASK", ""))
    args = ap.parse_args(argv)
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        alerts = _alert_facts(args.schedule, now)
        since_4am = hours_late("0 10 * * *", now)  # the exact 4 am trigger (worker/cron) fires at 10:00 UTC
        plans = {c.id: decide(args.event, args.schedule, args.task, **_facts(c), **alerts, hours_since_4am=since_4am)
                 for c in cities.all_cities()}
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    for cid, p in plans.items():
        print(f"Plan for {cid}: {p.why} -> discover={str(p.discover).lower()}, scrape={str(p.scrape).lower()}, notify={str(p.notify).lower()}")
    discover = [cid for cid, p in plans.items() if p.discover]
    scrape = [cid for cid, p in plans.items() if p.scrape]
    out = {
        "discover": str(bool(discover)).lower(), "scrape": str(bool(scrape)).lower(),
        "notify": str(any(p.notify for p in plans.values())).lower(),
        "discover_cities": " ".join(discover), "scrape_cities": " ".join(scrape),
        "why": "; ".join(f"{cid}: {p.why}" for cid, p in plans.items()),
    }
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in out.items())
    return 0


if __name__ == "__main__":
    sys.exit(main())
