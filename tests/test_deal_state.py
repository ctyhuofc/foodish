"""Python side of the shared deal-timing rules: must pass every case in spec/deal-states.json,
read every value there the same way, and give the browser's answer for any input at all."""
import datetime as dt
import json
import os
import random
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import deal_state as ds  # noqa: E402

SPEC = json.loads((ROOT / "spec" / "deal-states.json").read_text())


class SharedCases(unittest.TestCase):
    def test_every_spec_case(self):
        for case in SPEC["cases"]:
            with self.subTest(case["name"]):
                got = ds.deal_state(case["deal"], ds.moment_from_local(case["at"]))
                self.assertEqual(got, case["expect"])

    def test_spec_lists_exactly_the_states_the_code_returns(self):
        self.assertEqual(set(SPEC["states"]), set(ds.STATES))
        self.assertEqual({c["expect"] for c in SPEC["cases"]}, set(ds.STATES), "every state needs at least one case")


READERS = {"time": ds.to_mins, "date": ds.date_of, "days": lambda v: list(ds.days_of({"days": v})),
           "start": ds.start_of, "day before": ds.day_before}


class SharedValues(unittest.TestCase):
    """How a deal's values are read ("reading" and "values" in the spec): the same list the browser side runs."""

    def test_every_spec_value(self):
        for v in SPEC["values"]:
            with self.subTest(read=v["read"], value=v["value"]):
                got = READERS[v["read"]](v["value"])
                self.assertEqual(got, v["as"])
                self.assertEqual(json.dumps(got), json.dumps(v["as"]))  # 3, not 3.0 or True

    def test_every_kind_of_value_has_examples(self):
        self.assertEqual({v["read"] for v in SPEC["values"]}, set(READERS))
        self.assertEqual(set(SPEC["reading"]), {"about", "time", "date", "days", "deal"})

    def test_a_deal_with_no_days_at_all_runs_every_day(self):
        self.assertEqual(ds.days_of({}), ds.EVERY_DAY)
        self.assertTrue(all(ds.runs_on({}, d) for d in range(7)))

    def test_unreadable_days_run_on_no_day(self):
        for days in ("Wed", 3, ["Wed"], [True], {}, ""):
            self.assertEqual([d for d in range(7) if ds.runs_on({"days": days}, d)], [], days)

    def test_inside_its_dates(self):
        deal = {"valid_from": "2026-11-11T09:00", "valid_until": "2026-11-13 23:00"}
        self.assertEqual([ds.is_live(deal, f"2026-11-{d}") for d in (10, 11, 12, 13, 14)], [False, True, True, True, False])
        self.assertTrue(ds.is_live({"valid_until": 20261110, "valid_from": ["2099-01-01"]}, "2026-11-11"))  # unreadable: ignored
        self.assertFalse(ds.is_live(None, "2026-11-11"))


class NothingBreaksTheRules(unittest.TestCase):
    """Whatever is in a deal, there is an answer and no exception: one odd record can't stop the alerts."""
    ODD = [None, True, False, 0, 3, -1, 3.0, 3.5, 1e30, "", " ", "Wed", "3", "15:00", "\ufeff15:00", "2026-11-11", "2026-11-11T00:00",
           [], [3], ["Wed"], [None], [[3]], [True], {}, {"0": 3}, 20261111]

    def test_every_odd_value_in_every_field(self):
        moments = [ds.moment_from_local(t) for t in ("2026-11-11T16:00", "2026-11-12T01:00", "2026-11-11")]
        base = {"days": [3], "start": "21:00", "end": "02:00"}
        for field in ("days", "start", "end", "valid_from", "valid_until"):
            for odd in self.ODD:
                deal = {**base, field: odd}
                for at in moments:
                    with self.subTest(field=field, odd=odd, at=at):
                        self.assertIn(ds.deal_state(deal, at), ds.STATES)
                        ds.start_of(deal), ds.days_of(deal), ds.runs_on(deal, at.day), ds.is_live(deal, at.date)

    def test_things_that_arent_deals(self):
        at = ds.moment_from_local("2026-11-11T16:00")
        for junk in (None, 0, 7, True, "deal", [], [{}], 3.5):
            self.assertEqual(ds.deal_state(junk, at), ds.NOT_TODAY, junk)
            self.assertEqual((ds.days_of(junk), ds.start_of(junk), ds.is_live(junk, at.date), ds.runs_on(junk, 3)), ((), None, False, False))


class PythonAndBrowserAgree(unittest.TestCase):
    """The same 20,000 deals, sensible and nonsense, through pipeline/deal_state.py and site/deal-state.js:
    every answer must match. (In Dec 2026 a fuzz run found 43,426 differences in 400,000 odd deals: text
    instead of a list of days, 3.0 for 3, true read as Monday, invisible characters around a time...)"""
    TIMES = ["00:00", "00:01", "02:00", "07:00", "11:00", "15:00", "18:00", "21:00", "23:59", "9:05", "7:5", "24:00", "15:00:00", "3pm", "", " 15:00",
             "15:00\n", "\t15:00", "15:00\u00a0", "\ufeff15:00", "15:00\u200b", "\x1c15:00", "15:00\x85", "15:00\x0b", "15:00\u2028",
             "1\u0665:00", "\uff11\uff15:\uff10\uff10", "15\uff1a00", None, None, 900, 15.5, True, [], ["15:00"], {}]
    DAYS = [None, [], [3], [2], [3, 4], [0, 1, 2, 3, 4, 5, 6], [6, 0, 6], [3.0], [1.0, 2.0], [-0.0], [3, "4"], [7], [-1], [3.5], [True], [False],
            [None], ["Wed"], ["3"], [[3]], [1e20], "Wed", "3", "", 3, 0, 3.0, True, False, {}, {"0": 3}]

    def cases(self):
        r = random.Random(20261221)
        out = []
        for i in range(20000):
            day = dt.date(2026, 12, 31) + dt.timedelta(days=r.randrange(-3, 4)) if r.random() < .5 else dt.date(2026, 1, 1) + dt.timedelta(days=r.randrange(1100))

            def date():
                d = (day + dt.timedelta(days=r.randrange(-2, 3))).isoformat()
                return r.choice([d, d, d, d, d + "T00:00", d + " 23:59", d + "Z", " " + d, d + "\ufeff", d[:8] + d[9:], d + "0", d.replace("-", "/"),
                                 d[:5] + "13" + d[7:], "tomorrow", "", None, 20261231, True, [], {}])
            deal = {}
            for key, make in (("days", lambda: r.choice(self.DAYS)), ("start", lambda: r.choice(self.TIMES)), ("end", lambda: r.choice(self.TIMES)),
                              ("valid_from", date), ("valid_until", date)):
                if r.random() < .75:
                    deal[key] = make()
            if r.random() < .01:
                deal = r.choice([None, 0, True, "x", [], [deal]])
            mins = None if r.random() < .1 else r.choice([0, 1, 29, 30, 119, 120, 659, 660, 1259, 1260, 1439, r.randrange(1440)])
            out.append({"deal": deal, "at": {"date": day.isoformat(), "day": (day.weekday() + 1) % 7, "mins": mins}})
        return out

    NODE = """
      const ds = require(process.argv[1]);
      const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
      console.log(JSON.stringify(cases.map(({ deal, at }) => [ds.dealState(deal, at), ds.startOf(deal), ds.daysOf(deal), ds.runsOn(deal, at.day), ds.isLive(deal, at.date)])));
    """

    def test_same_answers_for_20000_deals(self):
        node = shutil.which("node")
        if not node:
            if os.environ.get("CI"):
                self.fail("node is needed to compare the browser rules with the Python ones")
            self.skipTest("node isn't installed")
        cases = self.cases()
        run = subprocess.run([node, "-e", self.NODE, str(ROOT / "site" / "deal-state.js")], input=json.dumps(cases),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])  # the browser side threw on some deal
        browser = json.loads(run.stdout)
        self.assertEqual(len(browser), len(cases))
        states = set()
        for case, theirs in zip(cases, browser):
            deal, at = case["deal"], ds.Moment(**case["at"])
            ours = [ds.deal_state(deal, at), ds.start_of(deal), list(ds.days_of(deal)), ds.runs_on(deal, at.day), ds.is_live(deal, at.date)]
            if ours != theirs:
                self.fail(f"Python and the browser disagree on {json.dumps(case)}: Python {ours}, browser {theirs}")
            states.add(ours[0])
        self.assertEqual(states, set(ds.STATES), "the sample should reach every state")


class EdmontonClock(unittest.TestCase):
    """Alberta stays on UTC-6 year-round from 1 Nov 2026; these must not depend on the machine's tz data."""

    def test_november_evening_is_utc_minus_6(self):
        m = ds.edmonton_now(dt.datetime(2026, 11, 11, 23, 30, tzinfo=dt.timezone.utc))
        self.assertEqual((m.date, m.day, m.mins), ("2026-11-11", 3, 17 * 60 + 30))

    def test_utc_early_morning_is_still_yesterday_in_edmonton(self):
        m = ds.edmonton_now(dt.datetime(2026, 11, 12, 3, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((m.date, m.day, m.mins), ("2026-11-11", 3, 21 * 60))

    def test_midnight_reads_as_zero(self):
        self.assertEqual(ds.edmonton_now(dt.datetime(2026, 11, 12, 6, 0, tzinfo=dt.timezone.utc)).mins, 0)

    def test_january_2027_stays_utc_minus_6(self):
        m = ds.edmonton_now(dt.datetime(2027, 1, 15, 18, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((m.date, m.mins), ("2027-01-15", 12 * 60))

    def test_summer_time(self):
        m = ds.edmonton_now(dt.datetime(2026, 7, 1, 18, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((m.date, m.mins), ("2026-07-01", 12 * 60))

    def test_old_winters_were_utc_minus_7(self):
        m = ds.edmonton_now(dt.datetime(2026, 1, 15, 19, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((m.date, m.mins), ("2026-01-15", 12 * 60))


if __name__ == "__main__":
    unittest.main()
