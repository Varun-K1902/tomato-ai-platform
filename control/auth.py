"""Login for the admin site. A signed cookie says who you are and until when."""
import hashlib
import hmac
import secrets
import time

import redis.asyncio as redis
from fastapi import HTTPException, Request

from shared import settings

COOKIE = "tomato_session"
SESSION_SECONDS = 12 * 3600
WRONG_PASSWORDS_PER_MINUTE = 10


def _sign(text: str) -> str:
    return hmac.new(settings.SESSION_SECRET.encode(), text.encode(), hashlib.sha256).hexdigest()


def check_password(username: str, password: str) -> bool:
    expected = {"admin": settings.ADMIN_PASSWORD, "reviewer": settings.REVIEWER_PASSWORD}.get(username)
    # compare_digest takes the same time for every wrong guess, so timing reveals nothing
    return bool(expected) and secrets.compare_digest(password.encode(), expected.encode())


def make_cookie(username: str) -> str:
    text = f"{username}:{int(time.time()) + SESSION_SECONDS}"
    return f"{text}:{_sign(text)}"


def current_user(request: Request) -> str:
    """Return the logged-in user, or stop with 401."""
    username, _, rest = request.cookies.get(COOKIE, "").partition(":")
    expires, _, signature = rest.partition(":")
    if not hmac.compare_digest(_sign(f"{username}:{expires}").encode(), signature.encode()) or int(expires) < time.time():
        raise HTTPException(401, "Please log in.")
    if request.method != "GET" and request.headers.get("x-requested-with") != "tomato-admin":
        raise HTTPException(403, "This change must come from the admin site.")  # stops other sites using the cookie
    return username


def _window_key(name: str, address: str, seconds: int) -> str:
    return f"limit:{name}:{address}:{int(time.time() // seconds)}"


async def count_for_address(client: redis.Redis, name: str, address: str, seconds: int) -> None:
    key = _window_key(name, address, seconds)
    await client.incr(key)
    await client.expire(key, seconds)


async def limit_by_address(client: redis.Redis, name: str, address: str, allowed: int, seconds: int) -> None:
    if int(await client.get(_window_key(name, address, seconds)) or 0) >= allowed:
        raise HTTPException(429, "Too many tries from this address. Please wait and try again.")
