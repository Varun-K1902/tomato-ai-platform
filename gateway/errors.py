"""Errors in the same shape OpenAI uses, so existing client libraries understand them."""
from fastapi.responses import JSONResponse


class GatewayError(Exception):
    """An error we return to the caller."""

    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class ProviderError(Exception):
    """One provider failed. The router decides whether to retry or move on."""

    def __init__(self, status: int, message: str, retry_after: float | None = None, timed_out: bool = False,
                 provider_is_healthy: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.timed_out = timed_out
        self.provider_is_healthy = provider_is_healthy    # it did answer, so its circuit breaker must not count this

    @property
    def is_callers_mistake(self) -> bool:
        """A bad request fails on every provider in the same way."""
        return self.status in (400, 413, 422)


ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
               404: "not_found_error", 413: "invalid_request_error", 429: "rate_limit_error"}


def error_body(error: GatewayError) -> dict:
    kind = ERROR_TYPES.get(error.status, "api_error")
    return {"error": {"message": error.message, "type": kind, "param": None, "code": error.code}}


def error_response(error: GatewayError, headers: dict[str, str]) -> JSONResponse:
    headers = dict(headers)
    if error.status == 429:
        # OpenAI's library silently retries a 429. This header tells it to show the error instead.
        headers["x-should-retry"] = "false"
        headers["Retry-After"] = str(error.retry_after or 60)
    return JSONResponse(error_body(error), status_code=error.status, headers=headers)
