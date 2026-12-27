"""Control plane: the admin site's API, the judges' test hooks and the MCP server."""
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path as FilePath
from typing import Annotated

import asyncpg
import httpx
import redis.asyncio as redis
from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, BeforeValidator, Field, StringConstraints

from control import mcp_tools, queries
from control.auth import (COOKIE, SESSION_SECONDS, WRONG_PASSWORDS_PER_MINUTE, check_password, current_user,
                          make_cookie)
from control.changes import OWN_ROUTES, POLICIES, Changes
from shared import settings
from shared.address_limits import count_for_address, limit_by_address
from shared.clean_text import without_broken_characters
from shared.clock import india_today
from shared.money import nano_to_rupees, rupees_to_nano
from shared.stores import connect_postgres, connect_redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
STATIC = FilePath(__file__).parent / "static"
HOOK_TEAMS_PER_HOUR = 300        # per address: plenty for a test suite, too few to flood the database
HOOK_DEFAULT_RPM = 600
HOOK_ACTOR = "eval hook"
HOOK_DEFAULT_BUDGET_INR = 25
MAX_EVAL_MODELS = 4
MAX_DATASET_ITEMS = 200
EVAL_GIVE_UP_HOURS = 2            # an older run that never finished must not block new ones
Name = Annotated[str, Path(pattern=r"^[A-Za-z0-9_.\-]{1,80}$")]   # of a route or prompt, as callers will write it
POLICY_PATTERN = f"^({'|'.join(POLICIES)})$"

mcp_app = mcp_tools.mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                            host="0.0.0.0")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.postgres, app.state.redis = await connect_postgres(), connect_redis()
    app.state.changes = Changes(app.state.postgres, app.state.redis)
    app.state.http = httpx.AsyncClient(timeout=5)
    mcp_tools.use_postgres(app.state.postgres)
    async with mcp_tools.mcp.session_manager.run():
        yield
    await app.state.http.aclose()
    await app.state.redis.aclose()
    await app.state.postgres.close()


app = FastAPI(title="Tomato Control Plane", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def show_bad_input(_: Request, error: RequestValidationError):
    """FastAPI's own version repeats the input, and a value such as NaN would crash that reply."""
    return JSONResponse({"detail": [{"loc": part["loc"], "msg": part["msg"]} for part in error.errors()]}, 422)


@app.exception_handler(asyncpg.DataError)
async def show_bad_value(_: Request, __: asyncpg.DataError):
    return JSONResponse({"detail": "One of the values is too large or has characters that cannot be stored."}, 422)


def with_rupees(row) -> dict:
    """Show money in rupees. Column names ending in cost_nano become cost_inr."""
    result = {}
    for key, value in dict(row).items():
        if key.endswith("_nano"):
            result[key.removesuffix("_nano") + "_inr"] = None if value is None else nano_to_rupees(value)
        else:
            result[key] = value
    return result


# ---------- test hooks for the judges (names must stay exactly like this) ----------

Topic = Annotated[str, BeforeValidator(without_broken_characters), StringConstraints(strip_whitespace=True, max_length=100)]


def as_list(value):
    """Some testers send one topic as plain text."""
    return [value] if isinstance(value, str) else value


class HookTeam(BaseModel):
    rpm: int | None = Field(None, ge=0, le=1_000_000)
    budget_inr: float | None = Field(None, ge=0, le=1_000_000)
    blocked_topics: Annotated[list[Topic] | None, BeforeValidator(as_list)] = Field(None, max_length=20)


def require_hooks() -> None:
    if not settings.EVAL_HOOKS_ENABLED:
        raise HTTPException(404)


@app.post("/api/eval/team", dependencies=[Depends(require_hooks)])
async def create_eval_team(request: Request, body: HookTeam | None = None):
    await limit_by_address(app.state.redis, "hook", request.client.host, HOOK_TEAMS_PER_HOUR, 3600)
    await count_for_address(app.state.redis, "hook", request.client.host, 3600)
    body = body or HookTeam()
    budget = HOOK_DEFAULT_BUDGET_INR if body.budget_inr is None else body.budget_inr
    topics = [topic for topic in body.blocked_topics or [] if topic]
    _, key = await app.state.changes.create_team(
        HOOK_ACTOR, f"eval-{secrets.token_hex(5)}", HOOK_DEFAULT_RPM if body.rpm is None else body.rpm,
        source="eval_hook", budget_nano=rupees_to_nano(budget), blocked_topics=topics)
    return {"api_key": key}


@app.get("/api/eval/providers", dependencies=[Depends(require_hooks)])
async def eval_providers():
    return {"providers": await gateway_providers()}


async def gateway_providers() -> list[str]:
    """Ask the gateway, because only the gateway holds provider keys."""
    try:
        reply = await app.state.http.get(settings.GATEWAY_HEALTH_URL)
        return reply.json()["providers"]
    except (httpx.HTTPError, ValueError, KeyError) as error:
        raise HTTPException(503, "The gateway is not answering.") from error


# ---------- MCP ----------

@app.middleware("http")
async def protect_mcp(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        expected = f"Bearer {settings.MCP_TOKEN}"
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected.encode()):
            return JSONResponse({"error": "Send the read-only MCP token as 'Authorization: Bearer <token>'."}, 401)
    return await call_next(request)


# ---------- login ----------

class Login(BaseModel):
    username: str
    password: str


@app.post("/admin/api/login")
async def login(body: Login, request: Request, response: Response):
    await limit_by_address(app.state.redis, "login", request.client.host, WRONG_PASSWORDS_PER_MINUTE, 60)
    if not check_password(body.username, body.password):
        await count_for_address(app.state.redis, "login", request.client.host, 60)
        raise HTTPException(401, "Wrong name or password.")
    response.set_cookie(COOKIE, make_cookie(body.username), max_age=SESSION_SECONDS, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return {"user": body.username}


@app.post("/admin/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/admin/api/me")
async def me(user: str = Depends(current_user)):
    return {"user": user}


# ---------- dashboard and traces ----------

@app.get("/admin/api/overview")
async def overview(hours: int = 24, team_id: int | None = None, _: str = Depends(current_user)):
    hours = max(1, min(hours, 24 * 30))
    bucket_seconds = 300 if hours <= 3 else 3600 if hours <= 48 else 86400
    db = app.state.postgres
    return {
        "totals": with_rupees(await db.fetchrow(queries.OVERVIEW, hours, team_id)),
        "teams": [with_rupees(row) for row in await db.fetch(queries.BY_TEAM, hours)],
        "models": [with_rupees(row) for row in await db.fetch(queries.BY_MODEL, hours, team_id)],
        "over_time": [with_rupees(row) for row in await db.fetch(queries.OVER_TIME, hours, team_id, bucket_seconds)],
        "bucket_seconds": bucket_seconds,
    }


@app.get("/admin/api/traces")
async def traces(team_id: int | None = None, session_id: str | None = None, show: str | None = None,
                 _: str = Depends(current_user)):
    return [with_rupees(row) for row in await app.state.postgres.fetch(queries.TRACES, team_id, session_id, show)]


@app.get("/admin/api/traces/{trace_id}")
async def trace(trace_id: str, _: str = Depends(current_user)):
    row = await app.state.postgres.fetchrow(queries.TRACE, trace_id)
    if not row:
        raise HTTPException(404, "This trace is not here yet. New ones appear within a few seconds.")
    return with_rupees(row)


@app.get("/admin/api/providers")
async def providers(_: str = Depends(current_user)):
    """Each provider's circuit breaker, as every gateway process sees it."""
    result = []
    for name in await gateway_providers():
        saved = await app.state.redis.hgetall(f"breaker:live:{name}")
        result.append({"name": name, "breaker": saved.get("state", "closed"), "failed": int(saved.get("failed", 0)),
                       "ok": int(saved.get("ok", 0))})
    chaos = []
    async for key in app.state.redis.scan_iter("breaker:chaos:*", count=500):
        state = await app.state.redis.hget(key, "state")
        chaos.append({"team_id": int(key.split(":")[2]), "provider": key.split(":")[3], "breaker": state or "closed"})
    return {"providers": result, "chaos_tests": chaos[:50]}


# ---------- teams and keys ----------

class TeamChange(BaseModel):
    policy: str = Field("cheapest", pattern=POLICY_PATTERN)
    budget_inr: float | None = Field(None, ge=0, le=1_000_000)
    token_budget: int | None = Field(None, ge=0)
    blocked_topics: list[Topic] = Field(default_factory=list, max_length=20)
    cache_enabled: bool = True
    cache_threshold: float = Field(0.90, ge=0, le=1)
    cache_ttl_seconds: int = Field(3600, ge=1, le=30 * 86400)

    def columns(self) -> dict:
        values = self.model_dump(exclude={"budget_inr", "name", "rpm"})
        values["budget_nano"] = None if self.budget_inr is None else rupees_to_nano(self.budget_inr)
        return values


class NewTeam(TeamChange):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    rpm: int = Field(60, ge=0, le=100_000)


class KeyChange(BaseModel):
    rpm: int = Field(60, ge=0, le=100_000)
    active: bool = True


@app.get("/admin/api/teams")
async def teams(_: str = Depends(current_user)):
    return [with_rupees(row) for row in await app.state.postgres.fetch(queries.TEAMS, india_today())]


@app.post("/admin/api/teams")
async def create_team(body: NewTeam, user: str = Depends(current_user)):
    team_id, key = await app.state.changes.create_team(user, body.name, body.rpm, **body.columns())
    return {"id": team_id, "api_key": key}


@app.put("/admin/api/teams/{team_id}")
async def change_team(team_id: int, body: TeamChange, user: str = Depends(current_user)):
    await app.state.changes.update_team(user, team_id, body.columns())
    return {"ok": True}


@app.post("/admin/api/teams/{team_id}/keys")
async def add_key(team_id: int, body: KeyChange, user: str = Depends(current_user)):
    return {"api_key": await app.state.changes.add_key(user, team_id, body.rpm)}


@app.put("/admin/api/keys/{key_id}")
async def change_key(key_id: int, body: KeyChange, user: str = Depends(current_user)):
    await app.state.changes.update_key(user, key_id, body.rpm, body.active)
    return {"ok": True}


# ---------- models and routes ----------

class RouteChange(BaseModel):
    policy: str = Field(pattern=POLICY_PATTERN)
    ab_model_a: str | None = None
    ab_model_b: str | None = None
    ab_percent_b: int = Field(0, ge=0, le=100)
    shadow_model: str | None = None
    shadow_percent: int = Field(0, ge=0, le=100)


@app.get("/admin/api/models")
async def models(_: str = Depends(current_user)):
    live = set(await gateway_providers())
    rows = await app.state.postgres.fetch(
        """SELECT DISTINCT ON (m.name) m.*, p.input_usd_per_1m::float AS input_usd, p.output_usd_per_1m::float AS output_usd
           FROM models m JOIN model_prices p ON p.model = m.name AND p.starts_on <= $1
           ORDER BY m.name, p.starts_on DESC""", india_today())
    return [dict(row) | {"available": row["provider"] in live and row["enabled"]} for row in rows]


@app.get("/admin/api/routes")
async def routes(user: str = Depends(current_user)):
    return [dict(row) | {"locked": row["name"] in OWN_ROUTES and user != "admin"}
            for row in await app.state.postgres.fetch("SELECT * FROM routes ORDER BY name")]


@app.put("/admin/api/routes/{name}")
async def change_route(name: Name, body: RouteChange, user: str = Depends(current_user)):
    if bool(body.ab_model_a) != bool(body.ab_model_b):
        raise HTTPException(400, "An A/B test needs both models.")
    await app.state.changes.update_route(user, name, body.model_dump())
    return {"ok": True}


@app.get("/admin/api/routes/{name}/ab")
async def ab_results(name: str, _: str = Depends(current_user)):
    return [with_rupees(row) for row in await app.state.postgres.fetch(queries.AB_RESULTS, name)]


@app.get("/admin/api/shadow")
async def shadow(_: str = Depends(current_user)):
    db = app.state.postgres
    recent = await db.fetch("SELECT * FROM shadow_results ORDER BY created_at DESC LIMIT 20")
    return {"summary": [with_rupees(row) for row in await db.fetch(queries.SHADOW_SUMMARY)],
            "recent": [with_rupees(row) for row in recent]}


# ---------- prompts ----------

class NewVersion(BaseModel):
    template: str = Field(min_length=1, max_length=20_000)


class Promotion(BaseModel):
    version: int


@app.get("/admin/api/prompts")
async def prompts(_: str = Depends(current_user)):
    rows = await app.state.postgres.fetch(
        """SELECT p.name, p.description, l.version AS live_version, l.updated_at AS live_since,
                  (SELECT jsonb_agg(jsonb_build_object('version', v.version, 'template', v.template, 'created_by',
                          v.created_by, 'created_at', v.created_at) ORDER BY v.version DESC)
                   FROM prompt_versions v WHERE v.prompt_name = p.name) AS versions
           FROM prompts p LEFT JOIN prompt_labels l ON l.prompt_name = p.name AND l.label = 'production' ORDER BY p.name""")
    return [dict(row) for row in rows]


@app.post("/admin/api/prompts/{name}/versions")
async def add_version(name: Name, body: NewVersion, user: str = Depends(current_user)):
    return {"version": await app.state.changes.add_prompt_version(user, name, body.template)}


@app.post("/admin/api/prompts/{name}/promote")
async def promote(name: str, body: Promotion, user: str = Depends(current_user)):
    await app.state.changes.promote(user, name, body.version)
    return {"ok": True}


# ---------- datasets and evals ----------

class DatasetItem(BaseModel):
    variables: dict[str, str]
    expected: str = Field(min_length=1)


class NewDataset(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = ""
    items: list[DatasetItem] = Field(min_length=1, max_length=MAX_DATASET_ITEMS)


class NewEval(BaseModel):
    prompt_name: str
    versions: list[int] = Field(min_length=1, max_length=2)
    models: list[str] = Field(min_length=1, max_length=MAX_EVAL_MODELS)
    dataset_name: str


@app.get("/admin/api/datasets")
async def datasets(_: str = Depends(current_user)):
    rows = await app.state.postgres.fetch(
        """SELECT d.name, d.description, (SELECT jsonb_agg(jsonb_build_object('variables', i.variables, 'expected',
                  i.expected) ORDER BY i.id) FROM dataset_items i WHERE i.dataset_name = d.name) AS items
           FROM datasets d ORDER BY d.name""")
    return [dict(row) for row in rows]


@app.post("/admin/api/datasets")
async def create_dataset(body: NewDataset, user: str = Depends(current_user)):
    async with app.state.postgres.acquire() as db, db.transaction():
        added = await db.fetchval("INSERT INTO datasets VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING name",
                                  body.name, body.description)
        if not added:
            raise HTTPException(409, "A dataset with this name already exists.")
        await db.executemany("INSERT INTO dataset_items (dataset_name, variables, expected) VALUES ($1, $2, $3)",
                             [(body.name, item.variables, item.expected) for item in body.items])
    await app.state.changes.log(user, "add dataset", body.name, {"items": len(body.items)})
    return {"ok": True}


@app.get("/admin/api/evals")
async def evals(_: str = Depends(current_user)):
    rows = await app.state.postgres.fetch(
        """SELECT r.*, (SELECT count(*) FROM eval_results e WHERE e.run_id = r.id) AS answered,
                  (SELECT count(*) FROM dataset_items i WHERE i.dataset_name = r.dataset_name)
                   * cardinality(r.versions) * cardinality(r.models) AS total
           FROM eval_runs r ORDER BY r.id DESC LIMIT 30""")
    return [dict(row) for row in rows]


@app.post("/admin/api/evals")
async def start_eval(body: NewEval, user: str = Depends(current_user)):
    db = app.state.postgres
    waiting = await db.fetchval(
        """SELECT count(*) FROM eval_runs WHERE status IN ('queued', 'running')
           AND created_at > now() - make_interval(hours => $1)""", EVAL_GIVE_UP_HOURS)
    if waiting >= 2:
        raise HTTPException(429, "Two evals are already waiting or running. Please let one finish.")
    known = await db.fetchval("SELECT count(*) FROM prompt_versions WHERE prompt_name = $1 AND version = ANY($2)",
                              body.prompt_name, body.versions)
    if known != len(set(body.versions)):
        raise HTTPException(404, "One of these prompt versions does not exist.")
    usable = await db.fetchval("SELECT count(*) FROM models WHERE name = ANY($1) AND provider = ANY($2)",
                               body.models, await gateway_providers())
    if usable != len(set(body.models)):
        raise HTTPException(400, "One of these models does not exist, or its provider has no key.")
    if not await db.fetchval("SELECT 1 FROM datasets WHERE name = $1", body.dataset_name):
        raise HTTPException(404, "No such dataset.")
    run_id = await db.fetchval(
        """INSERT INTO eval_runs (prompt_name, versions, models, dataset_name, created_by)
           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        body.prompt_name, sorted(set(body.versions)), sorted(set(body.models)), body.dataset_name, user)
    try:
        await app.state.redis.xadd("evals", {"data": f'{{"run_id": {run_id}}}'})
    except redis.RedisError as error:
        await db.execute("UPDATE eval_runs SET status = 'failed', error = 'could not be queued' WHERE id = $1", run_id)
        raise HTTPException(503, "The eval could not be queued. Please try again in a minute.") from error
    await app.state.changes.log(user, "start eval", body.prompt_name, {"run": run_id})
    return {"id": run_id}


@app.get("/admin/api/evals/{run_id}")
async def eval_report(run_id: int, _: str = Depends(current_user)):
    db = app.state.postgres
    run = await db.fetchrow("SELECT * FROM eval_runs WHERE id = $1", run_id)
    if not run:
        raise HTTPException(404, "No such eval.")
    return {"run": dict(run), "summary": [with_rupees(row) for row in await db.fetch(queries.EVAL_SUMMARY, run_id)],
            "answers": [dict(row) for row in await db.fetch(queries.EVAL_ANSWERS, run_id)]}


@app.get("/admin/api/audit")
async def audit(_: str = Depends(current_user)):
    # Teams made by the test hook are logged too, but they would push real changes off this list.
    rows = await app.state.postgres.fetch(
        "SELECT * FROM audit_log WHERE actor <> $1 ORDER BY id DESC LIMIT 100", HOOK_ACTOR)
    return [dict(row) for row in rows]


# ---------- pages ----------

@app.get("/")
async def home():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/", mcp_app)   # answers /mcp. It is last, so it cannot hide any address above.
