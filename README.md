# Tomato AI Platform

**Live:** https://tomato-gateway-ai.duckdns.org (refund agent: [/agent](https://tomato-gateway-ai.duckdns.org/agent))

One OpenAI-compatible address for all of Tomato's teams. It chooses the model, survives a provider outage, enforces budgets in
rupees, hides personal data, reuses safe answers, and records every request that has a valid key. A refund agent runs on it as proof.

How it works and why: [ARCHITECTURE.md](ARCHITECTURE.md).

## Run it

You need Docker, and a key for at least two providers.

```bash
cp .env.example .env      # fill in the provider keys and the secrets
docker compose up -d --build
```

Every line of [.env.example](.env.example) says what it is for. Use `openssl rand -hex 24` for each secret. For a public
server, set `SITE_ADDRESS` to your domain and open ports 80 and 443. HTTPS is then set up by itself.

| Page | Address |
|---|---|
| Admin site | `/` |
| Refund agent | `/agent` |
| API | `/v1/chat/completions` |
| MCP server | `/mcp` |

## Test logins

| For | Value |
|---|---|
| Admin site | user `reviewer`, password `tomato-review` |
| MCP server (read-only) | header `Authorization: Bearer tomato-mcp-readonly` |
| API key | `curl -X POST <address>/api/eval/team` returns a new team's key |

These are public on purpose. A reviewer can use every page and create teams, routes, prompts and evals. Only the admin can change
what other visitors depend on: the platform's own teams and routes, teams from the test hook, and the refund agent's live prompt.

## Try it

```bash
URL=https://tomato-gateway-ai.duckdns.org
KEY=$(curl -s -X POST $URL/api/eval/team -H "Content-Type: application/json" \
      -d '{"rpm": 60, "budget_inr": 5, "blocked_topics": ["cricket betting"]}' | cut -d'"' -f4)

# A normal request. Add "stream": true to get it word by word.
curl -i $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"model": "auto", "messages": [{"role": "user", "content": "What is a dosa?"}]}'

# Pretend that one provider is down. Names come from GET /api/eval/providers.
curl -i $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -H "X-Tomato-Chaos: fail-provider=cloudflare" \
     -d '{"model": "auto", "messages": [{"role": "user", "content": "What is an idli?"}]}'
```

Any OpenAI SDK works: set `base_url` to `<address>/v1`. `GET /v1/usage` shows what the team has spent, and `POST /v1/feedback`
with `{"trace_id": "...", "score": 1}` (or `-1`) adds a thumbs up or down to the A/B report.

| Response header | Meaning |
|---|---|
| `X-Tomato-Trace-Id` | Paste it on the Traces page to see everything about this request |
| `X-Tomato-Provider`, `X-Tomato-Model` | Who answered |
| `X-Tomato-Fallback` | `true` if another provider was tried first |
| `X-Tomato-Cache` | `hit`, `semantic_hit`, `miss` or `bypass` |
| `X-Tomato-Cost-INR` | Cost in rupees (not on streams, because headers are sent before the cost is known) |

| Request header or field | Meaning |
|---|---|
| `"model"` | A route (`support-chat`, `bulk-summaries`, `careful-answers`), a model name, or anything else for the team's policy |
| `"prompt": {"name", "variables", "version"}` | Use a prompt from the registry. Without a version, the live one is used. |
| `X-Tomato-Cache: off` | Do not use the cache for this request |
| `X-Tomato-Session-Id` | Groups the traces of one chat |
| `"user"` | Decides the side of an A/B test, so one person always sees the same model |
| `X-Tomato-Chaos: invalid-json` | Damage the first JSON reply, to see the repair work |

## Feature status

All of these are built. G2 meets its speed target only in part. 270 tests cover them with fake providers. The 21 checks of `scripts/verify_live.py` also pass with real
providers on the live link (Cloudflare, Gemini and Groq, 27 December 2026).

| | Feature | Where to see it |
|---|---|---|
| M1 | Chat completions, streaming, tool calls, each team with its own keys | `gateway/providers.py`, `gateway/streaming.py` |
| M2 | Three policies, retry with backoff, fallback, circuit breaker | Dashboard → Providers, any trace → "What the gateway tried" |
| M3 | Token and rupee budgets per team, requests per minute per key | Teams page, `GET /v1/usage` |
| M4 | Semantic cache with threshold, lifetime, team isolation, hit rate | Dashboard, Teams → settings |
| M5 | Personal data hidden, blocked topics, JSON schema with one repair | Traces → "Personal data hidden" |
| M6 | Prompt versions, datasets, comparison runs, promotion | Prompts and Evals pages |
| M7 | One trace per request, p50 and p95, error rate, spend by team | Dashboard and Traces pages |
| M8 | Refund agent with four tools on a mock orders database | `/agent` |
| G1 | Admin site for teams, keys, budgets and policies | `/` |
| G2 | Load test with 50 streams. Under 50 ms on a laptop without the cache, not on the small live server | Below |
| G3 | Shadow traffic with a comparison report | Routes page |
| Bonus | MCP server, A/B routing with live metrics, personal data in Hindi | `/mcp`, Routes page, `shared/pii.py` |

## A real prompt comparison

The `refund-classifier` prompt on the 20 messages of `refund-intents`, with real models. This is run 1 on the live Evals page:

| Prompt | Model | Correct | p50 | Cost of 20 answers |
|---|---|---|---|---|
| v1 | gemma-4-26b | 95% | 422 ms | ₹0.011 |
| v1 | gpt-oss-20b | 85% | 460 ms | ₹0.060 |
| v2 | gemma-4-26b | 100% | 466 ms | ₹0.029 |
| v2 | gpt-oss-20b | 95% | 510 ms | ₹0.097 |

v2 explains each label. It is more accurate and costs more, because the prompt is longer. 20 messages are enough to see a
trend, and too few to be sure of its size: an earlier run gave v2 100% on both models.

## Load test

50 streams at the same time, 500 requests in each scenario, two runs in a row. The fake provider sends its first word after 300 to
500 ms and one more every 30 ms. Overhead is the total time minus the time spent waiting for the provider. The target is a p95
under 50 ms.

| Scenario | Overhead p95, run 1 | Run 2 | Errors |
|---|---|---|---|
| Cache off | 24.6 ms | 22.4 ms | 0 |
| Cache on, every question new | 42.6 ms | 53.1 ms | 0 |
| Cache on and blocked topics | 66.1 ms | 92.7 ms | 0 |

Measured on a laptop (Ryzen 5 4600H, power-saving mode, Docker Desktop) that also runs the fake provider, the test client and all
other services. The gateway alone is on target, and with the cache it is close. Blocked topics miss it here: they are a safety rule,
so the gateway never skips that check, and it means an embedding and a second model call for each request.

**On the live server the target is missed.** It has 2 shared processors (Google Cloud e2-standard-2), and during this test they also
ran the test client, the fake provider, a second copy of every service and the live site:

| Scenario | Overhead p95, run 1 | Run 2 | Errors |
|---|---|---|---|
| Cache off | 248.1 ms | 445.1 ms | 0 |
| Cache on, every question new | 575.3 ms | 555.7 ms | 0 |
| Cache on and blocked topics | 827.8 ms | 890.7 ms | 0 |

The code is the same, so we think the processors are the limit. We have not yet proved it with a larger server. No request failed.

What helped most, measured before and after: the first version was at 264 ms with the cache off. Running the gateway as two
processes lowered the three scenarios from 51, 90 and 262 ms to 32, 49 and 68 ms. The other steps are in the git history.

```bash
docker compose -p tomato-test -f docker-compose.test.yml up -d --build
docker run --rm --network tomato-test_default -v "$PWD:/app:ro" tomato-platform python -m scripts.load_test
```

## Tests

```bash
docker compose -p tomato-test -f docker-compose.test.yml up -d --build
sh scripts/run_tests.sh                               # 270 tests, about a minute
python -m scripts.verify_live https://your-address    # checks every point of the brief on a live address
```

The tests use fake providers, so they are free and can trigger every kind of failure. `verify_live` uses only the public address.

## Folders

| Folder | What is in it |
|---|---|
| `gateway/` | The hot path. Start with `ChatPipeline.handle()` in `pipeline.py`. |
| `control/` | Admin API and site, test hooks, MCP server |
| `workers/` | Trace worker and eval worker |
| `agent/` | Refund agent |
| `shared/` | Settings, money, keys, personal data |
| `db/` | Tables and starting data |
| `scripts/`, `tests/` | Load test, live checker, fake provider, tests |

## AI usage log

This project was built with Claude Code (Claude Opus 5.6), which wrote most of the code, the tests and these documents.

| Step | What AI did | How it was checked |
|---|---|---|
| Plan | Compared designs, tools and free providers | A second AI reviewer found 12 problems in the plan, all handled before coding |
| Cache | First idea was a similarity threshold | A measurement showed that opposite questions score 0.99, so the design changed |
| Code | Wrote the services | 270 tests with fake providers, 21 checks with real ones |
| Attack | One AI agent reviewed the code, another used the platform as a strict judge | Each listed 15 problems. The fixes are in the history, and `tests/test_judge_findings.py` and `tests/test_hostile_input.py` guard them |
| Second review | ChatGPT read the brief and the code, and listed 32 findings | The ones that looked serious were tried on a running copy. Four bugs and four mistakes in these documents were fixed, each bug with a test |
| Admin site | A separate AI agent wrote the pages | Reviewed for unsafe HTML, used in a real browser |
| Speed | Found and fixed slow spots | Load test before and after each change |

Mistakes the AI made, and what found them:

- After a prompt was promoted, the cache still served the old version's answer. Found by a test.
- The circuit breaker opened too slowly after a lot of healthy traffic. Found by a test.
- Each cache search converted the question's vector again for every stored row: 97 ms instead of 2 ms with 1000 rows. Found by
  timing each step under load.
- Gemma was listed as a model without hidden thinking. It used all its tokens for thinking and returned nothing. Found by the
  first call to the real model.
- The cache never kept answers that were cut off by `max_tokens`, so short limits made it useless. Found with real providers.
- A slow topic check blocked a harmless question. Found with real providers. Now a second provider is asked.
- One 12 MB message froze the gateway for everyone. Found by the AI judge.
- Half an emoji in one message stopped all traces. Found by the AI judge.
- The cache served "Pune to Goa" for "Goa to Pune". Found by the AI code reviewer.
- After a setting was changed, one request in a busy gateway could still use the old one. Found by a test written for the fix.
