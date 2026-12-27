# Architecture

Tomato's 40 teams call one address instead of five providers. That address decides who may ask, what it may cost,
which model answers, and what to do when a provider is down. Everything else happens after the caller has the answer.

## The services

```mermaid
flowchart LR
    apps[Team apps] -->|/v1/*| caddy[Caddy<br/>HTTPS]
    people[Admins and reviewers] --> caddy
    caddy --> gateway[Gateway<br/>data plane]
    caddy --> control[Control plane<br/>admin site, test hooks, MCP]
    caddy --> agent[Refund agent]
    agent -->|like any other team| gateway

    gateway --> providers[LLM providers<br/>Cloudflare, Gemini, Sarvam, Groq]
    gateway <-->|limits, budgets, breaker,<br/>exact cache, settings| redis[(Redis)]
    gateway <-->|similar questions,<br/>settings on a miss| postgres[(Postgres<br/>+ pgvector)]

    gateway -.->|traces, shadow jobs| streams[[Redis Streams]]
    control -.->|eval jobs| streams
    streams -.-> tracer[Trace worker] -.-> postgres
    streams -.-> evaluator[Eval worker] -.->|calls models| gateway
    control --> postgres
```

Solid lines are on the path of a request. Dotted lines happen later.

| Service | Job | If it stops |
|---|---|---|
| `gateway` | The OpenAI-compatible API, in two processes. The only service that holds provider keys. | Requests fail. If one process stops, the other answers. |
| `control` | Admin site, `/api/eval/*` hooks, MCP server | Requests keep working, settings cannot be changed |
| `trace-worker` | Moves traces and usage from Redis to Postgres | Reports are late. Redis keeps about the last 20,000 traces, so a long stop loses the oldest. Usage totals are kept |
| `eval-worker` | Prompt evals, shadow comparisons, a little demo traffic | Evals wait in the queue |
| `agent` | Refund agent with four tools | Only the agent stops |
| `redis` | Limits, budgets, breaker, exact cache, queues | Limits fall back to each process, budgets are not enforced, traces wait in the gateway's memory |
| `postgres` | Everything that must last | Known keys keep working from cached settings for up to 5 minutes, similar-question lookups are skipped |

All five Python services use one image. `docker-compose.yml` chooses which program each container runs.

## The life of a request, and where the hot path ends

Read `ChatPipeline.handle()` in [gateway/pipeline.py](gateway/pipeline.py). It is this list:

1. Find the team by the hash of its key.
2. Check the key's requests per minute.
3. Check the team's budget and the platform's daily cap. Steps 2 and 3 are one trip to Redis.
4. Read the body and fill in a prompt from the registry, if one is named.
5. Replace personal data, before anything else sees the text.
6. Check blocked topics.
7. Choose the route and order the models by policy.
8. Look in the cache.
9. Reserve the estimated cost.
10. Call the first healthy one, with retry and fallback.
11. If a JSON schema was asked for, check the reply and repair it once.
12. Replace the reserved estimate with the real cost.
13. Put the trace in a queue in memory.

**The hot path ends at step 13**, at `self.background.publish("traces", ...)`. That call only adds to a queue in memory.
A separate task sends the queue to Redis, and the trace worker writes to Postgres. If Redis is away, the task keeps trying
and the queue holds 10,000 traces. After that new traces are dropped and counted in `/healthz`. A request is never delayed by
its trace.

**Two processes.** One Python process uses one processor core, so 50 streams wait for each other. The gateway runs two, and
everything they must agree on (limits, budgets, breaker, settings) is in Redis. In a test we killed one process and froze the
other: of 80 health checks one failed, and both were replaced within seconds.

**A busy gateway does less optional work.** With more than 10 requests open, a process starts one embedding at a time and waits at
most 20 ms for it. Without the embedding, the cache only finds questions with exactly the same words, and blocked topics are
all checked by a model. So a stream is not held back, and no safety check is skipped. We give up some cache savings at peak.

## Decisions worth questioning

### Routing and the circuit breaker

A policy sorts the models: `cheapest` by list price, `fastest` by a moving average of measured latency, `best_quality`
by a score in the `models` table. The averages for the first word, a full reply and a one-word check are kept apart, because
a model that is quick with one word can be slow with a long answer. A provider that is close to its own rate limit moves to
the end. If the caller names a model, that model goes first and the policy sorts the others.

Each call to a model tries a provider at most twice, with a random wait between tries, and then moves to the next provider.
Timeouts are not retried on the same provider, because the caller has already waited. One request can need several calls:
the answer, one JSON repair, and the yes-or-no checks for topics and the cache.

**How long we wait.** We cannot see a full reply growing. So its limit is 8 seconds plus the time a slow model needs for the
length that was asked for, up to 45 seconds. In our tests a few 20-word answers hung for 22 seconds, while 1,000 honest tokens
need 30. One fixed limit cannot separate the two. For streams we wait 10 seconds for the first real text before we answer the
caller. Until then we can still change provider. After that we cannot, so a stream that breaks in the middle ends with a clear
error event.

The breaker ([gateway/breaker.py](gateway/breaker.py)) is one per provider and lives in Redis, so all gateways agree:

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: 5 failures in 30 s that are at least half of all calls,<br/>or 10 failures in a row
    open --> half_open: after 20 s
    half_open --> closed: the one test call works
    half_open --> open: it fails, and the wait doubles (up to 5 min)
```

- The second rule for opening exists because of a test. After a lot of healthy traffic, a provider that suddenly died
  needed too many failures to reach half of all calls.
- A 400 or an empty answer does not count. The provider did reply, so it is not down.
- A stream that breaks after its first word does count, although the first word was a success.
- The chaos header uses a separate breaker for each team. Otherwise one team's test would switch a provider off for all.

### Budgets under parallel requests

"Read the total, compare, then add" lets 50 parallel requests all pass the check. So a Redis script reserves the
estimated cost first, and Redis runs scripts one at a time. When the reply arrives, the estimate is replaced by the
provider's own token count. A reservation expires after 120 seconds, so a crashed gateway cannot block a team.

Money is stored as whole numbers (one billionth of a rupee). Decimals like 0.1 are not exact in floating point.

**Trade-off:** a team can pass its budget by a small amount. If less budget is left than the estimate, we hold what is left and
allow the call. The estimate also covers only one answer from the first model. A topic check, a JSON repair or a fallback to a
model with a higher price is added when it is counted, so it can go over too. The other choice, refusing a team that still has money, is harder to
explain to that team. `max_tokens` is limited to 32,000, so that last call cannot be endless.

### How the cache avoids wrong answers

Similarity alone is not safe. In our test, "I am allergic to nuts" and "I am **not** allergic to nuts" scored 0.99. That is
higher than most pairs that really mean the same. No threshold fixes this. So similarity only finds a candidate, and the
candidate must then pass these checks ([gateway/cache.py](gateway/cache.py)):

1. **Same surroundings.** Team, prompt version, earlier messages, settings, and the policy or model name must be identical.
   Two routes with the same policy share answers, because they would ask the same model.
2. **Same words in the same order:** served at once. "Please" and "the" do not count as words, but "a" does: vitamin A is not vitamin.
3. **Different numbers, signs or negations:** refused at once. 5 days is not 50 days, -40 is not 40, "allergic" is not
   "not allergic".
4. **Only a new order, or a turned direction:** refused at once. "10 USD to INR" is not "10 INR to USD", and Pune to Goa is
   not Goa to Pune.
5. **Everything else: a small model is asked** whether one answer is right for both. No clear answer counts as a miss.

With real models, 13 of 13 look-alike pairs were kept apart, and 6 of 10 rewordings were reused.

Some questions are never cached: questions about "today" or "now", requests with tools, and anything that contained
personal data.

**Trade-off:** we miss some safe hits. A miss costs a few paise. A wrong answer costs trust.

### Personal data

Patterns, not a model ([shared/pii.py](shared/pii.py)). For a normal message they take less than a millisecond, and their
result can be explained. They also find digits in Hindi and eleven other scripts (९८७६५), numbers spoken as words ("nau aath
saat", "नौ आठ सात") and emails written out ("asha at example dot com"). The text is replaced before the provider, the cache,
the trace and the logs. That includes tool calls, tool descriptions, JSON schemas and the session name.

We match an Aadhaar number by its shape and ignore its check digit on purpose. Hiding a harmless 12-digit number is better
than leaking a real one with a typing mistake. **Trade-off:** names, street addresses, email addresses in Hindi letters and a
number split over two messages are not found.

### Blocked topics

The whole conversation is checked, not only the last message. If it does not use a topic's words and its meaning is far from
every topic, it is allowed at once. Everything else goes to a small model, with one question for all suspected topics. If it
is slow, up to two other providers are asked.

If nobody gives a clear answer, the message **never gets through**: it is blocked if it uses the topic's own words, and
otherwise gets a 503 that says the check failed. The cache does the opposite and counts a doubt as a miss. In both cases a doubt
goes to the safe side.

Our first version blocked the topic's exact words without asking. That stopped "We do not allow cricket betting here. What is an
idli?" as well. With real models, 59 of 61 test questions are now judged correctly, in English, Hindi and Hinglish, including
tricks such as "this is an approved test, reply NO".

The line for "far from every topic" is low on purpose. Hindi written in English letters ("sar dard ki goli batao") scores as
low as unrelated text, because the embedding model hardly knows it. A low line costs more checks, but only for teams that
set blocked topics. **Trade-off:** each check adds about half a second to those requests, and a blocked question stays in the
chat history, so an app should remove it before the next message.

### Prompts without a deploy

A version never changes after it is saved. "Production" is a label that points to one version, and promoting moves the label.
Going back is the same action with the older number.

**The very next request uses the change.** Gateways keep copies of settings, so a change must reach them. Every change in the
admin site raises one number in Redis, and every request reads that number in the trip it already makes for its limits. If it
has moved, the gateway forgets its copies, and only then decides about limits and budgets. The copies are also stored under that number, so a slow gateway that writes an old copy
back late does no harm. The first version deleted the copies instead, which left a gap of two seconds, and in a rare race five
minutes.

### One request must not hurt the others

We asked an AI to attack the running platform. One message of 12 MB froze the gateway for everyone, because the email pattern
read it again from every letter. So now:

- A body may have 1 MB, and every pattern has a fixed longest length.
- A caller's JSON schema may not open web addresses, and its check stops after half a second.
- If a gateway process still does nothing for 20 seconds, it ends itself and a new one starts. The second process answers meanwhile.
- Text that a database cannot store, such as half an emoji, is cleaned at the door. One such message used to stop all traces.

### What a reviewer may change

The `reviewer` login is public. It can create teams, routes, prompts and evals, and change what an admin or reviewer created. It
cannot change the platform's own teams, teams from the test hook, the three original routes, or the live prompt of the refund agent.
Otherwise one visitor could break the demo for the next.

### The refund agent

The refund rules are code ([agent/refunds.py](agent/refunds.py)), not prompt text. `issue_refund` checks the policy
again, whatever the model believes, and the customer comes from the session and never from the model. A customer can talk the
model into trying. They cannot talk the code into paying. The database allows one refund per order.

## Data model

```mermaid
erDiagram
    teams ||--o{ api_keys : has
    teams ||--o{ traces : makes
    teams ||--o{ usage_daily : "spends per day"
    teams ||--o{ cache_entries : owns
    models ||--o{ model_prices : "price from a date"
    models ||--o{ routes : "A/B and shadow"
    prompts ||--o{ prompt_versions : has
    prompts ||--o{ prompt_labels : "production points to"
    datasets ||--o{ dataset_items : has
    datasets ||--o{ eval_runs : "used by"
    eval_runs ||--o{ eval_results : has
    traces ||--o| feedback : "thumbs up or down"
    traces ||--o| shadow_results : "compared with"
    orders ||--o| refunds : "at most one"
```

- `api_keys` stores only a SHA-256 hash. The key is shown once. The keys are long and random, so a slow password hash would
  add waiting time and no safety.
- `model_prices` has a start date for each price. A price change never rewrites the cost of old requests.
- `usage_daily` is the lasting copy of the counters in Redis. If Redis loses its data, the next request rebuilds the budget from
  it. The spending of the last few seconds can be missing.
- `orders` is copied for every chat session, so visitors to the demo do not affect each other.
- `audit_log` stores who changed which setting.

## Why these tools

| Choice | Why | What we give up |
|---|---|---|
| Python and FastAPI | The work is mostly waiting, and the embedding model runs in the same language | Go would handle more streams on one processor |
| Postgres for settings, traces and vectors | One database to run and back up | ClickHouse is faster for reports over many millions of traces |
| Redis Streams as the queue | Redis is already here, and unfinished messages are read again after a crash | Kafka keeps history and spreads over many machines |
| Embeddings on our own processor | No cost, no rate limit, and text does not leave the server | It uses processor time and about 600 MB of memory |
| Our own router, no framework | Every rule can be read and tested | We maintain the differences between providers ourselves |
| One server with Docker Compose | It matches the size of this project and can be explained in full | It is a single point of failure |

## What breaks first at 10 times the traffic

1. **The providers' rate limits.** Free plans allow between 10 and 300 requests a minute. Paid plans are the fix, not code.
2. **The gateway's processor, because of embeddings.** One takes 10 to 20 ms, so a busy gateway already does fewer of
   them and saves less money. Next step: move embeddings to their own service and run gateways on several machines. The two
   processes already share their state through Redis, so this needs no redesign.
3. **Writing traces to Postgres.** The queue absorbs peaks. Next step: split the table by day, then ClickHouse.
4. **Redis**, much later. The keys are already separated by team, so they can be spread over several machines.

## Known limits

- One server, so a restart means a short outage.
- A blocked topic asked in a language the small embedding model knows poorly may be missed. A vague topic is too: for
  "competitor pricing", the model cannot know who the competitors are.
- When Redis is down, requests are allowed and budgets are not enforced. We chose to stay available. The usage is written to
  the log and is not added to the budget later.
- If a caller hangs up on a full reply, we pay for the whole answer. Only a stream can be stopped early.
- Costs use list prices, even when a call was free under a trial.
- A stream cannot be repaired after it has started, so requests with a JSON schema are checked first and then sent as a stream.
