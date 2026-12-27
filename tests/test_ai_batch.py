"""LLM_BATCH=1: a city's AI reads go together as one batch, at half the price (pipeline/llm.py run_batch,
pipeline/scrape.py run_city step 2b). Not set, nothing changes. A site the batch has no answer for is read the
normal way the same morning.
No network and no AI: the provider, the websites and the clock are fakes."""
import argparse
import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import cities  # noqa: E402
import health  # noqa: E402
import llm  # noqa: E402
import scrape  # noqa: E402
import site_state as ss  # noqa: E402

MESSAGES = "https://api.anthropic.com/v1/messages"
TEXT = "### PAGE: https://wings{n}.example/\nWing Wednesday: 59¢ wings all day"
ONE_AT_A_TIME = {"input_tokens": 3200, "output_tokens": 900, "output_tokens_details": {"thinking_tokens": 600}}
IN_A_BATCH = {"input_tokens": 3000, "output_tokens": 400, "output_tokens_details": {"thinking_tokens": 250}}


def site_of(params):
    """Which test site a request is about: 1, 2, 3..."""
    return int(re.search(r"wings(\d+)\.example", json.dumps(params)).group(1))


def deals_text(n):
    return json.dumps({"deals": [{"title": "Wing night", "price": "59¢", "days": ["Wed"],
                                  "quote": "Wing Wednesday: 59¢ wings all day", "source_url": f"https://wings{n}.example/"}]})


def answer(status=200, body=None, lines=()):
    return mock.Mock(status_code=status, json=lambda: body, iter_lines=lambda: list(lines), text="")


def good(n, text=None):
    return {"type": "succeeded", "message": {"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                             "content": [{"type": "thinking", "thinking": "", "signature": "x"},
                                                         {"type": "text", "text": deals_text(n) if text is None else text}],
                                             "usage": dict(IN_A_BATCH)}}


REFUSED = {"type": "errored", "error": {"type": "error", "error": {"type": "invalid_request_error", "message": "no such field"}}}


class FakeProvider:
    """Anthropic, faked at the level of the HTTP requests llm.py makes. `said` lists what it was asked, in order.
    results: {site number: a batch result, or None for "no line for this one"}; a site not named succeeds.
    ends_after: the batch has ended at this check (None: only once it is told to stop).
    ends_when_stopped: False for a batch that doesn't end even after being told to stop.
    stop_fails: how many times telling it to stop gets no connection, before it works.
    results_fail: how many times fetching the results gets no connection."""
    def __init__(self, results=None, ends_after=1, ends_when_stopped=True, create=None, one_at_a_time=None, stop_fails=0, results_fail=0):
        self.results, self.ends_after, self.ends_when_stopped = results or {}, ends_after, ends_when_stopped
        self.create, self.one_at_a_time, self.stop_fails, self.results_fail = create, one_at_a_time, stop_fails, results_fail
        self.said, self.batch, self.checks, self.stopped, self.clock = [], None, 0, False, 0.0

    def sleep(self, seconds):
        self.clock += seconds
        self.said.append(("wait", seconds))

    def post(self, url, headers=None, json=None, timeout=None):
        assert headers == {"x-api-key": "k", "anthropic-version": "2023-06-01", "content-type": "application/json"}
        if url == MESSAGES:
            n = site_of(json)
            self.said.append(("one", n, json))
            if self.one_at_a_time:
                return self.one_at_a_time(n)
            return answer(body={"content": [{"type": "text", "text": deals_text(n)}], "usage": dict(ONE_AT_A_TIME)})
        if url == llm.BATCHES:
            self.said.append(("batch", [site_of(r["params"]) for r in json["requests"]]))
            if self.create:
                return self.create()
            self.batch = json["requests"]
            return answer(body={"id": "msgbatch_01", "type": "message_batch", "processing_status": "in_progress", "results_url": None})
        assert url == llm.BATCHES + "/msgbatch_01/cancel", url
        if self.stop_fails > 0:
            self.stop_fails -= 1
            self.said.append(("stop-failed",))
            raise requests.ConnectionError("reset")
        self.said.append(("stop",))
        self.stopped = True
        return answer(body={"id": "msgbatch_01", "processing_status": "canceling"})

    def get(self, url, headers=None, timeout=None, stream=False):
        assert headers["x-api-key"] == "k"
        if url == llm.BATCHES + "/msgbatch_01":
            self.checks += 1
            ended = (self.stopped and self.ends_when_stopped) or (self.ends_after is not None and self.checks >= self.ends_after)
            self.said.append(("check", ended))
            return answer(body={"id": "msgbatch_01", "processing_status": "ended" if ended else ("canceling" if self.stopped else "in_progress")})
        assert url == llm.BATCHES + "/msgbatch_01/results" and stream, url
        if self.results_fail > 0:
            self.results_fail -= 1
            self.said.append(("results-failed",))
            raise requests.ConnectionError("reset")
        self.said.append(("results",))
        lines = []
        for r in reversed(self.batch):  # "in any order": here, backwards
            n = site_of(r["params"])
            result = self.results.get(n, good(n))
            if result is not None:
                lines.append(json.dumps({"custom_id": r["custom_id"], "result": result}).encode())
        return answer(lines=lines + [b"", b"not json"])

    def kinds(self):
        return [s[0] for s in self.said if s[0] != "wait"]


class City(unittest.TestCase):
    N = 3

    def setUp(self):
        self.dir = ROOT / "data" / "_test_city"
        self.site = ROOT / "site" / "data" / "_test_city"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        (self.dir / "restaurants.json").write_text(json.dumps([
            {"id": f"osm-{n}", "name": f"Wings {n}", "lat": 53.5, "lng": -113.5, "address": f"{n} Main St",
             "website": f"https://wings{n}.example/"} for n in range(1, self.N + 1)]))
        base = cities.get("edmonton")
        self.city = cities.City(**{**base.__dict__, "id": "_test_city", "data_dir": "data/_test_city", "pages_dir": "_test_city/deals"})
        llm._noted.clear()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.site, ignore_errors=True)

    def run_city(self, ai, max_calls="10", **env):
        """One run of the test city against a fake provider -> (report, cache, what was printed)."""
        env = {"LLM_PROVIDER": "anthropic", "LLM_API_KEY": "k", "LLM_MODEL": "", "LLM_EFFORT": "", "LLM_THINKING": "", "LLM_CACHE": "",
               "LLM_BATCH": "", "LLM_BATCH_WAIT_MIN": "", "MAX_LLM_CALLS": max_calls, "MONTHLY_LLM_CALLS": "1000", **env}
        with mock.patch.object(scrape, "read_site_once", lambda site, info: info.update(status=ss.READ_OK) or TEXT.format(n=site_of(site))), \
             mock.patch.object(scrape, "TODAY", "2026-11-16"), mock.patch.object(scrape, "used_elsewhere", lambda city, month: 0), \
             mock.patch.object(scrape, "tokens_elsewhere", lambda city, month: {}), \
             mock.patch.object(llm.requests, "post", ai.post), mock.patch.object(llm.requests, "get", ai.get), \
             mock.patch.object(llm.time, "sleep", ai.sleep), mock.patch.object(llm, "_clock", lambda: ai.clock), \
             mock.patch.dict(os.environ, env), mock.patch("builtins.print") as said:
            scrape.run_city(self.city, argparse.Namespace(limit=0, workers=1, cities=[]))
            self.bodies = {n: llm.request_body(f"Wings {n}", f"https://wings{n}.example/", TEXT.format(n=n)) for n in range(1, self.N + 1)}
        report, cache = json.loads(self.city.report.read_text()), json.loads(self.city.cache.read_text())
        return report, cache, "\n".join(" ".join(map(str, c.args)) for c in said.call_args_list)

    def outcomes(self, report):
        return {site_of(k): s["outcome"] for k, s in report["sites"].items()}

    def start_again(self):
        shutil.rmtree(self.dir / "cache", ignore_errors=True)


class SwitchOff(City):
    def test_not_set_the_same_requests_in_the_same_order_and_the_same_files(self):
        for env in ({}, {"LLM_BATCH": "0"}, {"LLM_BATCH": "yes"}, {"LLM_BATCH_WAIT_MIN": "5"}):
            self.start_again()
            llm._noted.clear()
            ai = FakeProvider()
            report, cache, said = self.run_city(ai, **env)
            self.assertEqual(ai.said, [("one", n, self.bodies[n]) for n in (1, 2, 3)], env)   # one request a site, nothing else
            self.assertNotIn("ai_batch", report)
            self.assertNotIn("batch", json.dumps(report))
            self.assertEqual(report["ai_calls"], 3)
            self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 9600, "output": 2700, "thinking": 1800})
            self.assertEqual(cache["_usage"], {"2026-11": 3})
            self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})
            # an odd value is said once, and counts as not set
            self.assertEqual(said.count("LLM_BATCH is set to"), 1 if env.get("LLM_BATCH") else 0)

    def test_another_kind_of_provider_is_never_sent_a_batch(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openai-compatible", "LLM_BATCH": "1"}):
            self.assertFalse(llm.batch_on())
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "anthropic", "LLM_BATCH": " 1 "}):
            self.assertTrue(llm.batch_on())

    def test_on_and_off_end_with_the_same_deals_and_the_same_saved_sites(self):
        _, off, _ = self.run_city(FakeProvider())
        self.start_again()
        _, on, _ = self.run_city(FakeProvider(), LLM_BATCH="1")
        strip = lambda cache: {k: v for k, v in cache.items() if not k.startswith("_")}  # noqa: E731
        self.assertEqual(strip(on), strip(off))
        self.assertEqual(on["_usage"], off["_usage"])


class ACleanBatch(City):
    def test_every_site_goes_in_one_batch_and_is_saved_as_a_normal_read(self):
        ai = FakeProvider(ends_after=3)
        report, cache, said = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["batch", "check", "check", "check", "results"])   # and not one request on its own
        self.assertEqual(ai.said[0], ("batch", [1, 2, 3]))
        self.assertEqual([s[1] for s in ai.said if s[0] == "wait"], [llm.BATCH_CHECK_SECONDS] * 3)
        for r in ai.batch:
            self.assertRegex(r["custom_id"], r"^[a-zA-Z0-9_-]{1,64}$")
            self.assertEqual(r["params"], self.bodies[site_of(r["params"])])   # built by the function a normal call uses
        self.assertEqual(len({r["custom_id"] for r in ai.batch}), 3)
        self.assertEqual(self.outcomes(report), {1: ss.EXTRACTED, 2: ss.EXTRACTED, 3: ss.EXTRACTED})
        for n in (1, 2, 3):
            entry = cache[f"wings{n}.example"]
            self.assertEqual(entry["hash"], scrape.fingerprint(TEXT.format(n=n)))
            self.assertEqual((entry["pv"], entry["checked_at"], entry["seen_at"]), (llm.PROMPT_VERSION, "2026-11-16", "2026-11-16"))
            self.assertEqual([d["title"] for d in entry["deals"]], ["Wing night"])
            self.assertEqual(report["sites"][f"wings{n}.example"]["result"], "1 deals")
            self.assertNotIn("batch", report["sites"][f"wings{n}.example"])
        # counted: three requests against the limits, and the tokens as batch tokens (half price)
        self.assertEqual(report["ai_calls"], 3)
        self.assertEqual(cache["_usage"], {"2026-11": 3})
        tokens = {"input": 0, "output": 0, "thinking": 0, "batch_input": 9000, "batch_output": 1200, "batch_thinking": 750}
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", **tokens})
        self.assertEqual(cache["_tokens"], {"2026-11": {"claude-haiku-5-5": {"calls": 3, **tokens}}})
        self.assertEqual(report["ai_batch"], {"sites": 3, "sent": 3, "answered": 3, "fell_back": 0, "seconds": 60, "gave_up": False})
        self.assertIn("AI reads by batch (half price): 3 of 3 answered in 1 min 0 s", said)
        self.assertIn("- **AI reads by batch (half price):** 3 of 3 answered in 1 min 0 s", health.batch_lines(report))
        self.assertIn("(10,200 of the tokens bought as a batch, at half price)", health.run_cost_lines(report)[0])

    def test_the_other_switches_apply_to_each_request_in_the_batch(self):
        ai = FakeProvider()
        self.run_city(ai, LLM_BATCH="1", LLM_EFFORT="low", LLM_THINKING="off", LLM_CACHE="1")
        for r in ai.batch:
            self.assertEqual(r["params"]["output_config"], {"effort": "low"})
            self.assertEqual(r["params"]["thinking"], {"type": "disabled"})
            self.assertEqual(r["params"]["system"][0]["cache_control"], {"type": "ephemeral"})

    def test_the_next_day_nothing_changed_so_nothing_is_sent(self):
        self.run_city(FakeProvider(), LLM_BATCH="1")
        ai = FakeProvider()
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.said, [])
        self.assertNotIn("ai_batch", report)
        self.assertEqual(set(self.outcomes(report).values()), {ss.UNCHANGED})

    def test_a_page_that_keeps_changing_without_news_goes_quiet_as_it_does_today(self):
        entry = {"hash": "old", "pv": llm.PROMPT_VERSION, "ok_at": "2026-11-15", "seen_at": "2026-11-15",
                 "quiet": {"pv": llm.PROMPT_VERSION, "count": 2},
                 "deals": [{"days": [3], "start": None, "end": None, "price": "59¢", "valid_from": None, "valid_until": None}]}
        (self.dir / "cache").mkdir()
        (self.dir / "cache" / "sites.json").write_text(json.dumps({"wings1.example": entry}))
        report, cache, _ = self.run_city(FakeProvider(), LLM_BATCH="1")
        self.assertEqual(cache["wings1.example"]["quiet"], {"pv": llm.PROMPT_VERSION, "count": 3, "until": "2026-11-23"})
        self.assertEqual(report["sites"]["wings1.example"]["weekly_until"], "2026-11-23")


class SomeHaveNoAnswer(City):
    N = 4

    def test_refused_missing_and_unreadable_ones_are_asked_again_the_same_morning(self):
        ai = FakeProvider(results={2: REFUSED, 3: None, 4: good(4, "Sorry, I can't")})
        report, cache, said = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["batch", "check", "results", "one", "one", "one"])
        self.assertEqual([(s[1], s[2]) for s in ai.said if s[0] == "one"], [(n, self.bodies[n]) for n in (2, 3, 4)])
        self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})   # nobody waits for tomorrow
        sites = report["sites"]
        self.assertNotIn("batch", sites["wings1.example"])
        self.assertEqual(sites["wings2.example"]["batch"],
                         "no answer from the batch (refused: invalid_request_error no such field); asked again on its own")
        self.assertEqual(sites["wings3.example"]["batch"], "no answer from the batch (no result); asked again on its own")
        self.assertEqual(sites["wings4.example"]["batch"], "no answer from the batch (its reply couldn't be read); asked again on its own")
        # 4 set aside + 3 asked again, less the refused one, which the provider says it doesn't bill. The unreadable
        # batch reply was billed (batch tokens); the missing one has no word either way, and stays counted
        self.assertEqual(report["ai_calls"], 6)
        self.assertEqual(cache["_usage"], {"2026-11": 6})
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 9600, "output": 2700, "thinking": 1800,
                                               "batch_input": 6000, "batch_output": 800, "batch_thinking": 500})
        self.assertEqual(report["ai_batch"], {"sites": 4, "sent": 4, "answered": 1, "fell_back": 3, "seconds": 20, "gave_up": False})
        self.assertIn("3 had no usable answer: 3 asked again one at a time", said)
        self.assertEqual(health.batch_lines(report), [
            "- **AI reads by batch (half price):** 1 of 4 answered in 20 s · 3 had no usable answer and were asked again "
            "one at a time, at the full price"])
        self.assertIsNone(report["ai_stopped"])

    def test_a_site_whose_text_the_ai_cant_read_either_way_is_paused_as_it_is_today(self):
        def sorry(n):
            return answer(body={"content": [{"type": "text", "text": "Sorry"}], "usage": dict(ONE_AT_A_TIME)})
        ai = FakeProvider(results={1: good(1, "Sorry")}, one_at_a_time=sorry)
        report, cache, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(self.outcomes(report)[1], ss.AI_ERROR)
        self.assertEqual(cache["wings1.example"]["ai_fail"]["until"], "2026-11-19")
        self.assertEqual(report["ai_calls"], 4 + 2)   # asked twice more on its own, as any unreadable reply is

    def test_when_the_ai_refuses_everything_the_breaker_stops_the_rest_as_on_any_day(self):
        def no_credit(n):
            return answer(400, {"error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}})
        ai = FakeProvider(results={n: REFUSED for n in (1, 2, 3, 4)}, one_at_a_time=no_credit)
        report, cache, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(self.outcomes(report), {1: ss.AI_ERROR, 2: ss.AI_ERROR, 3: ss.AI_ERROR, 4: ss.DEFERRED_AI_STOPPED})
        self.assertIn("credit balance is too low", report["ai_stopped"])
        self.assertEqual(ai.kinds().count("one"), 3)
        self.assertEqual(report["ai_calls"], 3)   # the four refused in the batch are not billed, so not counted: as with the switch off
        self.assertEqual(report["ai_batch"]["fell_back"], 3)
        self.assertNotIn("hash", cache.get("wings4.example", {}))   # not saved as read: tried again tomorrow
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 0, "output": 0, "thinking": 0})


class TheWaitRunsOut(City):
    def test_the_batch_is_stopped_what_it_has_is_kept_and_the_rest_are_asked_one_at_a_time(self):
        stopped = {"type": "canceled"}
        ai = FakeProvider(results={2: stopped, 3: stopped}, ends_after=None)
        report, cache, said = self.run_city(ai, LLM_BATCH="1", LLM_BATCH_WAIT_MIN="2")
        # 2 minutes of checks every 20 s, told to stop, one more check, the results, then sites 2 and 3 on their own
        self.assertEqual(ai.kinds(), ["batch"] + ["check"] * 6 + ["stop", "check", "results", "one", "one"])
        self.assertEqual(ai.clock, 140)
        self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})
        self.assertEqual(report["sites"]["wings2.example"]["batch"],
                         "no answer from the batch (stopped before the AI got to it); asked again on its own")
        self.assertEqual(report["ai_batch"], {"sites": 3, "sent": 3, "answered": 1, "fell_back": 2, "seconds": 140, "gave_up": True})
        self.assertEqual(report["ai_calls"], 3)   # the two stopped ones are not billed by the batch: each site counts once
        self.assertEqual(cache["_usage"], {"2026-11": 3})
        self.assertNotIn("_batches_left", cache)
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 6400, "output": 1800, "thinking": 1200,
                                               "batch_input": 3000, "batch_output": 400, "batch_thinking": 250})
        self.assertIn("the wait ran out, so the batch was stopped", said)
        self.assertIn("⚠️ the wait ran out, so the batch was stopped", health.batch_lines(report)[0])

    def test_a_batch_that_wont_even_stop_is_left_and_every_site_is_asked_one_at_a_time(self):
        ai = FakeProvider(ends_after=None, ends_when_stopped=False)
        report, cache, said = self.run_city(ai, LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1")
        self.assertEqual(ai.kinds().count("stop"), 1)
        self.assertNotIn("results", ai.kinds())
        self.assertEqual(ai.clock, 60 + llm.BATCH_STOP_SECONDS)   # never longer than the wait plus the time to stop
        self.assertEqual(ai.kinds()[-3:], ["one", "one", "one"])
        self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})
        self.assertEqual(report["sites"]["wings1.example"]["batch"], "no answer from the batch (no answer in time); asked again on its own")
        self.assertEqual(report["ai_batch"], {"sites": 3, "sent": 3, "answered": 0, "fell_back": 3, "seconds": 240, "gave_up": True, "left": 1})
        self.assertEqual(report["ai_calls"], 6)   # it may still be answered and billed: the three stay counted
        # ...and it is written down, so a later run can ask what it cost
        self.assertEqual(cache["_batches_left"], {"msgbatch_01": "2026-11-16"})
        self.assertIn("what it used is added on a later run", said)
        self.assertIn("what it used is not in today's cost", health.batch_lines(report)[0])

    def test_a_batch_left_unread_is_asked_about_on_the_next_run_and_its_tokens_are_counted(self):
        first = FakeProvider(ends_after=None, ends_when_stopped=False)
        self.run_city(first, LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1")
        # the next day it is still going: told to stop again, and kept
        ai = FakeProvider(ends_after=None, ends_when_stopped=False)
        report, cache, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["check", "stop"])
        self.assertEqual(cache["_batches_left"], {"msgbatch_01": "2026-11-16"})
        self.assertEqual(report["ai_calls"], 0)
        # the day after it has ended, having answered sites 1 and 3: what they used is added, at the batch price
        ai = FakeProvider(results={2: {"type": "canceled"}})
        ai.batch = first.batch
        report, cache, said = self.run_city(ai)   # (whatever the switch says by then)
        self.assertEqual(ai.kinds(), ["check", "results"])
        self.assertNotIn("_batches_left", cache)
        self.assertEqual(report["ai_calls"], 0)
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 0, "output": 0, "thinking": 0,
                                               "batch_input": 6000, "batch_output": 800, "batch_thinking": 500})
        self.assertEqual(cache["_usage"], {"2026-11": 6})
        self.assertEqual(cache["_tokens"]["2026-11"]["claude-haiku-5-5"],
                         {"calls": 6, "input": 9600, "output": 2700, "thinking": 1800, "batch_input": 6000, "batch_output": 800, "batch_thinking": 500})
        self.assertIn("The batch left unread on 2026-11-16 has ended: it used 6,800 tokens (half price)", said)
        # and that is the end of it
        ai = FakeProvider()
        self.run_city(ai)
        self.assertEqual(ai.said, [])

    def test_a_batch_that_cant_be_asked_about_for_a_week_is_given_up_on(self):
        (self.dir / "cache").mkdir()
        (self.dir / "cache" / "sites.json").write_text(json.dumps({"_batches_left": {"msgbatch_01": "2026-11-12", "msgbatch_02": "2026-11-08"}}))
        ai = FakeProvider()
        def down(url, **kw):
            raise requests.ConnectionError("no route")
        ai.get = down
        _, cache, said = self.run_city(ai)
        self.assertEqual(cache["_batches_left"], {"msgbatch_01": "2026-11-12"})
        self.assertIn("Giving up on the batch left unread on 2026-11-08", said)

    def test_telling_it_to_stop_is_tried_again_when_it_didnt_get_through(self):
        ai = FakeProvider(results={n: {"type": "canceled"} for n in (1, 2, 3)}, ends_after=None, stop_fails=2)
        report, cache, _ = self.run_city(ai, LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1")
        self.assertEqual(ai.kinds()[:11], ["batch", "check", "check", "check", "stop-failed", "check", "stop-failed", "check", "stop", "check", "results"])
        self.assertTrue(ai.stopped)
        self.assertNotIn("_batches_left", cache)
        self.assertEqual(report["ai_calls"], 3)

    def test_results_that_cant_be_fetched_leave_the_batch_written_down(self):
        ai = FakeProvider(results_fail=2)
        report, cache, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["batch", "check", "results-failed", "results-failed", "one", "one", "one"])
        self.assertEqual(cache["_batches_left"], {"msgbatch_01": "2026-11-16"})   # paid for and not read: asked about next run
        self.assertEqual(report["ai_calls"], 6)

    def test_a_run_stopped_during_the_wait_stops_the_batch_and_has_saved_the_count(self):
        ai = FakeProvider(ends_after=None)
        waits, sleep = [0], ai.sleep
        def stopped_by_hand(seconds):
            waits[0] += 1
            if waits[0] == 3:
                raise KeyboardInterrupt
            sleep(seconds)
        ai.sleep = stopped_by_hand
        with self.assertRaises(KeyboardInterrupt):
            self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["batch", "check", "check", "stop"])   # not left running with nobody to read it
        cache = json.loads(self.city.cache.read_text())
        self.assertEqual(cache["_usage"], {"2026-11": 3})                    # the requests handed over are in the month's count
        self.assertEqual(cache["_batches_left"], {"msgbatch_01": "2026-11-16"})
        self.assertNotIn("hash", cache.get("wings1.example", {}))            # nothing saved as read: every site is tried again

    def test_a_check_that_fails_in_passing_is_just_asked_again(self):
        ai = FakeProvider(ends_after=3)
        real, n = ai.get, [0]
        def flaky(url, **kw):
            n[0] += 1
            if n[0] == 1:
                raise requests.ConnectionError("reset")
            if n[0] == 2:
                return answer(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}})
            return real(url, **kw)
        ai.get = flaky
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(report["ai_batch"]["answered"], 3)
        self.assertEqual(report["ai_calls"], 3)

    def test_how_long_to_wait(self):
        for raw, minutes in (("", 15), (" ", 15), ("18", 18), ("0.5", 1), ("0", 1), ("-3", 1), ("25", 20), ("90", 20), ("soon", 15), ("nan", 15)):
            with mock.patch.dict(os.environ, {"LLM_BATCH_WAIT_MIN": raw}), mock.patch("builtins.print"):
                self.assertEqual(llm.batch_wait_minutes(), minutes, raw)
        # the worst day must fit the reading step: every city waits, stops its batch, then reads as it does today
        step = (ROOT / ".github" / "workflows" / "daily.yml").read_text().split("- name: Scrape deals (daily)")[1].split("- name:")[0]
        step_minutes = int(re.search(r"timeout-minutes: (\d+)", step).group(1))
        longest_run_so_far = 87
        n_cities = len(cities.all_cities())
        self.assertLessEqual(n_cities * (llm.BATCH_WAIT_MIN + llm.BATCH_STOP_SECONDS / 60) + longest_run_so_far, step_minutes)
        # ...and so must the longest wait the variable is allowed to ask for, which is what the workflow tells the owner
        self.assertLessEqual(n_cities * (llm.BATCH_WAIT_MOST + llm.BATCH_STOP_SECONDS / 60) + longest_run_so_far, step_minutes)
        self.assertIn(f"{llm.BATCH_WAIT_MOST} at most", step)


class TheBatchCantBeSent(City):
    def test_refused_by_the_provider_the_city_is_read_exactly_as_it_is_today(self):
        refused = lambda: answer(400, {"error": {"type": "invalid_request_error", "message": "batches are not available"}})  # noqa: E731
        ai = FakeProvider(create=refused)
        report, cache, said = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.said, [("batch", [1, 2, 3])] + [("one", n, self.bodies[n]) for n in (1, 2, 3)])
        self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})
        self.assertEqual(report["ai_calls"], 3)   # nothing was sent by batch, so nothing is counted for it
        self.assertEqual(cache["_usage"], {"2026-11": 3})
        self.assertEqual(report["ai_tokens"], {"model": "claude-haiku-5-5", "input": 9600, "output": 2700, "thinking": 1800})
        why = "HTTP 400 invalid_request_error: batches are not available"
        self.assertEqual(report["ai_batch"], {"sites": 3, "sent": 0, "answered": 0, "fell_back": 3, "seconds": 0, "gave_up": False, "not_sent": why})
        self.assertNotIn("batch", report["sites"]["wings1.example"])
        self.assertIn(f"The batch couldn't be sent ({why}). Reading these 3 sites one at a time instead.", said)
        self.assertEqual(health.batch_lines(report), [
            f"- **AI reads by batch:** ⚠️ the batch couldn't be sent today ({why}), so all 3 sites were read one at a time, at the full price"])

    def test_no_answer_at_all_leaves_the_count_on_the_safe_side(self):
        def no_connection():
            raise requests.ConnectionError("connection reset")
        ai = FakeProvider(create=no_connection)
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(set(self.outcomes(report).values()), {ss.EXTRACTED})
        self.assertEqual(report["ai_calls"], 6)   # it may have arrived: the three stay counted, plus the three sent one at a time
        self.assertEqual(report["ai_batch"]["not_sent"], "connection reset")

    def test_an_answer_without_a_usable_name_for_the_batch_counts_as_not_sent(self):
        ai = FakeProvider(create=lambda: answer(body={"id": "../../v1/files"}))
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.kinds(), ["batch", "one", "one", "one"])   # nothing was asked of an address made from that name
        self.assertIn("a name we can't use", report["ai_batch"]["not_sent"])

    def test_a_bad_key_stops_after_three_as_it_does_today(self):
        bad_key = lambda *a: answer(401, {"error": {"type": "authentication_error", "message": "invalid x-api-key"}})  # noqa: E731
        ai = FakeProvider(create=bad_key, one_at_a_time=bad_key)
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(sorted(self.outcomes(report).values()), [ss.AI_ERROR] * 3)
        self.assertIn("invalid x-api-key", report["ai_stopped"])
        self.assertEqual(report["ai_calls"], 3)


class TheLimits(City):
    N = 4

    def test_the_run_limit_stops_the_same_sites_with_the_switch_on_or_off(self):
        off, _, _ = self.run_city(FakeProvider(), max_calls="2")
        self.start_again()
        ai = FakeProvider()
        on, cache, _ = self.run_city(ai, max_calls="2", LLM_BATCH="1")
        self.assertEqual(self.outcomes(on), self.outcomes(off))
        self.assertEqual(self.outcomes(on), {1: ss.EXTRACTED, 2: ss.EXTRACTED, 3: ss.DEFERRED_BUDGET, 4: ss.DEFERRED_BUDGET})
        self.assertEqual(ai.said[0], ("batch", [1, 2]))   # only the two that fit were handed over
        self.assertEqual((on["ai_calls"], off["ai_calls"]), (2, 2))
        self.assertEqual(cache["_usage"], {"2026-11": 2})
        self.assertNotIn("hash", cache.get("wings3.example", {}))

    def test_the_months_limit_too(self):
        ai = FakeProvider()
        on, cache, _ = self.run_city(ai, LLM_BATCH="1", MONTHLY_LLM_CALLS="3")
        self.assertEqual(ai.said[0], ("batch", [1, 2, 3]))
        self.assertEqual(self.outcomes(on)[4], ss.DEFERRED_BUDGET)
        self.assertEqual(on["ai_month"], {"month": "2026-11", "used": 3, "limit": 3, "run_limit": 10})

    def test_a_site_that_is_paused_or_unchanged_is_never_set_aside(self):
        self.run_city(FakeProvider(), LLM_BATCH="1")
        cache = json.loads(self.city.cache.read_text())
        for n in (2, 3, 4):   # these three have new text today; site 1 is unchanged
            cache[f"wings{n}.example"]["hash"] = "changed"
        # site 3 is paused after an unreadable AI reply to this very text, site 4 because it keeps changing without news
        cache["wings3.example"]["ai_fail"] = {"hash": scrape.fingerprint(TEXT.format(n=3)), "pv": llm.PROMPT_VERSION, "at": "2026-11-15",
                                              "count": 1, "until": "2026-11-18"}
        cache["wings4.example"]["quiet"] = {"pv": llm.PROMPT_VERSION, "count": 3, "until": "2026-11-20"}
        self.city.cache.write_text(json.dumps(cache))
        ai = FakeProvider()
        report, _, _ = self.run_city(ai, LLM_BATCH="1")
        self.assertEqual(ai.said[0], ("batch", [2]))
        self.assertEqual(ai.kinds(), ["batch", "check", "results"])
        self.assertEqual(self.outcomes(report), {1: ss.UNCHANGED, 2: ss.EXTRACTED, 3: ss.DEFERRED_AI_BACKOFF, 4: ss.DEFERRED_NOTHING_NEW})
        self.assertEqual(report["ai_calls"], 1)

    def test_a_site_the_batch_didnt_bill_counts_once_as_with_the_switch_off(self):
        off, off_cache, _ = self.run_city(FakeProvider(), max_calls="4")
        self.start_again()
        ai = FakeProvider(results={n: {"type": "canceled"} for n in (1, 2, 3, 4)}, ends_after=None)
        on, cache, _ = self.run_city(ai, max_calls="4", LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1")
        self.assertEqual(ai.kinds().count("one"), 4)
        self.assertEqual(self.outcomes(on), self.outcomes(off))   # every site read, at a run limit of 4
        self.assertEqual((on["ai_calls"], off["ai_calls"]), (4, 4))
        self.assertEqual(cache["_usage"], off_cache["_usage"])
        self.assertEqual(on["ai_month"]["used"], 4)
        # the same for requests that were refused or that the batch never got to in its day
        for kind in (REFUSED, {"type": "expired"}):
            self.start_again()
            on, _, _ = self.run_city(FakeProvider(results={n: kind for n in (1, 2, 3, 4)}), max_calls="4", LLM_BATCH="1")
            self.assertEqual((on["ai_calls"], set(self.outcomes(on).values())), (4, {ss.EXTRACTED}))

    def test_reading_one_at_a_time_after_a_batch_keeps_to_the_run_limit(self):
        # one unreadable reply, then a good one: two requests a site
        def second_time_lucky():
            asked = {}
            def reply(n):
                asked[n] = asked.get(n, 0) + 1
                text = "Sorry" if asked[n] == 1 else deals_text(n)
                return answer(body={"content": [{"type": "text", "text": text}], "usage": dict(ONE_AT_A_TIME)})
            return reply
        ai_off = FakeProvider(one_at_a_time=second_time_lucky())
        off, _, _ = self.run_city(ai_off, max_calls="2")
        self.start_again()
        ai = FakeProvider(results={1: {"type": "canceled"}, 2: {"type": "canceled"}}, ends_after=None, one_at_a_time=second_time_lucky())
        on, _, _ = self.run_city(ai, max_calls="2", LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1")
        self.assertEqual(ai.kinds().count("one"), ai_off.kinds().count("one"))   # 2: not a request past what the switch off sends
        self.assertEqual(on["ai_calls"], off["ai_calls"])
        self.assertEqual(self.outcomes(on), self.outcomes(off))
        self.assertEqual(self.outcomes(on), {1: ss.EXTRACTED, 2: ss.DEFERRED_BUDGET, 3: ss.DEFERRED_BUDGET, 4: ss.DEFERRED_BUDGET})
        self.assertIn("not asked again today: the limit on AI calls was reached", on["sites"]["wings2.example"]["batch"])
        self.assertEqual(on["ai_batch"]["fell_back"], 1)

    def test_a_batch_that_may_have_been_billed_doesnt_let_the_run_go_past_its_limits(self):
        # The batch never ends, so its 4 requests stay counted. Each limit is reached: one site is asked again
        # (its own batch request isn't held against it), the others wait, as sites past a limit do on any day.
        for env in ({"max_calls": "4"}, {"MONTHLY_LLM_CALLS": "4"}):
            self.start_again()
            ai = FakeProvider(ends_after=None, ends_when_stopped=False)
            on, cache, _ = self.run_city(ai, LLM_BATCH="1", LLM_BATCH_WAIT_MIN="1", **env)
            self.assertEqual(ai.kinds().count("one"), 1, env)
            self.assertEqual(self.outcomes(on), {1: ss.EXTRACTED, 2: ss.DEFERRED_BUDGET, 3: ss.DEFERRED_BUDGET, 4: ss.DEFERRED_BUDGET})
            self.assertEqual(on["ai_calls"], 5)
            self.assertNotIn("hash", cache.get("wings2.example", {}))   # not saved as read: tried again tomorrow


class TheParts(unittest.TestCase):
    def test_one_batch_unless_the_providers_size_limits_need_more(self):
        entries = [(f"site-{n}", {"messages": [{"role": "user", "content": "x" * 1000}]}) for n in range(5)]
        self.assertEqual([len(p) for p in llm._batch_parts(entries)], [5])
        self.assertEqual(llm._batch_parts(entries)[0][0], {"custom_id": "site-0", "params": entries[0][1]})
        with mock.patch.object(llm, "BATCH_MOST_REQUESTS", 2):
            self.assertEqual([len(p) for p in llm._batch_parts(entries)], [2, 2, 1])
        with mock.patch.object(llm, "BATCH_MOST_BYTES", 3500):
            self.assertEqual([len(p) for p in llm._batch_parts(entries)], [3, 2])
        self.assertLessEqual(llm.BATCH_MOST_REQUESTS, 100_000)
        self.assertLess(llm.BATCH_MOST_BYTES, 256 * 1024 * 1024)

    def test_a_batch_request_is_not_counted_as_a_request_by_llm_itself(self):
        ai = FakeProvider()
        before = llm.requests_made
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "anthropic", "LLM_API_KEY": "k", "LLM_BATCH_WAIT_MIN": ""}), \
             mock.patch.object(llm.requests, "post", ai.post), mock.patch.object(llm.requests, "get", ai.get), \
             mock.patch.object(llm.time, "sleep", ai.sleep), mock.patch.object(llm, "_clock", lambda: ai.clock):
            answers, info = llm.run_batch([("site-0", {"about": "wings1.example"}), ("site-1", {"about": "wings2.example"})])
        self.assertEqual(llm.requests_made, before)   # scrape.py counts each site as it sets it aside
        self.assertEqual(answers, {"site-0": deals_text(1), "site-1": deals_text(2)})
        self.assertEqual(info, {"sent": 2, "seconds": 20, "gave_up": False, "no_answer": {}, "not_billed": [], "left": []})

    def test_the_daily_run_hands_the_two_github_variables_to_the_robot(self):
        workflow = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        step = workflow.split("- name: Scrape deals (daily)")[1].split("- name:")[0]
        for name in ("LLM_BATCH", "LLM_BATCH_WAIT_MIN"):
            self.assertIn(f"{name}: ${{{{ vars.{name} }}}}\n", step)
        # the test of cheaper settings is started by hand and sends one request at a time, whatever the variable says
        self.assertNotIn("LLM_BATCH", (ROOT / ".github" / "workflows" / "ai-settings-test.yml").read_text())

    def test_a_report_without_a_batch_has_no_batch_line(self):
        for report in ({}, {"ai_batch": None}, {"ai_batch": "yes"}, {"ai_batch": {"sent": 3}}):
            self.assertEqual(health.batch_lines(report), [])


if __name__ == "__main__":
    unittest.main()
