"""The per-site lifecycle (pipeline/site_state.py): every outcome, and the AI circuit breaker."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import site_state as ss  # noqa: E402

BASE = dict(readable=True, fingerprint="new", has_deal_words=True, prompt_version=4,
            stale_before="2026-10-26", budget_left=True, ai_stopped=False)
SEEN = {"hash": "old", "pv": 4, "ok_at": "2026-11-08", "deals": [{"title": "Wings"}]}


def step(entry=SEEN, **kw):
    return ss.next_step(**{**BASE, "entry": entry, **kw})


class NextStep(unittest.TestCase):
    def test_new_site_with_deal_words_calls_the_ai(self):
        self.assertEqual(step(entry={}), ss.Step(None, ss.CALL_AI))

    def test_same_text_same_instructions_is_reused(self):
        self.assertEqual(step(fingerprint="old"), ss.Step(ss.UNCHANGED, ss.REUSE))

    def test_same_text_but_new_ai_instructions_is_read_again(self):
        self.assertEqual(step(fingerprint="old", prompt_version=5).action, ss.CALL_AI)

    def test_no_deal_words_clears_without_ai(self):
        self.assertEqual(step(has_deal_words=False), ss.Step(ss.NO_DEALS, ss.CLEAR))

    def test_out_of_budget_keeps_old_deals(self):
        self.assertEqual(step(budget_left=False), ss.Step(ss.DEFERRED_BUDGET, ss.KEEP))

    def test_after_ai_stopped_keeps_old_deals(self):
        self.assertEqual(step(ai_stopped=True), ss.Step(ss.DEFERRED_AI_STOPPED, ss.KEEP))

    def test_unchanged_sites_still_count_after_ai_stopped(self):
        self.assertEqual(step(fingerprint="old", ai_stopped=True).outcome, ss.UNCHANGED)

    def test_blocked_or_removed_site_loses_its_deals_at_once(self):
        self.assertEqual(step(readable=False, blocked=True), ss.Step(ss.BLOCKED, ss.CLEAR))
        self.assertEqual(step(blocked=True).outcome, ss.BLOCKED)  # even if some text came back
        self.assertIn(ss.BLOCKED, ss.OUTCOMES)

    def test_unreachable_recently_keeps_deals(self):
        self.assertEqual(step(readable=False, fingerprint=None), ss.Step(ss.UNREACHABLE, ss.KEEP))

    def test_unreachable_too_long_is_gone(self):
        old = {**SEEN, "ok_at": "2026-10-01"}
        self.assertEqual(step(entry=old, readable=False, fingerprint=None), ss.Step(ss.GONE, ss.CLEAR))

    def test_never_seen_and_unreachable_is_just_unreachable(self):
        self.assertEqual(step(entry={}, readable=False, fingerprint=None).outcome, ss.UNREACHABLE)

    def test_every_outcome_is_reachable(self):
        seen = {step(fingerprint="old").outcome, step(has_deal_words=False).outcome, step(budget_left=False).outcome,
                step(ai_stopped=True).outcome, step(readable=False, fingerprint=None).outcome,
                step(entry={**SEEN, "ok_at": "2026-01-01"}, readable=False, fingerprint=None).outcome,
                step(readable=False, fingerprint=None, blocked=True).outcome,
                step(entry={**SEEN, "ai_fail": ss.ai_failed(None, "new", 4, "2026-11-08")}, today="2026-11-09").outcome,
                step(entry={**SEEN, "quiet": {"pv": 4, "count": 3, "until": "2026-11-15"}}, today="2026-11-09").outcome}
        seen |= {ss.EXTRACTED, ss.AI_ERROR}  # set by scrape.py after the AI call
        self.assertEqual(seen, set(ss.OUTCOMES))


class BackOff(unittest.TestCase):
    """After an unreadable AI reply, the same text isn't sent to the AI (and paid for) again for a while."""
    def failed(self, day="2026-11-08", previous=None, fingerprint="new"):
        return {**SEEN, "ai_fail": ss.ai_failed(previous, fingerprint, 4, day)}

    def test_first_failure_pauses_three_days_then_retries(self):
        e = self.failed()
        self.assertEqual(e["ai_fail"], {"hash": "new", "pv": 4, "at": "2026-11-08", "count": 1, "until": "2026-11-11"})
        for day in ("2026-11-08", "2026-11-09", "2026-11-10"):
            self.assertEqual(step(entry=e, today=day), ss.Step(ss.DEFERRED_AI_BACKOFF, ss.KEEP), day)
        self.assertEqual(step(entry=e, today="2026-11-11").action, ss.CALL_AI)

    def test_failing_again_pauses_fourteen_days(self):
        again = ss.ai_failed(self.failed()["ai_fail"], "new", 4, "2026-11-11")
        self.assertEqual((again["count"], again["until"]), (2, "2026-11-25"))
        e = {**SEEN, "ai_fail": again}
        self.assertEqual(step(entry=e, today="2026-11-24").outcome, ss.DEFERRED_AI_BACKOFF)
        self.assertEqual(step(entry=e, today="2026-11-25").action, ss.CALL_AI)

    def test_changed_text_or_instructions_retry_at_once(self):
        e = self.failed()
        self.assertEqual(step(entry=e, today="2026-11-09", fingerprint="newer").action, ss.CALL_AI)
        self.assertEqual(step(entry=e, today="2026-11-09", prompt_version=5).action, ss.CALL_AI)

    def test_other_outcomes_still_come_first(self):
        e = self.failed()
        self.assertEqual(step(entry=e, today="2026-11-09", has_deal_words=False).outcome, ss.NO_DEALS)
        self.assertEqual(step(entry=e, today="2026-11-09", readable=False, fingerprint=None).outcome, ss.UNREACHABLE)
        self.assertEqual(step(entry=e, today="2026-11-09", blocked=True).outcome, ss.BLOCKED)

    def test_without_a_date_nothing_is_paused(self):
        self.assertEqual(step(entry=self.failed()).action, ss.CALL_AI)


class NothingNew(unittest.TestCase):
    """A page that looks changed every day but never says anything new is read weekly, not daily."""
    WINGS = {"title": "Wing night", "days": [3], "start": None, "end": None, "price": "59¢"}
    PINTS = {"title": "Pints", "days": [5], "start": "15:00", "end": "18:00", "price": "$5"}
    # a pizza place with a special for each day of the week; the robot keeps six deals of a site
    WEEK = [{"title": f"Day {day} special", "days": [day], "start": "11:00", "end": "23:30", "price": "$8.95"} for day in range(7)]

    @staticmethod
    def read(entry, found, today, pv=4):
        """What scrape.py does with a site's saved entry once the AI has read it and found these deals."""
        quiet = ss.nothing_new(entry.get("quiet"), ss.no_new_deals(entry, found, pv), pv, today, has_deals=bool(found))
        after = {**entry, "known": ss.remember(entry, found, pv), "pv": pv, "deals": found}
        after.pop("quiet", None)
        if quiet:
            after["quiet"] = quiet
        return after

    def test_no_new_deals_ignores_wording_and_order(self):
        reworded = {**self.WINGS, "title": "Wing Wednesday", "description": "All day"}
        self.assertTrue(ss.no_new_deals({"deals": [self.WINGS, self.PINTS]}, [self.PINTS, reworded], 4))
        self.assertTrue(ss.no_new_deals({"deals": [self.WINGS, self.PINTS]}, [reworded], 4))  # one fewer isn't news either
        self.assertTrue(ss.no_new_deals({"deals": []}, [], 4))
        self.assertTrue(ss.no_new_deals({}, [], 4))
        self.assertFalse(ss.no_new_deals({"deals": [self.WINGS]}, [{**self.WINGS, "price": "69¢"}], 4))
        self.assertFalse(ss.no_new_deals({"deals": [self.WINGS]}, [self.WINGS, self.PINTS], 4))
        self.assertFalse(ss.no_new_deals({}, [self.WINGS], 4))

    def test_seven_daily_specials_with_a_different_six_each_read_are_paused_after_three_reads(self):
        # The shape of the problem: seven specials, and a different six of them in each answer. (Classico Louie's
        # Pizza, Toronto, had this shape in Dec 2026 but is still read daily: its answers differ in their dates too.)
        entry = self.read({}, self.WEEK[:6], "2026-12-01")              # days 0-5: all new
        entry = self.read(entry, self.WEEK[1:], "2026-12-02")           # days 1-6: day 6 is new
        self.assertNotIn("quiet", entry)
        entry = self.read(entry, self.WEEK[2:] + self.WEEK[:1], "2026-12-03")  # days 2-6 and 0: day 0 was seen two reads ago
        self.assertEqual(entry["quiet"], {"pv": 4, "count": 1})
        entry = self.read(entry, self.WEEK[3:] + self.WEEK[:2], "2026-12-04")
        entry = self.read(entry, self.WEEK[:3] + self.WEEK[4:], "2026-12-05")
        self.assertEqual(entry["quiet"], {"pv": 4, "count": 3, "until": "2026-12-12"})
        self.assertEqual(step(entry=entry, today="2026-12-06"), ss.Step(ss.DEFERRED_NOTHING_NEW, ss.KEEP))

    def test_a_deal_never_seen_here_starts_the_count_again_and_the_rest_stay_remembered(self):
        entry = self.read({}, [self.WINGS], "2026-12-01")
        entry = self.read(entry, [self.WINGS], "2026-12-02")
        entry = self.read(entry, [self.WINGS], "2026-12-03")
        self.assertEqual(entry["quiet"]["count"], 2)
        entry = self.read(entry, [self.WINGS, self.PINTS], "2026-12-04")  # pints are new here
        self.assertNotIn("quiet", entry)
        entry = self.read(entry, [self.WINGS], "2026-12-05")  # wings alone: seen before
        self.assertEqual(entry["quiet"], {"pv": 4, "count": 1})

    def test_deals_vanishing_from_a_site_that_had_them_is_a_change(self):
        # one bad AI answer mustn't start hiding a restaurant: "no deals" where there were some is never "nothing new"
        entry = self.read({}, [self.WINGS], "2026-12-01")
        entry = self.read(entry, [self.WINGS], "2026-12-02")
        self.assertFalse(ss.no_new_deals(entry, [], 4))
        entry = self.read(entry, [], "2026-12-03")
        self.assertNotIn("quiet", entry)
        self.assertEqual(self.read(entry, [], "2026-12-04")["quiet"], {"pv": 4, "count": 1})  # none before, none now: nothing new
        self.assertEqual(self.read(entry, [self.WINGS], "2026-12-04")["quiet"], {"pv": 4, "count": 1})  # back, and seen before

    def test_new_ai_instructions_start_the_memory_afresh(self):
        entry = self.read({}, [self.WINGS], "2026-12-01")
        entry = self.read(entry, [self.PINTS], "2026-12-02")
        self.assertTrue(ss.no_new_deals(entry, [self.WINGS], 4))
        self.assertFalse(ss.no_new_deals(entry, [self.WINGS], 5))  # found under the old instructions, two reads ago
        self.assertTrue(ss.no_new_deals(entry, [self.PINTS], 5))   # the read before still counts, as it always has
        entry = self.read(entry, [self.PINTS], "2026-12-03", pv=5)
        self.assertEqual(entry["quiet"], {"pv": 5, "count": 1})
        self.assertEqual(entry["known"]["pv"], 5)
        self.assertFalse(ss.no_new_deals(entry, [self.WINGS], 5))

    def test_an_entry_saved_before_the_memory_existed_works(self):
        saved = {**SEEN, "deals": [self.WINGS, self.PINTS], "quiet": {"pv": 4, "count": 2}}
        self.assertTrue(ss.no_new_deals(saved, [self.WINGS], 4))
        self.assertFalse(ss.no_new_deals(saved, [self.WEEK[0]], 4))
        entry = self.read(saved, [self.WINGS], "2026-12-03")  # the first read starts the memory, from what was saved and what was found
        self.assertEqual(entry["quiet"], {"pv": 4, "count": 3, "until": "2026-12-10"})
        self.assertTrue(ss.no_new_deals(entry, [self.PINTS], 4))

    def test_the_memory_holds_the_40_most_recent_different_deals(self):
        entry = {}
        for n in range(45):
            entry = self.read(entry, [{**self.WINGS, "price": f"${n}"}], "2026-12-01")
        entry = self.read(entry, [{**self.WINGS, "price": "$44"}], "2026-12-01")  # seen again: remembered once
        self.assertEqual(len(entry["known"]["deals"]), 40)
        self.assertTrue(ss.no_new_deals(entry, [{**self.WINGS, "price": "$5"}], 4))
        self.assertFalse(ss.no_new_deals(entry, [{**self.WINGS, "price": "$4"}], 4))  # the 41st back: forgotten

    def test_three_reads_in_a_row_with_nothing_new_start_a_weeks_pause(self):
        note = ss.nothing_new(None, True, 4, "2026-12-01")
        self.assertEqual(note, {"pv": 4, "count": 1})
        note = ss.nothing_new(note, True, 4, "2026-12-02")
        self.assertNotIn("until", note)
        note = ss.nothing_new(note, True, 4, "2026-12-03")
        self.assertEqual(note, {"pv": 4, "count": 3, "until": "2026-12-10"})
        paused = {**SEEN, "quiet": note}
        self.assertEqual(step(entry=paused, today="2026-12-04"), ss.Step(ss.DEFERRED_NOTHING_NEW, ss.KEEP))
        self.assertEqual(step(entry=paused, today="2026-12-09").outcome, ss.DEFERRED_NOTHING_NEW)
        self.assertEqual(step(entry=paused, today="2026-12-10").action, ss.CALL_AI)  # the pause is over
        # read again after the pause, still nothing new: another week
        self.assertEqual(ss.nothing_new(note, True, 4, "2026-12-10")["until"], "2026-12-17")

    def test_a_site_with_no_deals_waits_7_then_14_then_28_days_and_never_more(self):
        # about 900 sites have prices and deal words but the AI has never found a deal there: each was read every week for ever
        entry = self.read(self.read({}, [], "2026-12-01"), [], "2026-12-02")
        for today, until in (("2026-12-03", "2026-12-10"), ("2026-12-10", "2026-12-24"), ("2026-12-24", "2027-01-21"),
                             ("2027-01-21", "2027-02-18"), ("2027-02-18", "2027-03-18")):
            entry = self.read(entry, [], today)
            self.assertEqual(entry["quiet"]["until"], until, today)
            self.assertEqual(step(entry=entry, today=until).action, ss.CALL_AI)
        self.assertEqual(entry["quiet"]["count"], 7)
        self.assertNotIn("quiet", self.read(entry, [self.WINGS], "2027-03-18"))  # a deal at last: read on every change again
        self.assertEqual(self.read(entry, [], "2027-03-18", pv=5)["quiet"], {"pv": 5, "count": 1})  # new AI instructions: from the start

    def test_a_site_with_deals_waits_7_days_every_time(self):
        # longer, and its deals' "last seen" date would near the 30 days at which the app says "May be out of date"
        entry = self.read(self.read({"deals": [self.WINGS]}, [self.WINGS], "2026-12-01"), [self.WINGS], "2026-12-02")
        for today, until in (("2026-12-03", "2026-12-10"), ("2026-12-10", "2026-12-17"), ("2026-12-17", "2026-12-24"),
                             ("2026-12-24", "2026-12-31"), ("2026-12-31", "2027-01-07")):
            entry = self.read(entry, [self.WINGS], today)
            self.assertEqual(entry["quiet"]["until"], until, today)

    def test_something_new_clears_the_note(self):
        note = ss.nothing_new({"pv": 4, "count": 2}, False, 4, "2026-12-03")
        self.assertIsNone(note)

    def test_the_pause_never_hides_other_outcomes(self):
        paused = {**SEEN, "quiet": {"pv": 4, "count": 3, "until": "2026-12-10"}}
        day = dict(entry=paused, today="2026-12-05")
        self.assertEqual(step(**day, fingerprint="old").outcome, ss.UNCHANGED)
        self.assertEqual(step(**day, has_deal_words=False), ss.Step(ss.NO_DEALS, ss.CLEAR))  # the deals left the page
        self.assertEqual(step(**day, readable=False, fingerprint=None).outcome, ss.UNREACHABLE)
        self.assertEqual(step(**day, blocked=True).outcome, ss.BLOCKED)

    def test_new_ai_instructions_are_tried_at_once_and_start_the_count_again(self):
        paused = {**SEEN, "quiet": {"pv": 4, "count": 3, "until": "2026-12-10"}}
        self.assertEqual(step(entry=paused, today="2026-12-05", prompt_version=5).action, ss.CALL_AI)
        self.assertEqual(ss.nothing_new(paused["quiet"], True, 5, "2026-12-05"), {"pv": 5, "count": 1})

    def test_no_date_given_means_no_pause(self):
        paused = {**SEEN, "quiet": {"pv": 4, "count": 3, "until": "2026-12-10"}}
        self.assertEqual(step(entry=paused).action, ss.CALL_AI)


class Breaker(unittest.TestCase):
    def test_three_identical_errors_stop_it(self):
        b = ss.AIBreaker()
        b.failure("credit balance too low"); b.failure("credit balance too low")
        self.assertFalse(b.stopped)
        b.failure("credit balance too low")
        self.assertEqual(b.stopped_with, "credit balance too low")

    def test_different_errors_do_not(self):
        b = ss.AIBreaker()
        for msg in ("timeout", "overloaded", "timeout"):
            b.failure(msg)
        self.assertFalse(b.stopped)

    def test_unreadable_replies_count_as_the_same_error(self):
        b = ss.AIBreaker()
        for reply in ("'Sorry'", "'{\"deals\": [{'", "''"):
            b.failure(f"unreadable AI reply: {reply}")
        self.assertTrue(b.stopped)
        self.assertEqual(b.stopped_with, "unreadable AI reply: ''")  # the full message is kept for the report

    def test_a_call_that_works_starts_the_count_again(self):
        b = ss.AIBreaker()
        for _ in range(5):  # one odd site now and then never stops the AI for everyone
            b.failure("unreadable AI reply: 'x'"); b.failure("unreadable AI reply: 'y'"); b.success()
        self.assertFalse(b.stopped)


class ReadStatus(unittest.TestCase):
    def test_values_match_old_reports(self):
        """report.json files and health.py read these exact words."""
        self.assertEqual((ss.READ_OK, ss.READ_REMOVED, ss.READ_ROBOTS), ("ok", "removed by request", "blocked by robots.txt"))
        self.assertEqual(set(ss.BLOCKED_READS), {"removed by request", "blocked by robots.txt"})
        self.assertNotIn(ss.READ_OK, ss.BLOCKED_READS)

    def test_a_blocked_read_clears_the_deals(self):
        for status in ss.BLOCKED_READS:
            self.assertEqual(step(blocked=status in ss.BLOCKED_READS), ss.Step(ss.BLOCKED, ss.CLEAR))


if __name__ == "__main__":
    unittest.main()
