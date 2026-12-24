"""Asking OpenStreetMap for a city's restaurants when its servers are full or broken (pipeline/discover.py).

20 Dec 2026: the main server was full and the backup sent a web page instead of data, so Edmonton's
weekly list wasn't refreshed. A failed server is now followed by the next one straight away, an answer
that isn't a real list counts as a failure, and a city that fails is tried once more after the others."""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import discover  # noqa: E402

BBOX = (53.39, -113.72, 53.72, -113.27)
PLACE = {"type": "node", "id": 1, "lat": 53.5, "lon": -113.5, "tags": {"name": "Wing Place", "amenity": "pub"}}


class Answer:
    """What a server sent back: a status code and either JSON or a web page."""
    def __init__(self, status=200, body=None, html=False):
        self.status_code, self._body, self._html = status, body, html

    def json(self):
        if self._html:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._body


GOOD = Answer(body={"elements": [PLACE]})
FULL = Answer(status=502)
WEB_PAGE = Answer(html=True)
TIMED_OUT = Answer(body={"elements": [], "remark": 'runtime error: Query timed out in "query" at line 3 after 181 seconds.'})


def dated(days_ago):
    """A good answer whose copy of the map was last brought up to date this many days ago."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))
    return Answer(body={"osm3s": {"timestamp_osm_base": stamp}, "elements": [PLACE]})


def asked(post):
    return [call.args[0] for call in post.call_args_list]


class Fetch(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.patch.object(discover.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)

    def post(self, *answers):
        return mock.patch.object(discover.requests, "post", side_effect=list(answers)).start()

    def test_there_are_two_servers_run_by_different_people(self):
        hosts = {discover.urlparse(u).netloc for u in discover.OVERPASS}
        self.assertGreaterEqual(len(hosts), 2)

    def test_a_full_server_is_followed_by_the_next_one_without_waiting(self):
        post = self.post(FULL, GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])
        self.assertEqual(asked(post), discover.OVERPASS[:2])
        self.sleep.assert_not_called()

    def test_a_web_page_instead_of_data_counts_as_a_failure(self):
        post = self.post(WEB_PAGE, GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])
        self.assertEqual(post.call_count, 2)

    def test_a_server_that_ran_out_of_time_is_not_taken_for_an_empty_city(self):
        self.post(TIMED_OUT, GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])

    def test_a_connection_that_drops_counts_as_a_failure(self):
        self.post(ConnectionError("reset"), GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])

    def test_every_server_is_asked_again_after_a_wait(self):
        n = len(discover.OVERPASS)
        post = self.post(*[FULL] * n, GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])
        self.assertEqual(post.call_count, n + 1)
        self.sleep.assert_called_once_with(discover.ROUND_WAIT)

    def test_when_nothing_answers_the_error_names_each_server_and_its_problem(self):
        n = len(discover.OVERPASS)
        post = self.post(*([FULL] + [WEB_PAGE] * (n - 1)) * discover.ROUNDS)
        with self.assertRaises(RuntimeError) as failed:
            discover.fetch(BBOX)
        self.assertEqual(post.call_count, n * discover.ROUNDS)
        message = str(failed.exception)
        self.assertIn("overpass-api.de: HTTP 502", message)
        self.assertIn("sent an error page instead of data", message)
        self.assertNotIn("Expecting value", message)

    def test_a_server_whose_copy_of_the_map_is_weeks_old_counts_as_a_failure(self):
        # 14 and 20 Dec 2026: the main server was full and the backup's map was weeks behind, so closed
        # places came back as open and the newest ones were marked missing.
        post = self.post(FULL, dated(45), GOOD)
        self.assertEqual(discover.fetch(BBOX), [PLACE])
        self.assertEqual(post.call_count, 3)

    def test_when_the_only_answer_is_weeks_old_the_error_says_how_old(self):
        n = len(discover.OVERPASS)
        self.post(*([FULL] + [dated(45)] * (n - 1)) * discover.ROUNDS)
        with self.assertRaises(RuntimeError) as failed:
            discover.fetch(BBOX)
        self.assertIn("its copy of the map is 45 days old", str(failed.exception))

    def test_a_copy_of_the_map_a_few_days_old_is_still_newer_than_last_weeks_list(self):
        self.post(dated(3))
        self.assertEqual(discover.fetch(BBOX), [PLACE])

    def test_an_answer_with_no_date_or_an_unreadable_one_is_accepted(self):
        self.post(GOOD, Answer(body={"osm3s": {"timestamp_osm_base": "soon"}, "elements": [PLACE]}))
        self.assertEqual(discover.fetch(BBOX), [PLACE])
        self.assertEqual(discover.fetch(BBOX), [PLACE])


class DiscoverAll(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.patch.object(discover.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)
        self.cities = [SimpleNamespace(name=n) for n in ("Edmonton", "Vancouver", "Toronto")]

    def run_with(self, failures: dict):
        """failures: city name -> how many times discovery fails for it before working."""
        tried = []

        def one(city):
            tried.append(city.name)
            if failures.get(city.name, 0) > 0:
                failures[city.name] -= 1
                raise RuntimeError("OpenStreetMap (Overpass) didn't answer")

        with mock.patch.object(discover, "discover", side_effect=one), mock.patch("builtins.print"):
            return discover.discover_all(self.cities), tried

    def test_nothing_fails_nothing_is_retried(self):
        failed, tried = self.run_with({})
        self.assertEqual((failed, tried), ([], ["Edmonton", "Vancouver", "Toronto"]))
        self.sleep.assert_not_called()

    def test_a_city_that_fails_is_tried_once_more_after_the_others(self):
        failed, tried = self.run_with({"Edmonton": 1})
        self.assertEqual(failed, [])
        self.assertEqual(tried, ["Edmonton", "Vancouver", "Toronto", "Edmonton"])
        self.sleep.assert_called_once_with(discover.SECOND_TRY_WAIT)

    def test_a_city_that_fails_twice_is_reported_and_the_others_still_finish(self):
        failed, tried = self.run_with({"Vancouver": 2})
        self.assertEqual(failed, ["Vancouver"])
        self.assertEqual(tried, ["Edmonton", "Vancouver", "Toronto", "Vancouver"])


if __name__ == "__main__":
    unittest.main()
