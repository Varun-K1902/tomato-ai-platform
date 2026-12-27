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
CONVERSATION_CHARS = 20_000
ERROR_LIMIT = 400
PATTERN_SECONDS = 0.1
SCHEMA_SECONDS = 0.5       # a tiny schema can point to itself many times and mean years of work
MAX_SCHEMA_CHARS = 50_000
UNSUPPORTED = ("patternProperties", "unevaluatedProperties", "unevaluatedItems")   # they skip our time limit


class TopicPolicy:
    def __init__(self, embedder: Embedder):
        self.embedder = embedder
        self.topic_vectors: dict[str, list[float]] = {}

    async def find_blocked(self, topics: list[str], messages: list[dict], is_about) -> list[str]:
        """Return the blocked topics this conversation may be about. An empty list means it is allowed.

        1. No topic's own words are used and the meaning is far from all of them: allowed at once.
        2. Otherwise is_about() asks a small model, because "office politics at lunch" is harmless.
        3. No model gave a clear answer: never let it through, because this check is a safety rule.
        """
        named = [topic for topic in topics if names_topic(topic, messages)]
        suspects = named or await self._find_suspects(topics, messages)
        if not suspects:
            return []
        answer = await is_about(as_conversation(messages), suspects)
        if answer is None and not named:
            raise GatewayError(503, "topic_check_failed", "No model could check this message against the team's blocked "
                                                          "topics, so it was not answered. Try again shortly.")
        return [] if answer is False else suspects

    async def _find_suspects(self, topics: list[str], messages: list[dict]) -> list[str]:
        pieces = shorten([piece for message in messages for piece in split_text(text_of(message))])
        if not pieces:
            return []
        try:
            return await self._related_topics(topics, pieces)
        except TimeoutError:
            return topics  # no time to compare meanings, so the model checks every topic

    async def _related_topics(self, topics: list[str], pieces: list[str]) -> list[str]:
        new = [topic for topic in topics if topic not in self.topic_vectors]
        if new:
            self.topic_vectors |= dict(zip(new, await self.embedder.embed_in_time(new)))
        scores = np.array(await self.embedder.embed_in_time(pieces)) @ np.array([self.topic_vectors[t] for t in topics]).T
        best = scores.max(axis=0)
        return [topic for score, topic in sorted(zip(best, topics), reverse=True) if score >= MAYBE_RELATED]


def names_topic(topic: str, messages: list[dict]) -> bool:
    """Only the user's messages count, because a system prompt may say "never discuss cricket betting"."""
    pattern = re.compile(rf"(?<!\w){re.escape(topic.lower())}(?!\w)")
    return any(message["role"] == "user" and pattern.search(text_of(message).lower()) for message in messages)


def text_of(message: dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content)
    return content


def split_text(text: str) -> list[str]:
    pieces = [text[i:i + PIECE_CHARS] for i in range(0, len(text), PIECE_CHARS)]
    return [piece for piece in pieces if piece.strip()]


def shorten(pieces: list[str]) -> list[str]:
    """Keep both ends of a very long conversation."""
    return pieces if len(pieces) <= MAX_PIECES else pieces[:MAX_PIECES // 2] + pieces[-MAX_PIECES // 2:]


def as_conversation(messages: list[dict]) -> str:
    text = "\n".join(f"{message['role']}: {text_of(message)}" for message in messages)
    half = CONVERSATION_CHARS // 2
    return text if len(text) <= CONVERSATION_CHARS else f"{text[:half]}\n...\n{text[-half:]}"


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
        _refuse_unsafe_parts(_without_dialect(schema))
    except (jsonschema.SchemaError, TypeError, AttributeError, ValueError, regex.error, RecursionError) as error:
        raise bad_schema() from error
    return schema


def _without_dialect(schema: dict) -> dict:
    return {key: value for key, value in schema.items() if key != "$schema"}


def _refuse_unsafe_parts(part) -> None:
    """The schema comes from the caller, so it may not make us open web addresses or run endless patterns."""
    if isinstance(part, list):
        for item in part:
            _refuse_unsafe_parts(item)
    if not isinstance(part, dict):
        return
    if isinstance(part.get("$schema"), str):  # it would switch to other checks, without our time limit
        raise ValueError("$schema")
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
    return jsonschema.validators.extend(default, checks)(_without_dialect(schema), registry=referencing.Registry())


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
