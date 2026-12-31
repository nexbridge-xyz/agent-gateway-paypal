"""Request shapes for the AI providers, checked without network access."""
import datetime as dt
import json
import unittest
from unittest import mock

from app import llm
from app.gateway import Gateway
from app.paypal import PayPalSimulated

TODAY = dt.date(2026, 11, 10)
START, END = dt.date(2026, 11, 20), dt.date(2026, 11, 22)
DRAFT = {"summary": "Up to $600.00 on trains and hotels.", "total_budget": 600, "auto_approve_limit": 150,
         "allowed_categories": ["rail", "hotel"], "max_purchases": 6, "valid_until": "2026-11-22",
         "trip": {"destination": "Osaka"}, "notes": []}


class FakeHTTP:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, headers, body, timeout=120):
        self.calls.append({"url": url, "headers": headers, "body": json.loads(json.dumps(body))})
        return self.replies.pop(0)


class AnthropicTest(unittest.TestCase):
    def setUp(self):
        self.ai = llm.AnthropicAI("test-key", "claude-sonnet-5-5")

    def test_label(self):
        self.assertEqual(self.ai.label, "Claude Sonnet 5.5")

    def test_draft_uses_structured_outputs(self):
        fake = FakeHTTP([{"stop_reason": "end_turn", "content": [
            {"type": "thinking", "thinking": ""}, {"type": "text", "text": json.dumps(DRAFT)}]}])
        with mock.patch.object(llm, "_http_json", fake):
            out = self.ai.draft_mandate("Book my Osaka trip", TODAY, START, END)
        self.assertEqual(out["total_budget"], 600)
        body = fake.calls[0]["body"]
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)
        self.assertEqual(body["output_config"]["effort"], "low")
        self.assertEqual(body["output_config"]["format"], {"type": "json_schema", "schema": llm.MANDATE_TOOL["schema"]})
        self.assertNotIn("thinking", body)
        self.assertNotIn("temperature", body)
        self.assertEqual(fake.calls[0]["headers"]["anthropic-version"], "2026-10-21")

    def test_agent_tools_are_strict_auto(self):
        fake = FakeHTTP([
            {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "t1", "name": "get_mandate", "input": {}}]},
            {"stop_reason": "end_turn", "content": [{"type": "text", "text": "All booked."}]},
        ])
        calls = []
        with mock.patch.object(llm, "_http_json", fake):
            final = self.ai.run_agent([], "Book it", lambda n, a: calls.append(n) or {"active": True}, lambda t: None)
        self.assertEqual(final, "All booked.")
        self.assertEqual(calls, ["get_mandate"])
        body = fake.calls[0]["body"]
        self.assertEqual(body["max_tokens"], 16000)
        self.assertEqual(body["tool_choice"], {"type": "auto"})
        self.assertTrue(all(t["strict"] is True for t in body["tools"]))
        self.assertEqual([t["name"] for t in body["tools"]], ["get_mandate", "search_inventory", "request_purchase"])
        # The assistant turn (with any thinking blocks) is sent back unchanged.
        self.assertEqual(fake.calls[1]["body"]["messages"][1]["content"][0]["type"], "tool_use")

    def test_max_tokens_is_an_error_not_done(self):
        fake = FakeHTTP([{"stop_reason": "max_tokens", "content": [
            {"type": "tool_use", "id": "t1", "name": "request_purchase", "input": {"sku": "R-1"}}]}])
        calls = []
        with mock.patch.object(llm, "_http_json", fake):
            with self.assertRaises(llm.AIError) as ctx:
                self.ai.run_agent([], "Book it", lambda n, a: calls.append(n), lambda t: None)
        self.assertIn("max_tokens", str(ctx.exception))
        self.assertEqual(calls, [])  # a truncated tool call is never run

    def test_gateway_shows_the_error(self):
        fake = FakeHTTP([{"stop_reason": "max_tokens", "content": []}])
        g = Gateway(PayPalSimulated(), self.ai, None)
        with mock.patch.object(llm, "_http_json", fake):
            g.start_agent("Book it")
            g.agent_thread.join(5)
        kinds = [(e["kind"], e.get("text", "")) for e in g.events_after(0)]
        self.assertTrue(any(k == "error" and "max_tokens" in t for k, t in kinds))
        self.assertFalse(any(k == "agent_text" for k, _ in kinds))

    def test_refusal(self):
        fake = FakeHTTP([{"stop_reason": "refusal", "content": []}])
        with mock.patch.object(llm, "_http_json", fake):
            with self.assertRaises(llm.AIError):
                self.ai.draft_mandate("x", TODAY, START, END)


def answer(*output, status="completed", **more):
    return dict({"status": status, "output": list(output)}, **more)


def function_call(name, arguments, call_id="c1"):
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}


def message(text):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


class GrokTest(unittest.TestCase):
    REASONING = {"type": "reasoning", "summary": [], "encrypted_content": "sealed"}

    def setUp(self):
        self.ai = llm.GrokAI("test-key")

    def run_agent(self, replies, call_tool=lambda n, a: {"active": True}, history=()):
        fake, said = FakeHTTP(replies), []
        with mock.patch.object(llm, "_http_json", fake):
            final = self.ai.run_agent(list(history), "Book it", call_tool, said.append)
        return final, said, fake.calls

    def test_label(self):
        self.assertEqual(self.ai.label, "Grok 4.7")

    def test_draft_names_the_tool(self):
        fake = FakeHTTP([answer(self.REASONING, function_call("propose_mandate", json.dumps(DRAFT)))])
        with mock.patch.object(llm, "_http_json", fake):
            out = self.ai.draft_mandate("Book my Osaka trip", TODAY, START, END)
        self.assertEqual(out["total_budget"], 600)
        call = fake.calls[0]
        self.assertEqual(call["url"], "https://api.grok.com/v1/responses")
        self.assertEqual(call["headers"], {"Authorization": "Bearer test-key"})
        self.assertEqual(call["body"]["tool_choice"], {"type": "function", "name": "propose_mandate"})
        self.assertEqual(call["body"]["tools"][0]["parameters"], llm.MANDATE_TOOL["schema"])

    def test_draft_without_usable_fields(self):
        for reply in (answer(message("I would rather talk.")), answer(function_call("propose_mandate", "{oops")),
                      answer(function_call("propose_mandate", "[1]"))):
            with mock.patch.object(llm, "_http_json", FakeHTTP([reply])):
                with self.assertRaises(llm.AIError):
                    self.ai.draft_mandate("x", TODAY, START, END)

    def test_agent_sends_everything_back_and_nothing_is_stored(self):
        first = [self.REASONING, message("Reading your mandate."), function_call("get_mandate", "{}")]
        final, said, calls = self.run_agent([answer(*first), answer(message("All booked."))],
                                            history=[{"role": "user", "text": "Hi"}])
        self.assertEqual((final, said), ("All booked.", ["Reading your mandate."]))
        for call in calls:
            self.assertIs(call["body"]["store"], False)
            self.assertEqual(call["body"]["include"], ["reasoning.encrypted_content"])
            self.assertNotIn("previous_response_id", call["body"])
        self.assertEqual([i["role"] for i in calls[0]["body"]["input"]], ["system", "user", "user"])
        self.assertEqual(calls[1]["body"]["input"][3:],
                         first + [{"type": "function_call_output", "call_id": "c1", "output": '{"active": true}'}])

    def test_every_call_of_a_round_gets_its_own_answer(self):
        two = answer(function_call("search_inventory", '{"category": "rail"}', "a"),
                     function_call("search_inventory", '{"category": "hotel"}', "b"))
        seen = []
        _, _, calls = self.run_agent([two, answer(message("Done."))], lambda n, a: seen.append(a["category"]) or a)
        self.assertEqual(seen, ["rail", "hotel"])
        self.assertEqual([(i["call_id"], i["output"]) for i in calls[1]["body"]["input"][-2:]],
                         [("a", '{"category": "rail"}'), ("b", '{"category": "hotel"}')])

    def test_broken_arguments_never_reach_the_gateway(self):
        ran = []
        _, _, calls = self.run_agent([answer(function_call("request_purchase", '{"sku": "R-1')), answer(message("Sorry."))],
                                     lambda n, a: ran.append(n))
        self.assertEqual(ran, [])
        self.assertIn("not valid JSON", calls[1]["body"]["input"][-1]["output"])

    def test_an_incomplete_reply_is_an_error_not_done(self):
        ran = []
        cut = answer(function_call("request_purchase", '{"sku": "R-1"}'), status="incomplete",
                     incomplete_details={"reason": "max_output_tokens"})
        with self.assertRaises(llm.AIError) as ctx:
            self.run_agent([cut], lambda n, a: ran.append(n))
        self.assertIn("max_output_tokens", str(ctx.exception))
        self.assertEqual(ran, [])

    def test_refusal(self):
        no = {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "No."}]}
        with self.assertRaises(llm.AIError):
            self.run_agent([answer(no)])

    def test_it_stops_after_the_last_round(self):
        final, _, calls = self.run_agent([answer(function_call("get_mandate", "{}")) for _ in range(llm.MAX_ROUNDS)])
        self.assertIn("I stopped after", final)
        self.assertEqual(len(calls), llm.MAX_ROUNDS)


class ProviderTest(unittest.TestCase):
    def test_the_first_key_that_is_set_decides(self):
        keys = {"XAI_API_KEY": "x", "ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o"}
        for kind in ("xai", "anthropic", "openai"):
            self.assertEqual(llm.from_env(keys).kind, kind)
            keys.pop(next(iter(keys)))
        self.assertEqual(llm.from_env(keys).kind, "scripted")
        self.assertEqual(llm.from_env({"XAI_API_KEY": "x"}, demo=True).kind, "scripted")

    def test_grok_settings(self):
        ai = llm.from_env({"XAI_API_KEY": "x", "XAI_MODEL": "grok-4.6", "XAI_BASE_URL": "https://example.invalid/v1/"})
        self.assertEqual((ai.model, ai.base, ai.label), ("grok-4.6", "https://example.invalid/v1", "Grok 4.6"))


class OpenAICompatTest(unittest.TestCase):
    def test_draft_named_tool_and_length(self):
        ai = llm.OpenAICompatAI("k", "some-model", "https://example.invalid/v1")
        fake = FakeHTTP([{"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"id": "c1", "function": {"name": "propose_mandate", "arguments": json.dumps(DRAFT)}}]}}]}])
        with mock.patch.object(llm, "_http_json", fake):
            self.assertEqual(ai.draft_mandate("x", TODAY, START, END)["max_purchases"], 6)
        self.assertEqual(fake.calls[0]["body"]["tool_choice"]["function"]["name"], "propose_mandate")
        fake = FakeHTTP([{"choices": [{"finish_reason": "length", "message": {"content": "cut"}}]}])
        with mock.patch.object(llm, "_http_json", fake):
            with self.assertRaises(llm.AIError):
                ai.run_agent([], "x", lambda n, a: {}, lambda t: None)


class PromptTest(unittest.TestCase):
    def test_the_model_is_told_not_to_retry_an_unknown_payment(self):
        tool = [t for t in llm.AGENT_TOOLS if t["name"] == "request_purchase"][0]
        for text in (llm.AGENT_SYSTEM, tool["description"]):
            self.assertIn("PAYMENT_UNKNOWN", text)
            self.assertIn("do not retry the item", text.lower())


class ScriptedDraftTest(unittest.TestCase):
    def test_parses_demo_instruction(self):
        d = llm.ScriptedAI(0).draft_mandate(
            "Book my Osaka trip, Nov 20–22. Up to $600 total, trains and hotels only. Ask me before anything over $150.",
            TODAY, START, END)
        self.assertEqual((d["total_budget"], d["auto_approve_limit"]), (600.0, 150.0))
        self.assertEqual(d["allowed_categories"], ["rail", "hotel"])
        self.assertEqual(d["valid_until"], "2026-11-22")
        self.assertIn("$600.00", d["summary"])

    def test_yen_and_no_limit(self):
        d = llm.ScriptedAI(0).draft_mandate("Hotels in Kyoto up to 30,000 yen.", TODAY, START, END)
        self.assertEqual(d["total_budget"], 200.0)
        self.assertEqual(d["auto_approve_limit"], 0)
        self.assertTrue(any("yen" in n for n in d["notes"]))


if __name__ == "__main__":
    unittest.main()
