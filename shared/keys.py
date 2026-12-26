"""API keys. We store only a hash, so a leaked database does not leak working keys."""
import hashlib
import hmac
import secrets

from shared import settings

KEY_PREFIX = "tmt_"
VISIBLE_LETTERS = 10


def new_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    # A plain fast hash is fine here because the key is 32 random bytes, not a human password.
    return hashlib.sha256(key.encode()).hexdigest()


def visible_prefix(key: str) -> str:
    return key[:VISIBLE_LETTERS]


def derived_key(name: str) -> str:
    """A key our own demo traffic can recreate from the server's secret, so it never needs to be stored."""
    return KEY_PREFIX + hmac.new(settings.SESSION_SECRET.encode(), name.encode(), hashlib.sha256).hexdigest()
