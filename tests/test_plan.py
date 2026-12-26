"""The run plan (pipeline/plan.py) and the health gate (pipeline/health.py --gate)."""
import itertools
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import health  # noqa: E402
import plan  # noqa: E402

WORKFLOW = (ROOT / ".github" / "workflows" / "daily.yml").read_text()


def legacy(event, schedule, task, restaurants_empty, age):
    """What daily.yml did before plan.py existed (cron strings in each step's if: + shell checks).
    Kept as the reference the new plan must match."""
    task = task if event == "workflow_dispatch" else ""
    discover = (schedule == "5 9 * * 0" or task in ("discover", "all")
                or (event == "schedule" and restaurants_empty))
    scrape = schedule in ("17 10 * * *", "47 11 * * *", "23 13 * * *", "5 9 * * 0") or task in ("scrape", "all")
    if scrape and schedule in ("47 11 * * *", "23 13 * * *") and age is not None and int(age) < 12:
        scrape = False
    notify = schedule == "15 22 * * *" or task in ("notify", "all")  # was "45 21": see tests/test_alerts_once.py
    return discover, scrape, notify


class MatchesTheOldWorkflow(unittest.TestCase):
    def test_every_combination(self):
        events = [("schedule", s, "") for s in plan.SCHEDULES] + [("workflow_dispatch", "", t) for t in plan.TASKS]
        for (event, schedule, task), empty, age in itertools.product(events, (False, True), (None, 0.2, 2.5, 11.9, 12.0, 30)):
            with self.subTest(event=event, schedule=schedule, task=task, empty=empty, age=age):
                p = plan.decide(event, schedule, task, restaurants_empty=empty, deals_age_hours=age)
                want = legacy(event, schedule, task, empty, age)
                if event == "workflow_dispatch" and task == "scrape" and empty:
                    # deliberate change: a manual "scrape" with no restaurants now finds them first
                    want = (True,) + want[1:]
                if schedule == "17 10 * * *" and age is not None and age < plan.DAILY_FRESH_HOURS:
                    # deliberate change: skip if the exact 4 am trigger (worker/cron) already refreshed
                    want = (want[0], False, want[2])
                if schedule == "5 9 * * 0" and age is not None and age < plan.DAILY_FRESH_HOURS:
                    # deliberate change: GitHub starts the weekly run hours after the 4 am read, so it only finds restaurants
                    want = (want[0], False, want[2])
                self.assertEqual((p.discover, p.scrape, p.notify), want)


class Guards(unittest.TestCase):
    def test_workflow_and_plan_list_the_same_schedules(self):
        in_yaml = set(re.findall(r'-\s*cron:\s*"([^"]+)"', WORKFLOW))
        self.assertEqual(in_yaml, set(plan.SCHEDULES), "edit both daily.yml and SCHEDULES in pipeline/plan.py")

    def test_no_empty_headings_in_any_workflow(self):
        # GitHub rejects the whole file over an empty "env:", "with:", "steps:" or "jobs:" and the robot stops.
        # (Empty triggers such as "pull_request:" are allowed, so only these are checked.)
        for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
            lines = [l for l in wf.read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
            for here, nxt in zip(lines, lines[1:] + [""]):
                if re.fullmatch(r"\s*(env|with|steps|jobs):\s*(#.*)?", here):
                    indent = len(here) - len(here.lstrip())
                    self.assertGreater(len(nxt) - len(nxt.lstrip()), indent, f"{wf.name}: empty '{here.strip()}'")

    def test_unknown_schedule_is_an_error_not_a_silent_skip(self):
        with self.assertRaises(ValueError):
            plan.decide("schedule", "0 4 * * *")

    def test_typo_in_manual_task_is_an_error(self):
        with self.assertRaises(ValueError):
            plan.decide("workflow_dispatch", task="scrap")

    def test_steps_use_the_plan_not_cron_strings(self):
        for line in WORKFLOW.splitlines():
            if line.strip().startswith("if:"):
                self.assertNotIn("github.event.schedule", line)

    def test_daily_run_skips_right_after_the_4am_trigger(self):
        self.assertFalse(plan.decide("schedule", "17 10 * * *", deals_age_hours=0.2).scrape)
        self.assertTrue(plan.decide("schedule", "17 10 * * *", deals_age_hours=24).scrape)

    def test_daily_run_still_skips_when_github_starts_it_hours_late(self):
        # 19 Dec 2026: the 4 am trigger refreshed at 10:00 UTC, GitHub started its 4:17 schedule at 15:27 UTC
        # and every site was read a second time.
        for late in (3.5, 5.5, 8, 11.9):
            self.assertFalse(plan.decide("schedule", "17 10 * * *", deals_age_hours=late).scrape, late)
        # without the 4 am trigger, yesterday's refresh is the newest: the daily run still does its job
        for yesterday in (16, 18.3, 24, 30):
            self.assertTrue(plan.decide("schedule", "17 10 * * *", deals_age_hours=yesterday).scrape, yesterday)

    def test_weekly_run_does_not_read_every_site_again_after_the_4am_read(self):
        # Sun 20 Dec 2026: the 4 am trigger refreshed at 10:00 UTC, GitHub started the weekly schedule at 15:12 UTC
        # and every site was read a second time the same morning.
        p = plan.decide("schedule", "5 9 * * 0", deals_age_hours=5)
        self.assertEqual((p.discover, p.scrape, p.notify), (True, False, False))
        # old deals, or a city with no deals file yet: the weekly run still reads
        for age in (24, None):
            p = plan.decide("schedule", "5 9 * * 0", deals_age_hours=age)
            self.assertEqual((p.discover, p.scrape, p.notify), (True, True, False), age)

    def test_a_schedule_github_starts_the_next_night_does_not_read_every_site_again(self):
        # 16 Dec 2026: GitHub started the 15 Dec 4:17 am schedule at 04:44 UTC, 18.5 h late. The 4 am trigger had
        # refreshed that morning, so the deals were made since the last 10:00 UTC: nothing to do.
        for cron in ("17 10 * * *", "47 11 * * *", "23 13 * * *", "5 9 * * 0"):
            self.assertFalse(plan.decide("schedule", cron, deals_age_hours=18.6, hours_since_4am=18.7).scrape, cron)
            # deals from before the last 4 am (the trigger missed it) are still refreshed, however late the run
            self.assertTrue(plan.decide("schedule", cron, deals_age_hours=22, hours_since_4am=17).scrape, cron)
            # a run on time with deals that old: yesterday's refresh is the newest, so it reads
            self.assertTrue(plan.decide("schedule", cron, deals_age_hours=18.6, hours_since_4am=0.3).scrape, cron)

    def test_the_plan_works_out_the_hours_since_4am_from_the_clock(self):
        import datetime as dt
        import json
        import tempfile
        from unittest import mock
        import cities
        now = dt.datetime(2026, 12, 16, 4, 44, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = cities.get("edmonton")
            city = cities.City(**{**base.__dict__, "id": "_t", "data_dir": tmp})
            city.deals.parent.mkdir(parents=True, exist_ok=True)
            city.deals.write_text(json.dumps({"generated_at": "2026-12-15T10:07:00+00:00"}))
            city.restaurants.write_text(json.dumps([{"name": "x"}]))
            out = Path(tmp) / "out"

            class Clock(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    return now.astimezone(tz) if tz else now
            with mock.patch.object(plan.cities, "all_cities", lambda: [city]), \
                    mock.patch.object(plan.dt, "datetime", Clock), \
                    mock.patch.dict(plan.os.environ, {"GITHUB_OUTPUT": str(out)}), \
                    mock.patch("builtins.print"):
                self.assertEqual(plan.main(["--event", "schedule", "--schedule", "17 10 * * *"], now=now), 0)
            self.assertIn("scrape=false\n", out.read_text())

    def test_4am_trigger_is_a_manual_scrape(self):
        p = plan.decide("workflow_dispatch", task="scrape", deals_age_hours=24)
        self.assertEqual((p.discover, p.scrape, p.notify), (False, True, False))

    def test_backup_runs_when_deals_file_is_missing(self):
        self.assertTrue(plan.decide("schedule", "47 11 * * *", deals_age_hours=None).scrape)


class HealthGate(unittest.TestCase):
    TODAY = {"2026-11-09"}

    def test_healthy(self):
        self.assertIsNone(health.gate({"date": "2026-11-09", "ai_stopped": None}, self.TODAY))

    def test_bad_key_says_how_to_fix_it(self):
        msg = health.gate({"date": "2026-11-09", "ai_stopped": "HTTP 401 authentication_error: invalid x-api-key"}, self.TODAY)
        self.assertIn("LLM_API_KEY", msg)

    def test_out_of_credit(self):
        msg = health.gate({"date": "2026-11-09", "ai_stopped": "HTTP 400 invalid_request_error: credit balance too low"}, self.TODAY)
        self.assertIn("credit", msg)

    def test_refresh_that_never_finished(self):
        self.assertIn("didn't finish", health.gate({"date": "2026-11-08"}, self.TODAY))

    def test_paused_sites_are_not_a_broken_robot(self):
        """deferred_ai_backoff (a page the AI couldn't read, paused for a few days) never turns the run red."""
        report = {"date": "2026-11-09", "ai_stopped": None, "outcome_counts": {"extracted": 3, "deferred_ai_backoff": 2}}
        self.assertIsNone(health.gate(report, self.TODAY))

    def test_summary_lists_paused_and_unknown_outcomes(self):
        import json
        import shutil
        import tempfile
        import cities
        tmp = Path(tempfile.mkdtemp())
        try:
            base = cities.get("edmonton")
            city = cities.City(**{**base.__dict__, "id": "_t", "data_dir": str(tmp)})
            city.report.parent.mkdir(parents=True, exist_ok=True)
            city.report.write_text(json.dumps({"date": "2026-11-09", "status_counts": {"ok": 4}, "sites": {},
                                               "outcome_counts": {"extracted": 1, "deferred_ai_backoff": 2, "deferred_nothing_new": 5, "someday_new": 1}}))
            text = "\n".join(health.summary(city))
        finally:
            shutil.rmtree(tmp)
        self.assertIn("Paused after an unreadable AI reply", text)
        self.assertIn("Read every 1 to 4 weeks, not daily", text)
        self.assertNotIn("deferred_nothing_new", text)  # it has its own line: not listed under "Other"
        self.assertIn("1 someday_new", text)


if __name__ == "__main__":
    unittest.main()
