"""Counts the requests being answered right now, so the gateway knows when it is busy."""

BUSY_AT = 10    # more open requests than this means busy


class Load:
    def __init__(self) -> None:
        self.open_requests = 0

    def is_busy(self) -> bool:
        return self.open_requests > BUSY_AT


class CountOpenRequests:
    """Wraps the whole app, because a stream is still open long after the request handler has returned."""

    def __init__(self, app, load: Load):
        self.app = app
        self.load = load

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":  # the app's own start and stop
            return await self.app(scope, receive, send)
        self.load.open_requests += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.load.open_requests -= 1
