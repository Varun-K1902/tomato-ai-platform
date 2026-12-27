"""Blocked topics and JSON checks. (Personal data is handled in shared/pii.py.)"""
import json
import re
import time

import jsonschema
import numpy as np
import referencing
import regex

from gateway.embeddings import Embedder
from gateway.errors import GatewayError

# Below this similarity a message is allowed without asking a model. It is low on purpose: Hindi written in English
# letters scores as low as unrelated text. With 0.20 we missed 3 of 22 messages that had to be blocked, with 0.08 one.
MAYBE_RELATED = 0.08
PIECE_CHARS = 400          # long messages are checked in pieces, so a topic cannot hide at the end
MAX_PIECES = 12
ERROR_LIMIT = 400
PATTERN_SECONDS = 0.1
SCHEMA_SECONDS = 0.5       # a tiny schema can point to itself many times and mean years of work
MAX_SCHEMA_CHARS = 50_000
UNSUPPORTED = ("patternProperties", "unevaluatedProperties", "unevaluatedItems")   # they skip our time limit


class TopicPolicy:
    def __init__(self, embedder: Embedder):
        self.embedder = embedder
        self.topic_vectors: dict[str, list[float]] = {}

    async def find_blocked(self, topics: list[str], messages: list[str], is_about) -> str | None:
        """Return the blocked topic a message is about, or None.

        1. The topic's own words appear: blocked at once.
        2. The meaning is far from every topic: allowed at once.
        3. In between: is_about() asks a small model. If that fails, we block, because this check is a safety rule.
        """
        for message in messages:
            for topic in topics:
                if re.search(rf"(?<!\w){re.escape(topic.lower())}(?!\w)", message.lower()):
                    return topic
        pieces = split_text(messages[-1]) if messages else []
        if not pieces:
            return None
        try:
            suspects = await self._related_topics(topics, pieces)
        except TimeoutError:
            suspects = topics  # no time to compare meanings, so the model checks every topic
        for topic in suspects:
            if await is_about(messages[-1], topic):
                return topic
        return None

    async def _related_topics(self, topics: list[str], pieces: list[str]) -> list[str]:
        new = [topic for topic in topics if topic not in self.topic_vectors]
        if new:
            self.topic_vectors |= dict(zip(new, await self.embedder.embed_in_time(new)))
        scores = np.array(await self.embedder.embed_in_time(pieces)) @ np.array([self.topic_vectors[t] for t in topics]).T
        best = scores.max(axis=0)
        return [topic for score, topic in sorted(zip(best, topics), reverse=True) if score >= MAYBE_RELATED]


def split_text(text: str) -> list[str]:
    pieces = [text[i:i + PIECE_CHARS] for i in range(0, len(text), PIECE_CHARS)]
    if len(pieces) > MAX_PIECES:  # keep both ends of a very long text
        pieces = pieces[:MAX_PIECES // 2] + pieces[-MAX_PIECES // 2:]
    return [piece for piece in pieces if piece.strip()]


def bad_schema() -> GatewayError:
    return GatewayError(400, "invalid_schema", "response_format.json_schema.schema is not a valid schema. "
                                               f"References must start with '#', and these are not supported: {', '.join(UNSUPPORTED)}.")


def wanted_schema(body: dict) -> dict | None:
    """The JSON schema a caller asked for. Plain JSON mode is treated as 'any object'."""
    response_format = body.get("response_format") or {}
    if response_format.get("type") == "json_object":
        return {"type": "object"}
    if response_format.get("type") != "json_schema":
        return None
    schema = (response_format.get("json_schema") or {}).get("schema")
    if len(json.dumps(schema)) > MAX_SCHEMA_CHARS:
        raise GatewayError(400, "invalid_schema", f"The JSON schema may have at most {MAX_SCHEMA_CHARS:,} characters.")
    try:
        jsonschema.validators.validator_for(schema).check_schema(schema)
        _refuse_unsafe_parts(schema)
    except (jsonschema.SchemaError, TypeError, AttributeError, ValueError, regex.error, RecursionError) as error:
        raise bad_schema() from error
    return schema


def _refuse_unsafe_parts(part) -> None:
    """The schema comes from the caller, so it may not make us open web addresses or run endless patterns."""
    if isinstance(part, list):
        for item in part:
            _refuse_unsafe_parts(item)
    if not isinstance(part, dict):
        return
    for name in ("$ref", "$dynamicRef"):
        if isinstance(part.get(name), str) and not part[name].startswith("#"):
            raise ValueError(name)
    if any(name in part for name in UNSUPPORTED):
        raise ValueError("unsupported")
    if isinstance(part.get("pattern"), str):
        regex.compile(part["pattern"])
    for item in part.values():
        _refuse_unsafe_parts(item)


def _check_pattern(_, pattern: str, value, __):
    """jsonschema's own check for "pattern" has no time limit."""
    if isinstance(value, str) and not regex.search(pattern, value, timeout=PATTERN_SECONDS):
        yield jsonschema.ValidationError(f"{value[:100]!r} does not match {pattern!r}")


def _validator(schema: dict):
    """The normal jsonschema checks, but they raise TimeoutError when all of them together take too long."""
    stop_at = time.monotonic() + SCHEMA_SECONDS

    def with_time_limit(check):
        def run(validator, rule, value, part):
            if time.monotonic() > stop_at:
                raise TimeoutError
            yield from check(validator, rule, value, part) or ()
        return run

    default = jsonschema.validators.validator_for(schema)
    checks = {name: with_time_limit(check) for name, check in (default.VALIDATORS | {"pattern": _check_pattern}).items()}
    # The empty registry knows no other documents and never downloads one.
    return jsonschema.validators.extend(default, checks)(schema, registry=referencing.Registry())


def check_json(text: str, schema: dict) -> tuple[str, str | None]:
    """Return (clean JSON text, problem). The problem is None when the text is valid."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.removeprefix("```").removeprefix("json")
    text = text.removesuffix("```").strip()
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as error:
        return text, f"it is not valid JSON ({error})"[:ERROR_LIMIT]
    try:
        error = jsonschema.exceptions.best_match(_validator(schema).iter_errors(value))
    except (referencing.exceptions.Unresolvable, RecursionError) as problem:
        raise bad_schema() from problem
    except TimeoutError:
        return text, "checking it against this schema took too long"
    if error:
        place = "/".join(str(part) for part in error.absolute_path) or "the top level"
        return text, f"at {place}: {error.message}"[:ERROR_LIMIT]
    return text, None


def repair_request(body: dict, bad_reply: str, problem: str) -> dict:
    """Show the model its own mistake and ask for a corrected version."""
    return body | {"messages": body["messages"] + [
        {"role": "assistant", "content": bad_reply or "(empty)"},
        {"role": "user", "content": f"Your reply does not match the required JSON schema: {problem}. "
                                    "Reply again with only the corrected JSON."}]}
