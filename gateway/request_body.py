"""Checks a request and fills in a registered prompt."""
import json
import re

from gateway.config_store import ConfigStore
from gateway.errors import GatewayError
from gateway.record import RequestRecord
from shared.pii import Redactor

ROLES = {"system", "developer", "user", "assistant", "tool"}
RANGES = {"temperature": (0, 2), "top_p": (0, 1), "presence_penalty": (-2, 2), "frequency_penalty": (-2, 2)}
VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def bad_request(message: str) -> GatewayError:
    return GatewayError(400, "invalid_request", message)


def validate(body: dict) -> None:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise bad_request("'messages' must be a list with at least one message.")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise bad_request(f"Every message needs a 'role', one of: {', '.join(sorted(ROLES))}.")
        if not isinstance(message.get("content"), (str, list, type(None))):
            raise bad_request("'content' must be text or a list of parts.")
        if message.get("content") is None and message["role"] not in ("assistant", "tool"):
            raise bad_request(f"A {message['role']} message needs 'content'.")
        if isinstance(message.get("content"), list) and not all(isinstance(p, dict) for p in message["content"]):
            raise bad_request("Every part of 'content' must be an object.")
    if body.get("n") not in (None, 1):
        raise bad_request("Only n=1 is supported.")
    for name in ("max_tokens", "max_completion_tokens"):
        value = body.get(name)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise bad_request(f"'{name}' must be a whole number above 0.")
    for name, (low, high) in RANGES.items():
        value = body.get(name)
        if value is not None and (type(value) not in (int, float) or not low <= value <= high):
            raise bad_request(f"'{name}' must be a number from {low} to {high}.")
    for name in ("response_format", "stream_options"):
        if not isinstance(body.get(name), (dict, type(None))):
            raise bad_request(f"'{name}' must be an object.")


async def fill_in_prompt(body: dict, config: ConfigStore, record: RequestRecord) -> dict:
    """Replace {"prompt": {"name", "variables", "version"}} with the text of a registered prompt."""
    wanted = body.get("prompt")
    if not wanted:
        return body
    if not isinstance(wanted, dict) or not isinstance(wanted.get("name"), str):
        raise bad_request("'prompt' must look like {\"name\": \"...\", \"variables\": {...}}.")
    if not isinstance(wanted.get("version"), (int, type(None))):
        raise bad_request("'prompt.version' must be a whole number.")
    prompt = await config.prompt(wanted["name"], wanted.get("version"))
    if not prompt:
        raise GatewayError(404, "prompt_not_found", f"No live version of prompt '{wanted['name']}' was found.")
    text = render(prompt["template"], wanted.get("variables") or {})
    record.prompt_name, record.prompt_version = wanted["name"], prompt["version"]
    if body.get("messages"):
        messages = [{"role": "system", "content": text}, *body["messages"]]
    else:
        messages = [{"role": "user", "content": text}]
    return body | {"messages": messages}


def render(template: str, variables: dict) -> str:
    missing = sorted(set(VARIABLE.findall(template)) - set(variables))
    if missing:
        raise bad_request(f"The prompt needs these variables: {', '.join(missing)}.")
    return VARIABLE.sub(lambda match: str(variables[match.group(1)]), template)


def redact_messages(messages: list[dict], redactor: Redactor) -> list[dict]:
    """Hide personal data everywhere in the messages. The role and the id of a tool call must stay as they are."""
    clean = []
    for message in messages:
        message = {"content": None} | {key: value if key in ("role", "tool_call_id", "tool_calls") else
                                       redactor.redact_all(value) for key, value in message.items()}
        if message.get("tool_calls"):
            message["tool_calls"] = [_redact_tool_call(call, redactor) for call in message["tool_calls"]]
        clean.append(message)
    return clean


def _redact_tool_call(call: dict, redactor: Redactor) -> dict:
    function = call.get("function") or {}
    return call | {"function": function | {"arguments": _redact_arguments(function.get("arguments"), redactor)}}


def _redact_arguments(arguments, redactor: Redactor):
    """Arguments are JSON inside a text. We change the values inside, so {"phone": 9876543210} stays valid JSON."""
    def hide_number(digits: str) -> int | str:
        clean = redactor.redact(digits)
        return int(digits) if clean == digits else clean

    try:
        return json.dumps(redactor.redact_all(json.loads(arguments, parse_int=hide_number)), ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return redactor.redact_all(arguments)


def redact_tools(body: dict, redactor: Redactor) -> dict:
    """Descriptions of tools and JSON schemas are text for the model too."""
    return body | {name: redactor.redact_all(body[name]) for name in ("tools", "response_format") if body.get(name)}
