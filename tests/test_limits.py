"""M3: request limits and budgets."""
import time
from concurrent.futures import ThreadPoolExecutor

import openai
import pytest

from tests.helpers import chat, new_key, sdk, usage


@pytest.mark.parametrize("at_once", [1, 8])
def test_exactly_five_per_minute(at_once):
    key = new_key(rpm=5)
    with ThreadPoolExecutor(at_once) as pool:
        replies = list(pool.map(lambda n: chat(key, f"Q{n}"), range(8)))
    assert sorted(reply.status_code for reply in replies) == [200] * 5 + [429] * 3
    refused = next(reply for reply in replies if reply.status_code == 429)
    assert refused.json()["error"]["code"] == "rate_limit_exceeded" and 1 <= int(refused.headers["Retry-After"]) <= 60


def test_openai_library_shows_the_429_at_once():
    client, started = sdk(new_key(rpm=1)), time.monotonic()
    client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "one"}])
    with pytest.raises(openai.RateLimitError):
        client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "two"}])
    assert time.monotonic() - started < 5


def test_zero_budget_means_nothing():
    reply = chat(new_key(budget_inr=0))
    assert reply.status_code == 429 and reply.json()["error"]["code"] == "budget_exceeded"


@pytest.mark.parametrize("text", ["the same question", "question {}"])
def test_small_budget_runs_out(text):
    """Also when one question is repeated, although cached replies are free."""
    key = new_key(budget_inr=0.002)
    codes = [chat(key, text.format(number)).status_code for number in range(15)]
    assert codes[0] == 200 and codes[-1] == 429 and codes == sorted(codes)


def test_parallel_requests_cannot_overspend():
    key = new_key(budget_inr=0.002)
    with ThreadPoolExecutor(30) as pool:
        list(pool.map(lambda n: chat(key, f"Q{n}"), range(60)))
    assert usage(key)["cost_inr"] <= 0.002 + 0.0005  # at most one call above the limit


def test_cost_uses_the_price_list():
    key = new_key()
    reply = chat(key, model="mock-large")
    assert float(reply.headers["X-Tomato-Cost-INR"]) == pytest.approx((11 * 1.00 + 7 * 3.00) / 1e6 * 92.95, abs=1e-6)
    assert usage(key)["cost_inr"] == pytest.approx((11 * 1.00 + 7 * 3.00) / 1e6 * 92.95, rel=1e-6)
