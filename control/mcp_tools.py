"""MCP server: lets an AI assistant ask about the platform, such as "which team spent the most yesterday?".

Every tool only reads. Nothing here can change a setting.
"""
from datetime import date, timedelta

import asyncpg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from control import queries
from shared.clock import india_today
from shared.money import nano_to_rupees

MAX_TEAMS = 50
MAX_HOURS = 24 * 60

mcp = MCPServer("tomato-ai-platform", instructions="Read-only facts about Tomato's AI platform. Days are Indian days.")
_postgres: asyncpg.Pool | None = None


def use_postgres(pool: asyncpg.Pool) -> None:
    global _postgres
    _postgres = pool


def _day(text: str) -> date:
    """Accept 'today', 'yesterday' or a date such as 2026-12-27."""
    words = {"today": india_today(), "yesterday": india_today() - timedelta(days=1)}
    try:
        return words.get(text.strip().lower()) or date.fromisoformat(text.strip())
    except ValueError as error:
        raise ToolError(f"'{text}' is not a day. Use 'today', 'yesterday' or a date such as {india_today()}.") from error


def _hours(hours: int) -> int:
    return max(1, min(hours, MAX_HOURS))


@mcp.tool()
async def spend_by_team(from_day: str = "yesterday", to_day: str = "", limit: int = 10) -> dict:
    """Spend in rupees, tokens and requests per team, highest spend first.

    Days can be 'today', 'yesterday' or YYYY-MM-DD. Leave to_day empty to ask about one day.
    """
    start = _day(from_day)
    end = _day(to_day) if to_day.strip() else start
    rows = await _postgres.fetch(queries.SPEND_BETWEEN, start, end, max(1, min(limit, MAX_TEAMS)))
    teams = [{"team": row["team"], "spend_inr": round(nano_to_rupees(row["cost_nano"]), 6), "tokens": row["tokens"],
              "requests": row["requests"]} for row in rows]
    note = "" if teams else "No team used the platform on these days. Try 'today' or an earlier from_day."
    return {"from": start.isoformat(), "to": end.isoformat(), "teams": teams, "note": note}


@mcp.tool()
async def platform_health(hours: int = 24) -> dict:
    """Requests, error rate, latency, cache hit rate and total spend over the last hours."""
    row = await _postgres.fetchrow(queries.OVERVIEW, _hours(hours), None)
    return {
        "hours": _hours(hours), "requests": row["requests"], "errors": row["errors"], "fallbacks": row["fallbacks"],
        "error_rate_percent": round(100 * row["errors"] / max(1, row["requests"]), 2),
        "p50_ms": row["p50_ms"], "p95_ms": row["p95_ms"],
        "cache_hit_rate_percent": round(100 * row["cache_hits"] / max(1, row["cache_lookups"]), 2),
        "spend_inr": round(nano_to_rupees(row["cost_nano"]), 6)}


@mcp.tool()
async def model_usage(hours: int = 24) -> list[dict]:
    """Which providers and models answered requests, with latency and spend."""
    rows = await _postgres.fetch(queries.BY_MODEL, _hours(hours), None)
    return [{"provider": row["provider"], "model": row["model"], "requests": row["requests"], "p50_ms": row["p50_ms"],
             "p95_ms": row["p95_ms"], "spend_inr": round(nano_to_rupees(row["cost_nano"]), 6)} for row in rows]


@mcp.tool()
async def live_prompts() -> list[dict]:
    """Which version of every prompt is live now, and since when."""
    rows = await _postgres.fetch(
        """SELECT l.prompt_name, l.version, l.updated_at, (SELECT max(version) FROM prompt_versions v
           WHERE v.prompt_name = l.prompt_name) AS newest FROM prompt_labels l WHERE l.label = 'production' ORDER BY 1""")
    return [{"prompt": row["prompt_name"], "live_version": row["version"], "newest_version": row["newest"],
             "live_since": row["updated_at"].isoformat()} for row in rows]
