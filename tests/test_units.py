"""Fast checks of single functions. No running platform is needed."""
import pytest

from gateway.cache import compare_questions, is_cacheable
from gateway.guardrails import as_conversation, check_json, shorten, split_text
from gateway.limits import Spend
from gateway.pipeline import YES_OR_NO, almost_out_of_budget, pick_variant
from gateway.providers import clean_usage, reply_seconds
from gateway.request_body import render
from gateway.streaming import StreamCleaner
from shared.money import nano_to_rupees, rupees_to_nano, token_cost_nano
from shared.pii import Redactor


@pytest.mark.parametrize("text", [
    "9876543210", "98765 43210", "98765-43210", "+91 98765 43210", "+91-9876543210", "919876543210", "09876543210",
    "(987) 654-3210", "987.654.3210", "a.b+c@tomato.co.in", "1234 5678 9012", "234567890123", "2345-6789-0123",
    "ABCDE1234F", "abcde1234f", "९८७६५४३२१०", "९८७६५ ४३२१०", "नौ आठ सात छह पांच चार तीन दो एक शून्य",
    "nau aath saat chhe paanch char teen do ek shunya", "98765  43210", "98765\u00a043210", "98765\n43210",
    "98765 \u2013 43210", "asha at example dot com", "asha [at] example.com", "asha(at)example(dot)co", "asha.k@okaxis",
    "ABCPE 1234 F", "ABCPE-1234-F", "2345  6789  0123", "nine eight seven six five four three two one zero",
    "00919876543210", "9 8 7 6 5 4 3 2 1 0", "022-24567890", "(0484) 234 5678", "９８７６５４３２１０", "௯௮௭௬௫௪௩௨௧௦",
    "98765\u200b43210"])
def test_personal_data_is_hidden(text):
    redactor = Redactor()
    clean = redactor.redact(f"Hello, it is {text}, thanks")
    assert text not in clean and redactor.counts, clean
    assert clean.startswith("Hello, it is [") and clean.endswith("], thanks"), clean


@pytest.mark.parametrize("text", [
    "Order 48213 cost 1500 rupees", "order 4821 a", "Pi is 3.1415926535", "From 2018 to 2022", "TMT-1001",
    "Add one two three four", "Pay ₹12,345.67 by 27/12/2026", "Version 1.2.3", "Unix time 1766780000",
    "Open from 0900 to 2100", "Agent 007 on 01-01-2026"])
def test_harmless_text_is_left_alone(text):
    assert Redactor().redact(text) == text


def test_same_value_gets_same_label():
    assert Redactor().redact("9876543210 and 98765 43210 and 9123456789") == "[PHONE_1] and [PHONE_1] and [PHONE_2]"


@pytest.mark.parametrize("first, second, verdict", [
    ("Is a refund allowed after 5 days?", "Is a refund allowed after 50 days?", "different"),
    ("Can I eat this if I am allergic to nuts?", "Can I eat this if I am not allergic to nuts?", "different"),
    ("Convert 10 USD to INR", "Convert 10 INR to USD", "different"),
    ("Revenue in the first quarter", "Revenue in the third quarter", "different"),
    ("Is the store open on Saturday?", "Is the store open on Sunday?", "unsure"),
    ("Is the store open?", "Is the store open on Sunday?", "unsure"),
    ("Convert 10 USD to INR", "Please convert 10 INR to USD", "different"),
    ("How do I get from Pune to Goa?", "How can I get from Goa to Pune?", "different"),
    ("Convert -40 Celsius to Fahrenheit", "Convert 40 Celsius to Fahrenheit", "different"),
    ("What is 10/2?", "What is 10-2?", "different"), ("What is 10 / 2?", "What is 10/2?", "same"),
    ("What is x - y?", "What is x / y?", "unsure"), ("Explain Windows", "Explain window", "unsure"),
    ("When was Mahatma Gandhi born?", "Where was Mahatma Gandhi born?", "unsure"),
    ("What is machine learning?", "Explain machine learning", "unsure"),
    ("Explain vitamin A", "Explain vitamin", "unsure"),
    ("What is the capital of France?", "Please, what is capital of France", "same"),
    ("क्या रिफंड मिलेगा", "क्या रिफंड नहीं मिलेगा", "different")])
def test_look_alike_questions(first, second, verdict):
    assert compare_questions(first, second) == verdict == compare_questions(second, first)


@pytest.mark.parametrize("reply, verdict", [
    ("YES", "yes"), ("no.", "no"), (" **No**, it is not", "no"), ("not sure", None), ("nothing", None), ("yesterday", None),
    ("I think yes", None), ("", None)])
def test_only_a_whole_word_is_a_verdict(reply, verdict):
    found = YES_OR_NO.match(reply)
    assert (found.group(1).lower() if found else None) == verdict


@pytest.mark.parametrize("body, has_pii, expected", [
    ({"messages": [{"role": "user", "content": "What is a dosa?"}]}, False, True),
    ({"messages": [{"role": "user", "content": "What is a dosa?"}]}, True, False),
    ({"messages": [{"role": "user", "content": "What is the weather today?"}]}, False, False),
    ({"messages": [{"role": "user", "content": "What is a dosa?"}], "tools": [{}]}, False, False)])
def test_what_may_be_cached(body, has_pii, expected):
    assert is_cacheable(body, has_pii) is expected


def test_money_never_drifts():
    assert rupees_to_nano(0.1) + rupees_to_nano(0.2) == rupees_to_nano(0.3)
    assert nano_to_rupees(rupees_to_nano(12.345678)) == 12.345678
    assert token_cost_nano(1_000_000, 0, "0.10", "0.30") == rupees_to_nano(9.295)


@pytest.mark.parametrize("text, problem", [
    ('{"a": 1}', False), ('```json\n{"a": 1}\n```', False), ('{"a": "x"}', True), ("not json", True), ("", True)])
def test_json_check(text, problem):
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    assert (check_json(text, schema)[1] is not None) is problem


def test_long_text_keeps_both_ends():
    text = "start " + "x" * 50_000 + " end"
    pieces = shorten(split_text(text))
    assert "start" in pieces[0] and "end" in pieces[-1] and len(pieces) == 12
    conversation = as_conversation([{"role": "user", "content": text}])
    assert "start" in conversation and conversation.endswith("end") and len(conversation) < 21_000


def test_prompt_variables():
    assert render("Hi {{name}}, {{ name }}!", {"name": "Asha"}) == "Hi Asha, Asha!"
    with pytest.raises(Exception, match="city"):
        render("{{city}}", {})


def test_usage_counts_hidden_thinking_tokens():
    usage = clean_usage({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40}, {}, "")
    assert usage["completion_tokens"] == 30
    assert clean_usage(None, {"messages": []}, "hello")["estimated"] is True


def test_missing_tool_call_index_is_added():
    cleaner = StreamCleaner("x", "m")
    chunk = {"choices": [{"delta": {"tool_calls": [{"id": "1", "function": {"name": "f"}}]}}]}
    assert cleaner.clean(chunk)["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
    assert cleaner.clean({"choices": [{"delta": {}, "finish_reason": "stop"}]})["choices"][0]["finish_reason"] == "tool_calls"


def test_ab_split_is_steady_and_fair():
    route = {"name": "r", "ab_percent_b": 30}
    sides = [pick_variant(route, f"user-{number}") for number in range(2000)]
    assert sides == [pick_variant(route, f"user-{number}") for number in range(2000)]
    assert 0.25 < sides.count("B") / 2000 < 0.35


def test_cache_is_skipped_near_the_limit():
    team = {"budget_nano": 100, "token_budget": None}
    assert almost_out_of_budget(team, Spend(60, 0), (50, 10)) and not almost_out_of_budget(team, Spend(10, 0), (50, 10))


@pytest.mark.parametrize("fields, seconds", [({"max_tokens": 30}, 9), ({"max_completion_tokens": 300}, 18), ({}, 42), ({"max_tokens": 9000}, 45)])
def test_short_answers_get_a_short_time_limit(fields, seconds):
    assert round(reply_seconds(fields)) == seconds
