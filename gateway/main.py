"""The gateway's web server. All the logic is in pipeline.py."""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gateway.background import Background
from gateway.breaker import CircuitBreaker
from gateway.cache import SemanticCache
from gateway.config_store import ConfigStore
from gateway.embeddings import Embedder
from gateway.errors import GatewayError, error_response
from gateway.guardrails import TopicPolicy
from gateway.limits import Limits
from gateway.load import CountOpenRequests, Load
from gateway.pipeline import ChatPipeline
from gateway.providers import ProviderClient
from gateway.router import Router
from gateway.watchdog import exit_if_frozen
from shared.money import nano_to_rupees
from shared.stores import connect_postgres, connect_redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


load = Load()


@asynccontextmanager
async def lifespan(app: FastAPI):
    postgres, redis_client = await connect_postgres(min_size=10), connect_redis()  # callers never wait for a new one
    client, embedder, background = ProviderClient(), Embedder(load), Background(redis_client)
    app.state.config = ConfigStore(postgres, redis_client)
    app.state.client = client
    app.state.background = background
    router = Router(client, CircuitBreaker(redis_client), redis_client, background)
    app.state.pipeline = ChatPipeline(
        app.state.config, Limits(redis_client, postgres), router,
        SemanticCache(postgres, redis_client, embedder), TopicPolicy(embedder), background)
    watchdog = asyncio.create_task(exit_if_frozen())
    yield
    watchdog.cancel()
    await background.close()
    await client.close()
    await redis_client.aclose()
    await postgres.close()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.add_middleware(CountOpenRequests, load=load)


@app.exception_handler(GatewayError)
async def show_error(_: Request, error: GatewayError):
    return error_response(error, {})


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await app.state.pipeline.handle(request)


@app.get("/v1/models")
async def list_models(request: Request):
    await app.state.pipeline.check_key(request)
    models, routes = await app.state.config.models(), await app.state.config.routes()
    usable = [name for name, model in models.items() if model["provider"] in app.state.client.providers]
    names = ["auto", *sorted(routes), *sorted(usable)]
    return {"object": "list", "data": [{"id": name, "object": "model", "created": 0, "owned_by": "tomato"}
                                       for name in names]}


@app.get("/v1/usage")
async def usage(request: Request):
    """What this team has used this month, and what is left."""
    team = await app.state.pipeline.check_key(request)
    spent = await app.state.pipeline.limits.spend_this_month(team["team_id"])
    budget = None if team["budget_nano"] is None else nano_to_rupees(team["budget_nano"])
    cost = nano_to_rupees(spent.cost_nano)
    return {"team": team["name"], "tokens": spent.tokens, "cost_inr": cost, "budget_inr": budget,
            "remaining_inr": None if budget is None else max(0.0, budget - cost),
            "token_budget": team["token_budget"], "requests_per_minute": team["rpm"]}


@app.post("/v1/feedback")
async def feedback(request: Request):
    """Thumbs up or down for one reply: {"trace_id": "...", "score": 1 or -1}."""
    team = await app.state.pipeline.check_key(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("trace_id"), str) or body.get("score") not in (1, -1):
        raise GatewayError(400, "invalid_request", "Send {\"trace_id\": \"...\", \"score\": 1 or -1}.")
    app.state.background.publish("feedback", {"trace_id": body["trace_id"], "score": body["score"],
                                              "team_id": team["team_id"]})
    return {"ok": True}


@app.get("/healthz")
async def health():
    return JSONResponse({"ok": True, "providers": sorted(app.state.client.providers),
                         "dropped_traces": app.state.background.dropped})
