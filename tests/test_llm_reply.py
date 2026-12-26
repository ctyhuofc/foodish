"""An AI reply we can't read must be an error (deals kept, retried), never "no deals" (pipeline/llm.py)."""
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


class TokensUsed(unittest.TestCase):
    """What each reply cost is kept (llm.tokens_used), so the Summary can say it in tokens and dollars."""
    def ask(self, body, provider="anthropic"):
        """One request, with the provider's reply faked -> the tokens it added to the count."""
        before = dict(llm.tokens_used)
        reply = mock.Mock(status_code=200, json=lambda: body)
        env = {"LLM_PROVIDER": provider, "LLM_API_KEY": "k", "LLM_MODEL": "m", "LLM_BASE_URL": "https://ai.example/v1"}
        with mock.patch.dict("os.environ", env), mock.patch.object(llm.requests, "post", return_value=reply) as post, \
             mock.patch.object(llm.time, "sleep"):
            try:
                llm.extract_deals("A", "https://a.ca", "text")
            except llm.LLMError:
                pass
        self.sent = [c.kwargs["json"] for c in post.call_args_list]
        return {k: llm.tokens_used[k] - before[k] for k in before}

    def test_a_reply_says_what_it_used_and_thinking_is_part_of_output(self):
        used = self.ask({"content": [{"type": "text", "text": '{"deals": []}'}],
                         "usage": {"input_tokens": 3200, "output_tokens": 900, "output_tokens_details": {"thinking_tokens": 600},
                                   "cache_creation_input_tokens": 10, "cache_read_input_tokens": 5}})
        self.assertEqual(used, {"input": 3215, "output": 900, "thinking": 600})

    def test_a_reply_without_usage_or_with_odd_values_adds_nothing(self):
        text = [{"type": "text", "text": '{"deals": []}'}]
        for usage in ({}, {"usage": None}, {"usage": "lots"}, {"usage": {"input_tokens": "many", "output_tokens": 1.5,
                                                                         "output_tokens_details": "none"}}):
            self.assertEqual(self.ask({"content": text, **usage}), {"input": 0, "output": 0, "thinking": 0}, usage)

    def test_an_unreadable_reply_was_still_billed(self):
        used = self.ask({"content": [{"type": "text", "text": "cut off {"}], "usage": {"input_tokens": 100, "output_tokens": 6000}})
        self.assertEqual(used, {"input": 200, "output": 12000, "thinking": 0})  # asked twice, billed twice

    def test_the_openai_compatible_shape(self):
        used = self.ask({"choices": [{"message": {"content": '{"deals": []}'}}],
                         "usage": {"prompt_tokens": 3000, "completion_tokens": 200}}, provider="openai-compatible")
        self.assertEqual(used, {"input": 3000, "output": 200, "thinking": 0})

    def test_what_is_sent_to_the_ai_is_as_before(self):
        self.ask({"content": [{"type": "text", "text": '{"deals": []}'}]})
        self.assertEqual({k: v for k, v in self.sent[0].items() if k != "messages"}, {"model": "m", "max_tokens": 6000})
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "anthropic", "LLM_MODEL": ""}):
            self.assertEqual(llm.model(), "claude-haiku-5-5")  # the name the report files the tokens under
        with mock.patch.dict("os.environ", {"LLM_PROVIDER": "openai-compatible", "LLM_MODEL": "grok-4"}):
            self.assertEqual(llm.model(), "grok-4")
