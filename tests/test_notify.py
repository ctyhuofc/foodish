"""Daily alerts (pipeline/notify.py): only deals still on or still to come today count, and one bad
sign-up (junk keys, a stranger's server, a server that never answers) can't stop everyone else's alert."""
import base64
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import deal_state as ds  # noqa: E402

try:
    import notify  # noqa: E402  (needs pywebpush, installed by pipeline/requirements.txt)
    import requests  # noqa: E402
    from cryptography.hazmat.primitives import serialization  # noqa: E402
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
except ImportError:
    # On a computer without the alert packages these tests are skipped. On GitHub that would be a silent
    # hole (every alert test "passing" by not running), so there a missing package is an error.
    if os.environ.get("CI"):
        raise
    notify = None

TOKEN = "secret-admin-token-for-tests"


@unittest.skipUnless(notify, "pywebpush isn't installed (pip install -r pipeline/requirements.txt)")
class StillToCome(unittest.TestCase):
    def test_evening_alert(self):
        wed = 3
        deals = [
            {"id": "lunch", "days": [wed], "start": "11:00", "end": "14:00"},
            {"id": "happy", "days": [wed], "start": "17:00", "end": "21:00"},
            {"id": "late", "days": [wed], "start": "21:00", "end": "23:00"},
            {"id": "allday", "days": [wed], "start": None, "end": None},
            {"id": "thursday", "days": [4], "start": None, "end": None},
        ]
        at = ds.Moment("2026-11-18", wed, 19 * 60 + 30)
        self.assertEqual([d["id"] for d in notify.still_to_come(deals, at)], ["happy", "late", "allday"])


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def fake_keys():
    """Made-up browser keys of the real shape: a fresh P-256 public key (65 bytes) and 16 random bytes."""
    pub = ec.generate_private_key(ec.SECP256R1()).public_key()
    raw = pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {"p256dh": b64url(raw), "auth": b64url(os.urandom(16))}


def sub(endpoint, lat=53.544, lng=-113.491, keys=None):
    return {"subscription": {"endpoint": endpoint, "keys": keys or fake_keys()}, "lat": lat, "lng": lng,
            "radius_km": 5, "categories": []}


FCM = "https://fcm.googleapis.com/fcm/send/"


@unittest.skipUnless(notify, "pywebpush isn't installed (pip install -r pipeline/requirements.txt)")
class OnlyTheseKinds(unittest.TestCase):
    """alert_for() and the "only these kinds" box. The same cases as wantedKind in tests/app-state.test.mjs:
    the app's "near a deal" alerts must read the box the same way."""

    def alert(self, kinds, categories):
        places = {"r1": {"id": "r1", "name": "Wing Shack", "lat": 53.545, "lng": -113.49}}
        deal = {"id": "d1", "title": "Tonight's special", "restaurant_ids": ["r1"], "categories": categories}
        return notify.alert_for({**sub(FCM + "a"), "categories": kinds}, [deal], places, "2026-12-23")

    def test_no_kinds_means_every_kind(self):
        self.assertIsNotNone(self.alert([], ["wings"]))
        self.assertIsNotNone(self.alert([], None))
        self.assertIsNotNone(self.alert(["."], ["wings"]))  # only punctuation: nothing listed

    def test_the_exact_word_still_works(self):
        self.assertIsNotNone(self.alert(["wings", "burgers"], ["happy hour", "wings"]))
        self.assertIsNone(self.alert(["wings"], ["happy hour"]))
        self.assertIsNone(self.alert(["wings"], None))

    def test_a_kind_typed_the_everyday_way_still_counts(self):
        # each of these used to match nothing: the switch showed on and no daily alert was ever sent
        for typed, category in (("burger", "burgers"), ("taco", "tacos"), ("happy hours", "happy hour"),
                                ("happy hour.", "happy hour")):
            with self.subTest(typed):
                self.assertIsNotNone(self.alert([typed], ["drinks", category]))

    def test_but_not_a_word_inside_another(self):
        self.assertIsNone(self.alert(["tea"], ["steak"]))
        self.assertIsNone(self.alert(["beer"], ["drinks"]))  # another word altogether still matches nothing
        self.assertIsNone(self.alert(["wings"], [""]))


@unittest.skipUnless(notify, "pywebpush isn't installed (pip install -r pipeline/requirements.txt)")
class SendLoop(unittest.TestCase):
    """main() with the network faked: the worker's /subscriptions reply, /unsubscribe calls and webpush()."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.deals_file = Path(tmp.name) / "deals.json"
        self.write_deals([{"id": "r1", "name": "Wing Shack", "lat": 53.545, "lng": -113.49}],
                         [{"id": "d1", "title": "Wing night", "restaurant_ids": ["r1"]}])
        city = SimpleNamespace(deals=self.deals_file, timezone="America/Edmonton")
        self.sent_note = Path(tmp.name) / "alerts_sent.json"  # never the real data/alerts_sent.json
        for p in (mock.patch.object(notify.cities, "all_cities", return_value=[city]),
                  mock.patch.object(notify.cities, "ALERTS_SENT", self.sent_note),
                  mock.patch.object(notify, "still_to_come", side_effect=lambda deals, now: deals),
                  mock.patch.object(notify, "API", "https://api.example.test"),
                  mock.patch.object(notify, "AUTH", {"Authorization": f"Bearer {TOKEN}"}),
                  mock.patch.object(notify, "LIST_WAIT", 0),
                  mock.patch.dict(os.environ, {"VAPID_PRIVATE_KEY": "fake-vapid-key"})):
            p.start()
            self.addCleanup(p.stop)

    def write_deals(self, restaurants, deals):
        self.deals_file.write_text(json.dumps({"restaurants": restaurants, "deals": deals}))

    def run_main(self, reply, webpush=None):
        """Runs main(); returns (printed text, the fake webpush, the fake requests.post)."""
        r = mock.Mock(status_code=200)
        r.json.return_value = reply
        r.raise_for_status.return_value = None
        push = webpush or mock.Mock()
        out = io.StringIO()
        with mock.patch.object(notify.requests, "get", return_value=r), \
                mock.patch.object(notify.requests, "post") as post, \
                mock.patch.object(notify, "webpush", push), redirect_stdout(out):
            notify.main()
        return out.getvalue(), push, post

    def run_pages(self, answers, webpush=None):
        """Runs main() against a service that gives these answers to GET /subscriptions, one per request:
        a list or dict is sent as JSON, a number is that error status, an exception is a network failure.
        Returns (printed text, the fake webpush, the fake requests.get, the fake requests.post)."""
        def reply(answer):
            if isinstance(answer, Exception):
                raise answer
            r = mock.Mock(status_code=answer if isinstance(answer, int) else 200, headers={"Authorization": f"Bearer {TOKEN}"})
            if isinstance(answer, int):
                r.raise_for_status.side_effect = requests.HTTPError(f"{answer} Error", response=r)
            else:
                r.raise_for_status.return_value = None
                r.json.return_value = answer
            return r
        left = list(answers)
        get = mock.Mock(side_effect=lambda *a, **kw: reply(left.pop(0)))
        push = webpush or mock.Mock()
        out = io.StringIO()
        with mock.patch.object(notify.requests, "get", get), mock.patch.object(notify.requests, "post") as post, \
                mock.patch.object(notify, "webpush", push), redirect_stdout(out):
            notify.main()
        return out.getvalue(), push, get, post

    def fail_for(self, bad_endpoint, exc):
        """A fake webpush that raises `exc` for one subscriber and works for the rest."""
        def push(info, *a, **kw):
            if info["endpoint"] == bad_endpoint:
                raise exc
        return mock.Mock(side_effect=push)

    def test_junk_keys_mid_list_dont_stop_the_others(self):
        subs = [sub(FCM + "a"), sub(FCM + "b"), sub(FCM + "c")]
        out, push, _ = self.run_main(subs, self.fail_for(FCM + "b", ValueError("Could not deserialize key data")))
        self.assertEqual(push.call_count, 3)
        self.assertIn("2 alerts sent", out)
        self.assertIn("1 failed (ValueError 1)", out)
        self.assertNotIn("fcm.googleapis.com", out)  # endpoints are personal data: never in the log

    def test_network_errors_dont_stop_the_others(self):
        for exc in (requests.ConnectionError("refused"), requests.Timeout("slow")):
            with self.subTest(type(exc).__name__):
                subs = [sub(FCM + "a"), sub(FCM + "b"), sub(FCM + "c")]
                out, _, _ = self.run_main(subs, self.fail_for(FCM + "a", exc))
                self.assertIn("2 alerts sent", out)
                self.assertIn(f"({type(exc).__name__} 1)", out)

    def test_timeout_is_passed_to_webpush(self):
        _, push, _ = self.run_main([sub(FCM + "a")])
        self.assertEqual(push.call_args.kwargs["timeout"], 10)

    def test_stored_junk_is_skipped_and_removed(self):
        bad = [sub("https://attacker.example/x"), sub("https://fcm.googleapis.com.evil.ca/x"),
               sub("http://fcm.googleapis.com/x"), sub(FCM + "short-keys", keys={"p256dh": "AAAA", "auth": "AAAA"})]
        out, push, post = self.run_main(bad + [sub(FCM + "ok")])
        self.assertEqual([c.args[0]["endpoint"] for c in push.call_args_list], [FCM + "ok"])
        removed = [c.kwargs["json"]["endpoint"] for c in post.call_args_list]
        self.assertEqual(removed, [b["subscription"]["endpoint"] for b in bad])
        self.assertIn("4 skipped", out)

    def test_failed_cleanup_doesnt_stop_the_run(self):
        r = mock.Mock(status_code=200)
        r.json.return_value = [sub("https://attacker.example/x"), sub(FCM + "ok")]
        with mock.patch.object(notify.requests, "get", return_value=r), \
                mock.patch.object(notify.requests, "post", side_effect=requests.ConnectionError("down")), \
                mock.patch.object(notify, "webpush") as push, redirect_stdout(io.StringIO()):
            notify.main()
        self.assertEqual(push.call_count, 1)

    def test_bad_location_is_skipped(self):
        out, push, _ = self.run_main([sub(FCM + "a", lat="53.5"), sub(FCM + "b", lat=None), sub(FCM + "c")])
        self.assertEqual(push.call_count, 1)
        self.assertIn("2 skipped", out)

    def test_expired_sign_ups_are_still_removed(self):
        gone = notify.WebPushException("Push failed: 410", response=mock.Mock(status_code=410))
        out, _, post = self.run_main([sub(FCM + "a"), sub(FCM + "b")], self.fail_for(FCM + "a", gone))
        self.assertEqual([c.kwargs["json"]["endpoint"] for c in post.call_args_list], [FCM + "a"])
        self.assertIn("1 alerts sent · 1 expired removed", out)

    def test_first_restaurant_missing(self):
        """A deal whose first place isn't in the list uses the nearest place that is."""
        self.write_deals([{"id": "r2", "name": "Taco Spot", "lat": 53.545, "lng": -113.49}],
                         [{"id": "d1", "title": "Taco Tuesday", "restaurant_ids": ["gone", "r2"]}])
        _, push, _ = self.run_main([sub(FCM + "a")])
        self.assertEqual(json.loads(push.call_args.args[1])["body"], "Taco Tuesday at Taco Spot")

    def test_reply_that_isnt_a_list_stops_with_one_line(self):
        with self.assertRaises(SystemExit) as e:
            self.run_main({"error": "not found"})
        self.assertIn("didn't send a list", str(e.exception.code))
        self.assertNotIn(TOKEN, str(e.exception.code))

    def test_refused_reply_stops_with_one_line(self):
        r = mock.Mock(status_code=401, headers={"Authorization": f"Bearer {TOKEN}"})
        r.raise_for_status.side_effect = requests.HTTPError("401 Client Error", response=r)
        with mock.patch.object(notify.requests, "get", return_value=r), self.assertRaises(SystemExit) as e:
            notify.main()
        self.assertIn("401", str(e.exception.code))
        self.assertNotIn(TOKEN, str(e.exception.code))

    def test_run_is_red_only_when_nothing_could_be_sent(self):
        with self.assertRaises(SystemExit):
            self.run_main([sub(FCM + "a")], mock.Mock(side_effect=requests.Timeout("slow")))
        self.run_main([sub(FCM + "a"), sub(FCM + "b")], self.fail_for(FCM + "a", requests.Timeout("slow")))  # no exit
        self.run_main([sub("https://attacker.example/x")])  # only junk: nothing to send, not red

    def test_stops_when_out_of_time(self):
        with mock.patch.object(notify, "BUDGET", -1), self.assertRaises(SystemExit):
            self.run_main([sub(FCM + "a"), sub(FCM + "b")])

    # ---- reading the sign-up list from the alerts service (worker/worker.js) ----
    def test_follows_the_pages_to_the_end(self):
        pages = [{"subscriptions": [sub(FCM + "a"), sub(FCM + "b")], "cursor": "p2"},
                 {"subscriptions": [sub(FCM + "c")], "cursor": "p3"},
                 {"subscriptions": [sub(FCM + "d")], "cursor": None}]
        out, push, get, _ = self.run_pages(pages)
        self.assertEqual([c.args[0]["endpoint"] for c in push.call_args_list], [FCM + x for x in "abcd"])
        self.assertIn("4 subscribers · 4 alerts sent", out)
        self.assertNotIn("couldn't be read", out)
        self.assertEqual([c.kwargs["params"] for c in get.call_args_list],
                         [{"paged": "1"}, {"paged": "1", "cursor": "p2"}, {"paged": "1", "cursor": "p3"}])
        self.assertTrue(all(c.args[0].endswith("/subscriptions") and c.kwargs["headers"] == notify.AUTH for c in get.call_args_list))

    def test_a_service_from_before_pages_still_works(self):
        """Merging changes this file at once; the service only changes when it's set up again."""
        out, push, get, _ = self.run_pages([[sub(FCM + "a"), sub(FCM + "b")]])
        self.assertEqual(push.call_count, 2)
        self.assertEqual(get.call_count, 1)
        self.assertTrue(self.sent_note.exists())

    def test_a_passing_problem_is_tried_again(self):
        for hiccup in (503, 500, 429, 400, requests.ConnectionError("reset"), requests.Timeout("slow")):
            with self.subTest(str(hiccup)), mock.patch.object(notify.time, "sleep") as wait:
                out, push, get, _ = self.run_pages([hiccup, hiccup, {"subscriptions": [sub(FCM + "a")], "cursor": None}])
                self.assertEqual(push.call_count, 1)
                self.assertEqual(wait.call_count, 2)

    def test_the_services_own_trouble_isnt_blamed_on_the_password(self):
        with self.assertRaises(SystemExit) as e:
            self.run_pages([503, 503, 503])
        said = str(e.exception.code)
        self.assertIn("503", said)
        self.assertIn("problem of its own", said)
        self.assertNotIn("check ADMIN_TOKEN", said)
        self.assertNotIn(TOKEN, said)
        self.assertFalse(self.sent_note.exists())  # the backup run tries again

    def test_a_wrong_password_is_said_once_and_not_retried(self):
        for code in (401, 403, 404):
            with self.subTest(code), self.assertRaises(SystemExit) as e:
                self.run_pages([code])  # a second request would fail this test: there is no second answer
            self.assertIn(f"said {code} (check ADMIN_TOKEN and API_URL)", str(e.exception.code))
            self.assertNotIn(TOKEN, str(e.exception.code))

    def test_an_older_service_saying_400_gets_the_fix(self):
        with self.assertRaises(SystemExit) as e:
            self.run_pages([400, 400, 400])
        self.assertIn("Set up alerts service", str(e.exception.code))

    def test_a_later_page_failing_doesnt_cost_the_first_pages_their_alert(self):
        out, push, get, _ = self.run_pages([{"subscriptions": [sub(FCM + "a"), sub(FCM + "b")], "cursor": "p2"}, 503, 503, 503])
        self.assertEqual(push.call_count, 2)
        self.assertIn("2 alerts sent", out)
        self.assertIn("the rest of the sign-up list couldn't be read", out)
        self.assertIn("::warning", out)
        self.assertNotIn(TOKEN, out)
        self.assertTrue(self.sent_note.exists())  # something was sent: today's alerts count as done

    def test_part_of_the_list_and_nothing_sent_isnt_a_finished_day(self):
        far = sub(FCM + "a", lat=10.0, lng=10.0)  # nobody near a deal in the part that was read
        for rest in ([503, 503, 503], [{"oops": 1}], [{"subscriptions": "nope", "cursor": None}]):
            with self.subTest(str(rest)), self.assertRaises(SystemExit):
                self.run_pages([{"subscriptions": [far], "cursor": "p2"}, *rest])
            self.assertFalse(self.sent_note.exists())

    def test_a_cursor_going_round_in_circles_stops(self):
        loop = {"subscriptions": [sub(FCM + "a")], "cursor": "same"}
        out, push, get, _ = self.run_pages([loop, loop, loop, loop])
        self.assertEqual(get.call_count, 2)
        self.assertIn("couldn't be read", out)
        with mock.patch.object(notify, "MAX_PAGES", 3):  # and a list that never ends stops too
            endless = [{"subscriptions": [sub(FCM + str(i))], "cursor": f"c{i}"} for i in range(10)]
            out, push, get, _ = self.run_pages(endless)
        self.assertEqual(get.call_count, 3)

    def test_asks_for_pages_the_way_the_service_reads_them(self):
        """Two files, two languages: the words they pass each other are checked here."""
        js = (ROOT / "worker" / "worker.js").read_text()
        for said in ('searchParams.get("paged")', 'searchParams.get("cursor")', 'env.SUBS, "subscriptions")', "cursor: page.cursor"):
            self.assertIn(said, js)
        _, _, get, _ = self.run_pages([{"subscriptions": [], "cursor": "next"}, {"subscriptions": [], "cursor": None}])
        self.assertEqual(set(get.call_args_list[1].kwargs["params"]), {"paged", "cursor"})

    def test_clean_up_goes_with_the_admin_password(self):
        """The service limits how many removals one sender may ask for in an hour, except with the password."""
        gone = notify.WebPushException("Push failed: 410", response=mock.Mock(status_code=410))
        _, _, post = self.run_main([sub(FCM + "a"), sub("https://attacker.example/x")], self.fail_for(FCM + "a", gone))
        self.assertEqual(post.call_count, 2)
        for c in post.call_args_list:
            self.assertEqual(c.kwargs["headers"], notify.AUTH)

    # ---- the note the backup run reads, so nobody is alerted twice (pipeline/plan.py) ----
    def test_a_finished_send_is_noted(self):
        import datetime as dt
        self.run_main([sub(FCM + "a"), sub(FCM + "b")])
        note = json.loads(self.sent_note.read_text())
        self.assertEqual(set(note), {"about", "sent_at"})
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(note["sent_at"])
        self.assertLess(abs(age.total_seconds()), 60)
        self.assertEqual(list(self.sent_note.parent.glob(".*.tmp")), [])  # no half-written file left behind

    def test_the_note_names_nobody(self):
        """The repo is public: only the time is written, never an endpoint or how many people signed up."""
        self.run_main([sub(FCM + "a"), sub(FCM + "b"), sub(FCM + "c")])
        text = self.sent_note.read_text()
        self.assertNotIn("fcm", text)
        self.assertEqual(set(json.loads(text)), {"about", "sent_at"})

    def test_a_day_with_nobody_to_alert_still_counts_as_done(self):
        for subs in ([], [sub(FCM + "a", lat=0.0, lng=0.0)], [sub("https://attacker.example/x")]):
            self.sent_note.unlink(missing_ok=True)
            self.run_main(subs)
            self.assertTrue(self.sent_note.exists(), subs)

    def test_one_failure_among_successes_still_counts_as_done(self):
        self.run_main([sub(FCM + "a"), sub(FCM + "b")], self.fail_for(FCM + "a", requests.Timeout("slow")))
        self.assertTrue(self.sent_note.exists())

    def test_no_note_when_nothing_could_be_sent(self):
        """Then the backup run must try again."""
        with self.assertRaises(SystemExit):  # every push failed
            self.run_main([sub(FCM + "a")], mock.Mock(side_effect=requests.Timeout("slow")))
        self.assertFalse(self.sent_note.exists())
        with self.assertRaises(SystemExit):  # the alerts service didn't answer properly
            self.run_main({"error": "not found"})
        self.assertFalse(self.sent_note.exists())
        with mock.patch.object(notify, "BUDGET", -1), self.assertRaises(SystemExit):  # out of time before the first
            self.run_main([sub(FCM + "a")])
        self.assertFalse(self.sent_note.exists())

    def test_no_note_when_alerts_arent_set_up(self):
        with mock.patch.object(notify, "API", ""), redirect_stdout(io.StringIO()):
            notify.main()
        self.assertFalse(self.sent_note.exists())

    def test_the_backup_run_reads_the_note_and_stays_quiet(self):
        import datetime as dt
        import plan
        cron = next(c for c, role in plan.SCHEDULES.items() if role == plan.NOTIFY)
        at = dt.datetime(2026, 12, 21, 21, 45, 40, tzinfo=dt.timezone.utc)   # the exact 3:45 pm trigger
        late = dt.datetime(2026, 12, 22, 0, 42, tzinfo=dt.timezone.utc)      # GitHub's own run, 6:42 pm
        with mock.patch.object(plan.cities, "ALERTS_SENT", self.sent_note):
            before = plan.decide("schedule", cron, **plan._alert_facts(cron, late))
            notify.note_sent(at)
            after = plan.decide("schedule", cron, **plan._alert_facts(cron, late))
            next_day = plan.decide("schedule", cron, **plan._alert_facts(cron, late + dt.timedelta(days=1)))
        self.assertTrue(before.notify)
        self.assertFalse(after.notify)
        self.assertIn("already went out", after.why)
        self.assertTrue(next_day.notify)  # yesterday's note doesn't silence today's backup


@unittest.skipUnless(notify, "pywebpush isn't installed (pip install -r pipeline/requirements.txt)")
class GoodSubscription(unittest.TestCase):
    def test_real_browser_shapes(self):
        for e in (FCM + "abc:APA91b", "https://updates.push.services.mozilla.com/wpush/v2/gAAAA",
                  "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB", "https://web.push.apple.com/QGuQyavXut"):
            with self.subTest(e):
                self.assertTrue(notify.good_subscription({"endpoint": e, "keys": fake_keys()}))

    def test_padded_and_plain_base64_keys(self):
        k = fake_keys()
        std = {n: base64.b64encode(unb64(v)).decode() for n, v in k.items()}
        self.assertTrue(notify.good_subscription({"endpoint": FCM + "a", "keys": std}))

    def test_rejected(self):
        k = fake_keys()
        for e in ("http://fcm.googleapis.com/x", "https://fcm.googleapis.com.evil.ca/x", "https://evilfcm.googleapis.com/x",
                  "https://a@fcm.googleapis.com/x", "https://fcm.googleapis.com:8443/x", "https://fcm.googleapis.com\\@evil.ca/x",
                  "https://push.apple.com.evil.ca/x", "https://10.0.0.1/x", "https://fcm.googleapis.com/" + "a" * 1000):
            with self.subTest(e):
                self.assertFalse(notify.good_subscription({"endpoint": e, "keys": k}))
        off_curve = bytearray(unb64(k["p256dh"]))
        off_curve[40] ^= 1
        for keys in ({"p256dh": k["p256dh"]}, {"p256dh": k["p256dh"], "auth": 5}, {"p256dh": "AAAA", "auth": k["auth"]},
                     {"p256dh": k["p256dh"], "auth": b64url(os.urandom(17))}, {"p256dh": b64url(bytes(off_curve)), "auth": k["auth"]}):
            with self.subTest(keys):
                self.assertFalse(notify.good_subscription({"endpoint": FCM + "a", "keys": keys}))

    def test_same_push_services_as_the_worker(self):
        js = (ROOT / "worker" / "worker.js").read_text()
        for name in ("PUSH_HOSTS", "PUSH_HOST_ENDINGS"):
            m = re.search(rf"const {name} = (\[[^\]]*\]);", js)
            self.assertEqual(json.loads(m.group(1)), getattr(notify, name), f"{name} differs in worker/worker.js")


if __name__ == "__main__":
    unittest.main()
