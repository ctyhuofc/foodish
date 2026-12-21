"""Daily alerts go out once a day.

Two things can start them: the exact 3:45 pm trigger (worker/cron, a manual `notify` run) and GitHub's own
schedule, which is the backup. Until Dec 2026 both sent every day. GitHub starts its schedules hours late, so
the second alert arrived at 6-8 pm on good days and between midnight and 6 am Edmonton time on 10 days of 30.

Now notify.py notes when a send finished (data/alerts_sent.json), the workflow saves the note, and the backup
(pipeline/plan.py) sends only if there is no fresh note and it isn't too late in the day.
"""
import datetime as dt
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import plan  # noqa: E402

WORKFLOW = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
BACKUP = next(c for c, role in plan.SCHEDULES.items() if role == plan.NOTIFY)
UTC = dt.timezone.utc


def backup(**facts):
    return plan.decide("schedule", BACKUP, **facts)


class TheBackupAlertRun(unittest.TestCase):
    def test_sends_when_the_exact_trigger_didnt(self):
        for age in (None, 24.5, 27, 48, 400):   # no note at all, or the newest one is yesterday's or older
            self.assertTrue(backup(alerts_age_hours=age, hours_late=0.5).notify, age)

    def test_stays_quiet_when_alerts_already_went_out(self):
        # 20 Dec 2026: the exact trigger sent at 21:45 UTC and GitHub's own run sent again at 00:42 UTC
        for age in (0.0, 0.5, 2.2, 2.95, 4.1, 11.9):
            p = backup(alerts_age_hours=age, hours_late=min(age, 3))
            self.assertFalse(p.notify, age)
            self.assertIn("already went out", p.why)

    def test_never_sends_in_the_middle_of_the_night(self):
        # how late GitHub really started this schedule on its worst days, 1-16 Dec 2026: midnight to 3 pm Edmonton time
        for late in (3.6, 5.3, 8.4, 9.5, 11.5, 11.8, 12.2, 13.7, 17.9, 19.2, 23.4):
            for age in (None, 30, 48):  # even when the exact trigger missed the day
                p = backup(alerts_age_hours=age, hours_late=late)
                self.assertFalse(p.notify, (late, age))
                self.assertIn("too late", p.why)

    def test_a_little_late_is_fine(self):
        for late in (0, 0.1, 2.2, 3.1, plan.ALERTS_LATE_HOURS):
            self.assertTrue(backup(alerts_age_hours=None, hours_late=late).notify, late)

    def test_latest_send_is_still_evening_everywhere(self):
        minute, hour = map(int, BACKUP.split()[:2])
        latest_utc = hour + minute / 60 + plan.ALERTS_LATE_HOURS
        edmonton, toronto_summer = (latest_utc - 6) % 24, (latest_utc - 4) % 24
        self.assertLessEqual(edmonton, 20)          # 8 pm
        self.assertLessEqual(toronto_summer, 22)    # 10 pm, the latest clock Foodish covers
        self.assertGreater(toronto_summer, 12)      # and it didn't wrap past midnight

    def test_unknown_facts_mean_send(self):
        self.assertTrue(backup().notify)
        self.assertTrue(backup(alerts_age_hours=-3, hours_late=None).notify)  # a note from the future is no note

    def test_it_only_ever_decides_about_alerts(self):
        for age, late in ((None, 0), (1, 1), (None, 9)):
            p = backup(alerts_age_hours=age, hours_late=late)
            self.assertFalse(p.scrape)
            self.assertFalse(p.discover)
            self.assertTrue(backup(alerts_age_hours=age, hours_late=late, restaurants_empty=True).discover)

    def test_the_exact_trigger_and_manual_runs_always_send(self):
        """They do what they're asked: only GitHub's own schedule is a backup."""
        for task in ("notify", "all"):
            for age, late in ((None, None), (0.1, 0), (5, 9), (30, 23)):
                self.assertTrue(plan.decide("workflow_dispatch", task=task, alerts_age_hours=age, hours_late=late).notify)

    def test_the_other_schedules_ignore_the_alert_facts(self):
        for cron, role in plan.SCHEDULES.items():
            if role != plan.NOTIFY:
                a = plan.decide("schedule", cron, deals_age_hours=30)
                b = plan.decide("schedule", cron, deals_age_hours=30, alerts_age_hours=1, hours_late=9)
                self.assertEqual((a.discover, a.scrape, a.notify), (b.discover, b.scrape, b.notify), cron)
                self.assertFalse(b.notify)


class TheOldAlertTime(unittest.TestCase):
    def test_a_run_github_queued_for_it_does_nothing(self):
        """Not an error: it would turn a run red the day after the time changed."""
        for age, late in ((None, None), (30, 0.2), (None, 9)):
            p = plan.decide("schedule", "45 21 * * *", restaurants_empty=True, deals_age_hours=40,
                            alerts_age_hours=age, hours_late=late)
            self.assertEqual((p.discover, p.scrape, p.notify), (False, False, False))

    def test_retired_times_are_not_in_use(self):
        self.assertFalse(plan.RETIRED & set(plan.SCHEDULES))
        self.assertFalse(plan.RETIRED & set(re.findall(r'-\s*cron:\s*"([^"]+)"', WORKFLOW)))
        with self.assertRaises(ValueError):  # anything else unknown is still an error
            plan.decide("schedule", "0 4 * * *")


class HowLate(unittest.TestCase):
    def at(self, h, m, tz=UTC):
        return dt.datetime(2026, 12, 21, h, m, tzinfo=tz)

    def test_hours_since_the_schedules_own_time(self):
        self.assertEqual(plan.hours_late("15 22 * * *", self.at(22, 15)), 0)
        self.assertAlmostEqual(plan.hours_late("15 22 * * *", self.at(23, 59)), 1.7333, places=3)
        self.assertAlmostEqual(plan.hours_late("15 22 * * *", self.at(0, 42)), 2.45)     # past midnight UTC
        self.assertAlmostEqual(plan.hours_late("15 22 * * *", self.at(9, 36)), 11.35)    # 3:36 am Edmonton
        self.assertAlmostEqual(plan.hours_late("15 22 * * *", self.at(22, 14)), 23.9833, places=3)  # a day late, not early
        self.assertAlmostEqual(plan.hours_late("5 9 * * 0", self.at(9, 35)), 0.5)

    def test_any_clock_gives_the_same_answer(self):
        edmonton = dt.timezone(dt.timedelta(hours=-6))
        self.assertAlmostEqual(plan.hours_late("15 22 * * *", self.at(18, 42, edmonton)), 2.45)

    def test_a_schedule_without_one_time_of_day(self):
        for cron in ("*/15 * * * *", "0 */6 * * *", "", "nonsense"):
            self.assertIsNone(plan.hours_late(cron, self.at(12, 0)), cron)


class TheNote(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.note = self.tmp / "alerts_sent.json"
        p = mock.patch.object(plan.cities, "ALERTS_SENT", self.note)
        p.start()
        self.addCleanup(p.stop)
        self.now = dt.datetime(2026, 12, 22, 0, 42, tzinfo=UTC)

    def test_age_of_the_last_send(self):
        self.note.write_text(json.dumps({"about": "…", "sent_at": "2026-12-21T21:45:40+00:00"}))
        facts = plan._alert_facts(BACKUP, self.now)
        self.assertAlmostEqual(facts["alerts_age_hours"], 2.9389, places=3)
        self.assertAlmostEqual(facts["hours_late"], 2.45)

    def test_no_note_or_an_unreadable_one_means_unknown(self):
        self.assertIsNone(plan._alert_facts(BACKUP, self.now)["alerts_age_hours"])
        for junk in ("", "{", "[]", "null", "7", '{"sent_at": 7}', '{"sent_at": null}', '{"sent_at": "yesterday"}',
                     '{"sent": "2026-12-21T21:45:40+00:00"}', '{"sent_at": "2026-12-21T21:45:40"}'):  # last: no time zone
            self.note.write_text(junk)
            self.assertIsNone(plan._alert_facts(BACKUP, self.now)["alerts_age_hours"], junk)
            self.assertTrue(backup(**plan._alert_facts(BACKUP, self.now)).notify, junk)

    def run_plan(self, now, **env):
        out = self.tmp / "github_output"
        out.write_text("")
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out), **env}), \
                mock.patch("builtins.print"):
            self.assertEqual(plan.main([], now=now), 0)
        return dict(line.split("=", 1) for line in out.read_text().splitlines())

    def test_the_whole_plan_step(self):
        """plan.main() as the workflow runs it, on the real cities, at 00:42 UTC (6:42 pm Edmonton)."""
        schedule = {"PLAN_EVENT": "schedule", "PLAN_SCHEDULE": BACKUP, "PLAN_TASK": ""}
        self.assertEqual(self.run_plan(self.now, **schedule)["notify"], "true")          # nothing sent yet
        self.note.write_text(json.dumps({"sent_at": "2026-12-21T21:45:40+00:00"}))
        got = self.run_plan(self.now, **schedule)
        self.assertEqual(got["notify"], "false")
        self.assertEqual(got["scrape"], "false")
        self.assertIn("already went out 2.9 h ago", got["why"])
        # the exact trigger the next afternoon sends as usual
        trigger = {"PLAN_EVENT": "workflow_dispatch", "PLAN_SCHEDULE": "", "PLAN_TASK": "notify"}
        self.assertEqual(self.run_plan(dt.datetime(2026, 12, 22, 21, 45, 30, tzinfo=UTC), **trigger)["notify"], "true")
        # and with no note, a run GitHub starts at 3:36 am Edmonton time stays quiet
        self.note.unlink()
        got = self.run_plan(dt.datetime(2026, 12, 22, 9, 36, tzinfo=UTC), **schedule)
        self.assertEqual(got["notify"], "false")
        self.assertIn("too late in the day", got["why"])


class TheWorkflow(unittest.TestCase):
    def steps(self):
        """Each named step of daily.yml as (name, its text), in order."""
        parts = re.split(r"\n      - name: ", WORKFLOW)[1:]
        return [(p.split("\n", 1)[0].strip(), p) for p in parts]

    def test_the_backup_is_timed_after_the_exact_trigger(self):
        """Both used to be 21:45 UTC. If GitHub were ever on time, the backup could start first, find no note
        and send; then the exact trigger would send again."""
        js = (ROOT / "worker" / "cron" / "worker.js").read_text()
        exact = next(c for c, task in re.findall(r'"([\d*/ ,-]+)":\s*"(\w+)"', js) if task == "notify")
        minutes = lambda cron: int(cron.split()[1]) * 60 + int(cron.split()[0])  # noqa: E731
        self.assertGreaterEqual(minutes(BACKUP) - minutes(exact), 15)
        self.assertLessEqual(minutes(BACKUP) - minutes(exact), 60)

    def test_the_note_is_saved_right_after_a_send_that_worked(self):
        names = [n for n, _ in self.steps()]
        send = next(i for i, n in enumerate(names) if n == "Send daily alerts")
        name, text = self.steps()[send + 1]
        self.assertEqual(name, "Remember that today's alerts went out")
        self.assertRegex(self.steps()[send][1], r"\n\s+id: alerts\n")
        self.assertIn("steps.alerts.outcome == 'success'", text)
        self.assertIn("!cancelled()", text)
        self.assertIn('bash pipeline/save.sh "Daily alerts sent"', text)
        self.assertIn("TOKEN: ${{ github.token }}", text)

    def test_both_saves_use_the_one_script(self):
        self.assertEqual(len(re.findall(r"bash pipeline/save\.sh ", WORKFLOW)), 2)
        self.assertNotIn("git push", WORKFLOW)
        self.assertNotIn("x-access-token", WORKFLOW)
        self.assertIn('bash pipeline/save.sh "Daily deals update"', dict(self.steps())["Save updated data"])

    def test_deals_are_still_saved_before_alerts_go_out(self):
        names = [n for n, _ in self.steps()]
        self.assertLess(names.index("Save updated data"), names.index("Send daily alerts"))
        self.assertEqual(names[-1], "Fail the run if the robot is broken")

    def test_the_note_lives_with_the_data_the_workflow_saves(self):
        self.assertEqual(plan.cities.ALERTS_SENT.relative_to(ROOT).parts[0], "data")
        self.assertIn("git add -A data site", (ROOT / "pipeline" / "save.sh").read_text())


if __name__ == "__main__":
    unittest.main()
