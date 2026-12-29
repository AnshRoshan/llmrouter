"""Bounded source-checkout loader for the shared synthetic text-chat fixture."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import sys

FIXTURE = Path(__file__).with_name("text-chat-golden-v1.json")
SCHEMA = "llmrouter-text-chat-golden-v1"
MAX_FIXTURE_BYTES = 16 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def fields(value, keys):
    return type(value) is dict and set(value) == set(keys)


def identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def pair(value):
    require(fields(value, ("model_id", "backend_id"))
            and all(identifier(x) for x in value.values()), "invalid fixture pair")
    return value["model_id"], value["backend_id"]


def validate(raw):
    """Strict fixture envelope, case/pair binding and actual core fleet parser."""
    require(type(raw) is bytes and 0 < len(raw) <= MAX_FIXTURE_BYTES, "fixture byte limit")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate fixture field")
            result[key] = value
        return result

    def integer(text):
        require(len(text) <= 20, "fixture integer limit")
        return int(text)

    def number(text):
        require(len(text) <= 64, "fixture number limit")
        value = float(text)
        require(math.isfinite(value), "nonfinite fixture number")
        return value

    def constant(_):
        raise ValueError("nonfinite fixture constant")

    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                         parse_int=integer, parse_float=number, parse_constant=constant)
    except (RecursionError, UnicodeError):
        raise ValueError("invalid fixture JSON") from None
    require(fields(doc, ("schema", "case_id", "request", "allowed_pairs", "expected_pair",
                         "fleet", "unsupported_tool"))
            and doc["schema"] == SCHEMA and identifier(doc["case_id"]), "invalid fixture envelope")
    request = doc["request"]
    require(fields(request, ("messages", "temperature", "max_tokens", "stream")),
            "invalid fixture request")
    messages = request["messages"]
    require(type(messages) is list and 1 <= len(messages) <= 8, "invalid fixture messages")
    for message in messages:
        require(fields(message, ("role", "content"))
                and message["role"] in ("system", "user", "assistant")
                and type(message["content"]) is str, "invalid fixture message")
        try:
            length = len(message["content"].encode("utf-8"))
        except UnicodeError:
            raise ValueError("invalid fixture message") from None
        require(0 < length <= 1024, "invalid fixture message")
    require(type(request["temperature"]) in (int, float) and 0 <= request["temperature"] <= 2
            and type(request["max_tokens"]) is int and 16 <= request["max_tokens"] <= 4096
            and request["stream"] is False, "invalid fixture generation controls")

    allowed = doc["allowed_pairs"]
    require(type(allowed) is list and len(allowed) == 2, "fixture requires two exact pairs")
    pairs = {pair(p) for p in allowed}
    require(len(pairs) == 2 and len({p[0] for p in pairs}) == len({p[1] for p in pairs}) == 2
            and pair(doc["expected_pair"]) in pairs, "invalid fixture expected pair")

    # Reuse the actual source checkout's strict fleet parser rather than
    # reinventing its pricing, cache or configuration schema in a test.
    fleet = doc["fleet"]
    require(fields(fleet, ("schema", "models", "backends")) and fleet["schema"] == "llmrouter-fleet-v1",
            "invalid fixture fleet envelope")
    src = Path(__file__).resolve().parents[2] / "llmrouter" / "src"
    original_path = sys.path[:]
    try:
        sys.path.insert(0, str(src))
        from llmrouter.fleet_config import parse_fleet
        parse_fleet(fleet)
    finally:
        sys.path[:] = original_path
    require({m["model_id"] for m in fleet["models"]} == {p[0] for p in pairs}
            and len(fleet["models"]) == len(fleet["backends"]) == 2
            and all(len(b["models"]) == 1 for b in fleet["backends"])
            and {(b["models"][0], b["backend_id"]) for b in fleet["backends"]} == pairs,
            "fixture fleet differs from exact pairs")

    tool = doc["unsupported_tool"]
    require(fields(tool, ("type", "function")) and tool["type"] == "function"
            and fields(tool["function"], ("name", "parameters")) and identifier(tool["function"]["name"])
            and tool["function"]["parameters"] == {"type": "object", "properties": {}},
            "invalid fixture unsupported tool")
    return doc


def load():
    with FIXTURE.open("rb") as stream:
        return validate(stream.read(MAX_FIXTURE_BYTES + 1))
