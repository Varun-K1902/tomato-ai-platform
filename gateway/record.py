"""Everything we learn about one request while it runs. It becomes the trace at the end."""
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from gateway.limits import Spend


@dataclass
class RequestRecord:
    team: dict
    stream: bool = False
    chaos: str | None = None              # the raw header, for the trace
    chaos_providers: set[str] = field(default_factory=set)
    session_id: str | None = None
    route: str = "auto"
    policy: str | None = None
    provider: str | None = None
    model: str | None = None
    status: int = 200
    error_code: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = False
    cost_nano: int = 0
    provider_ms: float = 0                # time spent waiting for models, so we can subtract it
    first_token_ms: float | None = None
    cache_status: str = "bypass"
    cache_similarity: float | None = None
    fallback: bool = False
    attempts: list[dict] = field(default_factory=list)
    pii_found: dict[str, int] = field(default_factory=dict)
    repaired: bool = False
    prompt_name: str | None = None
    prompt_version: int | None = None
    ab_variant: str | None = None
    request_text: str = ""
    response_text: str = ""
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started: float = field(default_factory=time.perf_counter)

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000

    def add_usage(self, usage: dict, cost_nano: int) -> None:
        """Repairs and yes/no checks are real calls too, so their tokens are added to the same request."""
        self.prompt_tokens += usage["prompt_tokens"]
        self.completion_tokens += usage["completion_tokens"]
        self.usage_estimated = self.usage_estimated or usage.get("estimated", False)
        self.cost_nano += cost_nano

    def spend(self) -> Spend:
        return Spend(self.cost_nano, self.prompt_tokens + self.completion_tokens)

    def to_trace(self) -> dict:
        latency = self.elapsed_ms()
        return {
            "id": self.trace_id, "created_at": self.created_at.isoformat(), "team_id": self.team["team_id"],
            "session_id": self.session_id, "route": self.route, "policy": self.policy, "provider": self.provider,
            "model": self.model, "status": self.status, "error_code": self.error_code, "stream": self.stream,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
            "usage_estimated": self.usage_estimated, "cost_nano": self.cost_nano, "latency_ms": round(latency),
            "provider_ms": round(self.provider_ms), "overhead_ms": round(max(0.0, latency - self.provider_ms), 2),
            "first_token_ms": round(self.first_token_ms) if self.first_token_ms is not None else None,
            "cache_status": self.cache_status, "cache_similarity": self.cache_similarity, "fallback": self.fallback,
            "attempts": self.attempts, "pii_found": self.pii_found, "repaired": self.repaired,
            "prompt_name": self.prompt_name, "prompt_version": self.prompt_version, "ab_variant": self.ab_variant,
            "chaos": self.chaos, "request_text": self.request_text, "response_text": self.response_text,
        }

    def headers(self) -> dict[str, str]:
        """Tell the caller what happened. Every value is safe to show."""
        return {
            "X-Tomato-Trace-Id": self.trace_id, "X-Tomato-Provider": self.provider or "none",
            "X-Tomato-Model": self.model or "none", "X-Tomato-Cache": self.cache_status,
            "X-Tomato-Fallback": str(self.fallback).lower(),
        }
