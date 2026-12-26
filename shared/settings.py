"""All settings in one place. Every value comes from an environment variable."""
import os


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes")


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://tomato:tomato@postgres:5432/tomato")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:8000/v1")

GATEWAY_HEALTH_URL = os.getenv("GATEWAY_HEALTH_URL", "http://gateway:8000/healthz")

EVAL_HOOKS_ENABLED = _flag("EVAL_HOOKS_ENABLED")
MOCK_PROVIDERS = _flag("MOCK_PROVIDERS")  # only for tests and the load test
MOCK_PROVIDER_URL = os.getenv("MOCK_PROVIDER_URL", "http://mock:9000")

USD_TO_INR = os.getenv("USD_TO_INR", "92.95")
PLATFORM_DAILY_CAP_INR = float(os.getenv("PLATFORM_DAILY_CAP_INR", "300"))

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
REVIEWER_PASSWORD = os.getenv("REVIEWER_PASSWORD", "tomato-review")  # shared publicly in the README
MCP_TOKEN = os.getenv("MCP_TOKEN", "tomato-mcp-readonly")  # read-only, also shared in the README
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
AGENT_TEAM_KEY = os.getenv("AGENT_TEAM_KEY", "")
EVAL_TEAM_KEY = os.getenv("EVAL_TEAM_KEY", "")
