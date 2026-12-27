"""Web server for the refund agent. It reaches language models only through the gateway."""
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import openai
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from agent.conversation import reply_to
from agent.refunds import RefundDesk
from shared import settings
from shared.address_limits import count_for_address, limit_by_address
from shared.stores import connect_postgres, connect_redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("agent.web")
PAGE = Path(__file__).parent / "static" / "index.html"
CUSTOMERS = {"C-101": "Asha", "C-202": "Ravi"}
SESSION_SECONDS = 3600
MAX_MESSAGES = 60
PER_ADDRESS_PER_HOUR = 200    # this page needs no login, and every message costs money


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.postgres, app.state.redis = await connect_postgres(max_size=5), connect_redis()
    app.state.client = openai.AsyncOpenAI(base_url=settings.GATEWAY_URL, api_key=settings.AGENT_TEAM_KEY, timeout=90,
                                          max_retries=0)  # the gateway already retries
    yield
    await app.state.client.close()
    await app.state.redis.aclose()
    await app.state.postgres.close()


app = FastAPI(title="Tomato Refund Agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class NewSession(BaseModel):
    customer_id: str = "C-101"


class ChatMessage(BaseModel):
    session_id: str
    text: str = Field(min_length=1, max_length=2000)


async def limit_visitor(request: Request) -> None:
    await limit_by_address(app.state.redis, "agent", request.client.host, PER_ADDRESS_PER_HOUR, 3600)
    await count_for_address(app.state.redis, "agent", request.client.host, 3600)


async def load_session(session_id: str) -> dict:
    saved = await app.state.redis.get(f"agent:{session_id}") if re.fullmatch(r"[0-9a-f]{32}", session_id) else None
    if not saved:
        raise HTTPException(404, "This chat has ended. Please start a new one.")
    return json.loads(saved)


@app.get("/agent")
async def page():
    return FileResponse(PAGE)


@app.post("/agent/api/sessions")
async def start_session(body: NewSession, request: Request):
    """The demo lets you pick a customer. In a real app this would come from the customer's login."""
    if body.customer_id not in CUSTOMERS:
        raise HTTPException(400, "Unknown customer.")
    await limit_visitor(request)
    session_id = uuid.uuid4().hex
    desk = RefundDesk(app.state.postgres, session_id, body.customer_id)
    await desk.prepare_orders()
    session = {"customer_id": body.customer_id, "history": []}
    await app.state.redis.set(f"agent:{session_id}", json.dumps(session), ex=SESSION_SECONDS)
    return {"session_id": session_id, "customer": CUSTOMERS[body.customer_id], "orders": await desk.list_orders()}


@app.post("/agent/api/chat")
async def chat(body: ChatMessage, request: Request):
    await limit_visitor(request)
    session = await load_session(body.session_id)
    if len(session["history"]) > MAX_MESSAGES:
        raise HTTPException(400, "This chat is very long. Please start a new one.")
    desk = RefundDesk(app.state.postgres, body.session_id, session["customer_id"])
    try:
        reply, steps = await reply_to(app.state.client, desk, session["history"], body.text)
    except openai.OpenAIError as error:
        log.error("Gateway call failed: %s", type(error).__name__)
        raise HTTPException(503, "The assistant is not available right now. Please try again in a minute.") from error
    await app.state.redis.set(f"agent:{body.session_id}", json.dumps(session), ex=SESSION_SECONDS)
    return {"reply": reply, "steps": steps, "orders": await desk.list_orders()}
