"""An AI reply we can't read must be an error (deals kept, retried), never "no deals" (pipeline/llm.py)."""
import datetime as dt
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import llm  # noqa: E402


class ParseReply(unittest.TestCase):
    def test_real_empty_answer_is_no_deals(self):
        self.assertEqual(llm.parse_reply('{"deals": []}'), [])

    def test_deals_are_read_even_with_text_around_them(self):
        self.assertEqual(llm.parse_reply('Here you go:\n{"deals": [{"title": "Wing night"}]}'), [{"title": "Wing night"}])

    def test_unreadable_replies_are_errors(self):
        for out in ["", "Sorry, I can't help", '{"deals": [{"title": "Wing', '{"result": []}', '{"deals": "none"}', None]:
            with self.assertRaises(llm.LLMError, msg=repr(out)):
                llm.parse_reply(out)


class ExtractDeals(unittest.TestCase):
    def run_with(self, replies):
        calls = iter(replies)
        def fake(prompt):
            r = next(calls)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "anthropic"}), \
             mock.patch.object(llm, "_call_anthropic", fake), mock.patch.object(llm.time, "sleep"):
            return llm.extract_deals("A", "https://a.ca", "text")

    def test_one_unreadable_reply_is_retried(self):
        self.assertEqual(self.run_with(["cut off {", '{"deals": []}']), [])

    def test_two_unreadable_replies_raise(self):
        with self.assertRaises(llm.LLMError):
            self.run_with(["cut off {", "still cut off {"])

    def test_busy_three_times_raises_instead_of_returning_no_deals(self):
        busy = llm.LLMError("HTTP 529 overloaded")
        busy.status = 529
        with self.assertRaises(llm.LLMError):
            self.run_with([busy, busy, busy])


NO_SWITCHES = {"LLM_EFFORT": "", "LLM_THINKING": "", "LLM_CACHE": ""}
NOTHING_USED = {prefix + kind: 0 for prefix in ("", "batch_") for kind in llm.TOKEN_KINDS}


class TokensUsed(unittest.TestCase):
    """What each reply cost is kept (llm.tokens_used), so the Summary can say it in tokens and dollars."""
    def ask(self, body, provider="anthropic"):
        """One request, with the provider's reply faked -> the tokens it added to the count (only the kinds it added to)."""
        before = dict(llm.tokens_used)
        reply = mock.Mock(status_code=200, json=lambda: body)
        env = {"LLM_PROVIDER": provider, "LLM_API_KEY": "k", "LLM_MODEL": "m", "LLM_BASE_URL": "https://ai.example/v1", **NO_SWITCHES}
        with mock.patch.dict("os.environ", env), mock.patch.object(llm.requests, "post", return_value=reply) as post, \
             mock.patch.object(llm.time, "sleep"):
            try:
                llm.extract_deals("A", "https://a.ca", "text")
            except llm.LLMError:
                pass
        self.sent = [c.kwargs["json"] for c in post.call_args_list]
        return {k: llm.tokens_used[k] - before[k] for k in before if llm.tokens_used[k] != before[k]}

    def test_every_kind_is_counted_on_its_own_and_thinking_is_part_of_output(self):
        self.assertEqual(llm.tokens_used.keys(), NOTHING_USED.keys())
        used = self.ask({"content": [{"type": "text", "text": '{"deals": []}'}],
                         "usage": {"input_tokens": 3200, "output_tokens": 900, "output_tokens_details": {"thinking_tokens": 600},
                                   "cache_creation_input_tokens": 1300, "cache_read_input_tokens": 5}})
        self.assertEqual(used, {"input": 3200, "cache_write": 1300, "cache_read": 5, "output": 900, "thinking": 600})

    def test_a_later_read_finds_the_instructions_in_the_cache(self):
        used = self.ask({"content": [{"type": "text", "text": '{"deals": []}'}],
                         "usage": {"input_tokens": 3000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1300,
                                   "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
                                   "output_tokens": 150, "output_tokens_details": {"thinking_tokens": 0}}})
        self.assertEqual(used, {"input": 3000, "cache_read": 1300, "output": 150})

    def test_a_reply_from_a_batch_is_counted_apart(self):
        before = dict(llm.tokens_used)
        llm.count_anthropic_reply({"usage": {"input_tokens": 3000, "cache_read_input_tokens": 1300, "output_tokens": 900,
                                             "output_tokens_details": {"thinking_tokens": 600}}}, batch=True)
        self.assertEqual({k: llm.tokens_used[k] - before[k] for k in before if llm.tokens_used[k] != before[k]},
                         {"batch_input": 3000, "batch_cache_read": 1300, "batch_output": 900, "batch_thinking": 600})

    def test_a_reply_without_usage_or_with_odd_values_adds_nothing(self):
        text = [{"type": "text", "text": '{"deals": []}'}]
        for usage in ({}, {"usage": None}, {"usage": "lots"}, {"usage": {"input_tokens": "many", "output_tokens": 1.5, "cache_read_input_tokens": True,
                                                                         "cache_creation_input_tokens": -4, "output_tokens_details": "none"}}):
            self.assertEqual(self.ask({"content": text, **usage}), {}, usage)

    def test_an_unreadable_reply_was_still_billed(self):
        used = self.ask({"content": [{"type": "text", "text": "cut off {"}], "usage": {"input_tokens": 100, "output_tokens": 6000}})
        self.assertEqual(used, {"input": 200, "output": 12000})  # asked twice, billed twice

    def test_the_openai_compatible_shape(self):
        used = self.ask({"choices": [{"message": {"content": '{"deals": []}'}}],
                         "usage": {"prompt_tokens": 3000, "completion_tokens": 200}}, provider="openai-compatible")
        self.assertEqual(used, {"input": 3000, "output": 200})

    def test_the_name_the_tokens_are_filed_under(self):
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "anthropic", "LLM_MODEL": ""}):
            self.assertEqual(llm.model(), "claude-haiku-5-5")
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "openai-compatible", "LLM_MODEL": "grok-4"}):
            self.assertEqual(llm.model(), "grok-4")


class CheaperReads(unittest.TestCase):
    """LLM_EFFORT, LLM_THINKING and LLM_CACHE: each changes only its own part of the request, and nothing when not set."""
    ASK = ("Joe's Wings", "https://joes.example/", "### PAGE: https://joes.example/\nWing Wednesday: 59¢ wings {all day}")
    WHERE = {"city": "Toronto", "region": "Ontario"}

    def setUp(self):
        llm._noted.clear()

    def sent(self, provider="anthropic", model="", **switches):
        """What one read sends: (the JSON body, the address and headers it goes to, what was printed)."""
        body = {"content": [{"type": "text", "text": '{"deals": []}'}], "choices": [{"message": {"content": '{"deals": []}'}}]}
        env = {"LLM_PROVIDER": provider, "LLM_API_KEY": "k", "LLM_MODEL": model, "LLM_BASE_URL": "https://ai.example/v1",
               **NO_SWITCHES, **switches}
        with mock.patch.dict("os.environ", env), mock.patch("builtins.print") as said, \
             mock.patch.object(llm.requests, "post", return_value=mock.Mock(status_code=200, json=lambda: body)) as post:
            self.assertEqual(llm.extract_deals(*self.ASK, **self.WHERE), [])
            if provider == "anthropic":
                self.assertEqual(post.call_args.kwargs["json"], llm.request_body(*self.ASK, **self.WHERE))  # one function builds it
        self.said = [" ".join(map(str, c.args)) for c in said.call_args_list]
        return post.call_args.kwargs["json"], (post.call_args.args, post.call_args.kwargs["headers"])

    def todays_prompt(self):
        return llm.PROMPT.format(today=dt.date.today().isoformat(), name=self.ASK[0], url=self.ASK[1], text=self.ASK[2],
                                 categories=", ".join(llm.CATEGORIES), **self.WHERE)

    def as_always(self, model="claude-haiku-5-5"):
        return {"model": model, "max_tokens": 6000, "messages": [{"role": "user", "content": self.todays_prompt()}]}

    def test_with_nothing_set_the_request_is_byte_for_byte_what_it_was(self):
        for env in ({}, {"LLM_EFFORT": " ", "LLM_THINKING": "", "LLM_CACHE": ""}):
            body, where = self.sent(**env)
            self.assertEqual(json.dumps(body), json.dumps(self.as_always()))   # the same keys in the same order, too
            self.assertEqual(where, (("https://api.anthropic.com/v1/messages",),
                                     {"x-api-key": "k", "anthropic-version": "2023-06-01", "content-type": "application/json"}))
            self.assertEqual(self.said, [])
        self.assertEqual(json.dumps(self.sent(model="another-model")[0]), json.dumps(self.as_always("another-model")))

    def test_the_switches_never_set_at_all_is_the_same(self):
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "anthropic", "LLM_MODEL": ""}):
            for name in NO_SWITCHES:
                llm.os.environ.pop(name, None)
            self.assertEqual(json.dumps(llm.request_body(*self.ASK, **self.WHERE)), json.dumps(self.as_always()))
            self.assertEqual(llm.switches(), {"effort": None, "thinking_off": False, "cache": False})

    def test_effort_adds_only_the_effort(self):
        for level in ("low", "medium", "high"):
            body, _ = self.sent(LLM_EFFORT=level)
            self.assertEqual(body, {**self.as_always(), "output_config": {"effort": level}})
        self.assertEqual(self.sent(LLM_EFFORT=" Low ")[0]["output_config"], {"effort": "low"})

    def test_thinking_off_adds_only_that(self):
        self.assertEqual(self.sent(LLM_THINKING="off")[0], {**self.as_always(), "thinking": {"type": "disabled"}})

    def test_cache_moves_the_instructions_and_changes_no_words(self):
        body, _ = self.sent(LLM_CACHE="1")
        self.assertEqual(list(body), ["model", "max_tokens", "system", "messages"])
        self.assertEqual({k: body[k] for k in ("model", "max_tokens")}, {"model": "claude-haiku-5-5", "max_tokens": 6000})
        (fixed,), (message,) = body["system"], body["messages"]
        self.assertEqual({k: v for k, v in fixed.items() if k != "text"}, {"type": "text", "cache_control": {"type": "ephemeral"}})
        self.assertEqual(message["role"], "user")
        about = message["content"]
        self.assertEqual(about, f"Restaurant: {self.ASK[0]}\nWebsite: {self.ASK[1]}\n\nWEBSITE TEXT:\n{self.ASK[2]}\n")
        # the instructions are today's prompt with the restaurant's two places taken out, and not a word more or less
        whole = self.todays_prompt()
        without = whole.replace(f"\nRestaurant: {self.ASK[0]}\nWebsite: {self.ASK[1]}\n", "").replace(f"\nWEBSITE TEXT:\n{self.ASK[2]}\n", "")
        self.assertEqual(fixed["text"], without)
        self.assertEqual(sorted(filter(None, whole.split("\n"))), sorted(filter(None, (fixed["text"] + about).split("\n"))))
        self.assertTrue(fixed["text"].startswith("You extract restaurant DEALS for a deals app in Toronto, Ontario. Today is "))
        self.assertTrue(fixed["text"].endswith('"quote": "the exact words from the text this deal is based on"\n}]}\n'))
        for word in ("Joe", "joes.example", "wings {all day}"):
            self.assertNotIn(word, fixed["text"])
        self.assertGreater(len(fixed["text"]), 4 * 512)  # the provider only keeps a part of 512 tokens or more

    def test_the_cached_part_is_the_same_for_every_restaurant_of_a_city_on_one_day(self):
        with mock.patch.dict("os.environ", {**NO_SWITCHES, "LLM_CACHE": "1", "LLM_PROVIDER": "anthropic"}):
            a = llm.request_body("Joe's Wings", "https://joes.example/", "Wing Wednesday", **self.WHERE)
            b = llm.request_body("Pho {Hoa}", "https://pho.example/", "Happy hour 3-6pm {x}", **self.WHERE)
            other_city = llm.request_body("Joe's Wings", "https://joes.example/", "Wing Wednesday", city="Edmonton", region="Alberta")
        self.assertEqual(a["system"], b["system"])
        self.assertNotEqual(a["messages"], b["messages"])
        self.assertNotEqual(a["system"], other_city["system"])
        self.assertIn("Pho {Hoa}", b["messages"][0]["content"])   # curly brackets on a website are left as they are

    def test_all_three_together(self):
        body, _ = self.sent(LLM_EFFORT="low", LLM_THINKING="off", LLM_CACHE="1")
        self.assertEqual(list(body), ["model", "max_tokens", "system", "messages", "output_config", "thinking"])
        self.assertEqual((body["output_config"], body["thinking"]), ({"effort": "low"}, {"type": "disabled"}))

    def test_an_unknown_value_is_as_if_not_set_and_is_said_once(self):
        odd = {"LLM_EFFORT": "max", "LLM_THINKING": "on", "LLM_CACHE": "yes"}
        body, _ = self.sent(**odd)
        self.assertEqual(json.dumps(body), json.dumps(self.as_always()))
        self.assertEqual(len(self.said), 3)
        for name, value in odd.items():
            self.assertEqual(len([line for line in self.said if name in line and repr(value) in line and "not set" in line]), 1, name)
        self.assertEqual(json.dumps(self.sent(**odd)[0]), json.dumps(self.as_always()))
        self.assertEqual(self.said, [])   # the second read of the run doesn't say it again

    def test_the_other_kind_of_provider_ignores_all_three(self):
        body, where = self.sent(provider="openai-compatible", model="grok-4", LLM_EFFORT="low", LLM_THINKING="off", LLM_CACHE="1")
        self.assertEqual(json.dumps(body), json.dumps({"model": "grok-4", "temperature": 0, "max_tokens": 2000,
                                                       "response_format": {"type": "json_object"},
                                                       "messages": [{"role": "user", "content": self.todays_prompt()}]}))
        self.assertEqual(where[0], ("https://ai.example/v1/chat/completions",))

    def test_if_the_instructions_lose_their_cut_marks_nothing_is_cached(self):
        with mock.patch.object(llm, "PROMPT", llm.PROMPT.replace("WEBSITE TEXT:", "THE TEXT:")):
            self.assertIsNone(llm.split_prompt())
            body, _ = self.sent(LLM_CACHE="1")
        self.assertEqual(list(body), ["model", "max_tokens", "messages"])

    def test_the_daily_run_hands_the_three_github_variables_to_the_robot(self):
        workflow = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "daily.yml").read_text()
        step = workflow.split("- name: Scrape deals (daily)")[1].split("- name:")[0]
        for name in NO_SWITCHES:
            self.assertIn(f"{name}: ${{{{ vars.{name} }}}}\n", step)
