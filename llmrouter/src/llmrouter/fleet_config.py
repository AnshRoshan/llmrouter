"""Strict, operator-owned model/deployment registry for decision-only routing.

No network traffic, provider credentials, URLs, registry discovery, or bundled
fallback cards. Rates and performance values are operator estimates.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from .backends import BackendRegistry, BackendSpec
from .pricing import CacheSemantics, PairTariff, PriceCard, PriceRegistry
from .types import DeploymentClass, WorkloadClass

FLEET_SCHEMA = "llmrouter-fleet-v1"
FLEET_SCHEMA_V2 = "llmrouter-fleet-v2"
MAX_CONFIG_BYTES = 1024 * 1024
_MAX_NUMBER = 1_000_000_000
_MAX_INT = 2_147_483_647
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+~%-]{0,127}")
# Preserve ordinary model:version IDs while rejecting URI-like credentials
# and schemes that commonly identify a location/resource rather than a model.
_URI_PREFIX = re.compile(r"^(?:https?|wss?|ftps?|file|data|mailto|ssh|s3|gs|urn|tel|ldaps?|redis|rediss|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|amqps?):", re.IGNORECASE)
_MODEL_REQUIRED = (
    "model_id", "input_per_mtok", "output_per_mtok", "context_window",
    "supports_tools", "supports_vision", "quality_prior", "p50_latency_ms", "cache",
)
_CACHE_REQUIRED = (
    "read_mult", "write_mult_5m", "write_mult_1h", "min_cacheable_tokens",
    "ttl_options", "ttl_refreshes_on_hit", "supports_mixed_ttl", "max_breakpoints",
)
_BACKEND_REQUIRED = ("backend_id", "models", "deployment")
_BACKEND_OPTIONAL = (
    "priority", "timeout_s", "max_concurrency", "cold_start_risk", "cost_factor",
    "capacity_rps",
)
_WORKLOADS = tuple(w.value for w in WorkloadClass)
_DEPLOYMENTS = tuple(d.value for d in DeploymentClass)


def _obj(value: Any, field: str, required: tuple[str, ...],
         optional: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field}: expected an object")
    if set(value) - set(required) - set(optional):
        raise ValueError(f"{field}: unknown fields")
    for key in required:
        if key not in value:
            raise ValueError(f"{field}.{key}: required")
    return value


def _arr(value: Any, field: str, *, nonempty: bool = False) -> list[Any]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{field}: expected {'a nonempty' if nonempty else 'an'} array")
    return value


def _choice(value: Any, field: str, options: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"{field}: expected one of {', '.join(options)}")
    return value


def _id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{field}: expected non-sensitive identifier (1-128 ASCII characters)")
    if ("://" in value or _URI_PREFIX.match(value)
            or ("@" in value and ":" in value.split("@", 1)[0])):
        raise ValueError(f"{field}: URL-like identifiers are not accepted")
    return value


def _ids(value: Any, field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    result = tuple(_id(v, f"{field}[{i}]")
                   for i, v in enumerate(_arr(value, field, nonempty=nonempty)))
    if len(set(result)) != len(result):
        raise ValueError(f"{field}: duplicate identifiers")
    return result


def _num(value: Any, field: str, *, maximum: float = _MAX_NUMBER,
         positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field}: expected a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{field}: number out of range") from None
    if (not math.isfinite(number) or not 0 <= number <= maximum
            or (positive and number == 0)):
        raise ValueError(f"{field}: number out of range")
    return number


def _int(value: Any, field: str, *, minimum: int = 0,
         maximum: int = _MAX_INT) -> int:
    # JS has one JSON number type; accept 1.0 as the same integral value.
    number = _num(value, field, maximum=maximum)
    if number < minimum or not number.is_integer():
        raise ValueError(f"{field}: expected an integer in range")
    return int(number)


def _bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field}: expected a boolean")
    return value


def _cache(value: Any, field: str) -> CacheSemantics:
    obj = _obj(value, field, _CACHE_REQUIRED)
    ttls = tuple(_choice(v, f"{field}.ttl_options[{i}]", ("5m", "1h"))
                 for i, v in enumerate(_arr(obj["ttl_options"], f"{field}.ttl_options")))
    if len(set(ttls)) != len(ttls):
        raise ValueError(f"{field}.ttl_options: duplicate TTL")
    if ttls and "5m" not in ttls:
        raise ValueError(f"{field}.ttl_options: 1h-only TTL is not supported")
    mixed = _bool(obj["supports_mixed_ttl"], f"{field}.supports_mixed_ttl")
    breakpoints = _int(obj["max_breakpoints"], f"{field}.max_breakpoints")
    if mixed and (set(ttls) != {"5m", "1h"} or breakpoints < 2):
        raise ValueError(f"{field}: mixed TTL requires both tiers and at least two breakpoints")
    if not ttls and breakpoints:
        raise ValueError(f"{field}: breakpoints require a TTL tier")
    return CacheSemantics(
        read_mult=_num(obj["read_mult"], f"{field}.read_mult"),
        write_mult_5m=_num(obj["write_mult_5m"], f"{field}.write_mult_5m"),
        write_mult_1h=_num(obj["write_mult_1h"], f"{field}.write_mult_1h"),
        min_cacheable_tokens=_int(obj["min_cacheable_tokens"], f"{field}.min_cacheable_tokens"),
        ttl_options=ttls,
        ttl_refreshes_on_hit=_bool(obj["ttl_refreshes_on_hit"], f"{field}.ttl_refreshes_on_hit"),
        supports_mixed_ttl=mixed,
        max_breakpoints=breakpoints,
    )


def _model(value: Any, field: str) -> PriceCard:
    obj = _obj(value, field, _MODEL_REQUIRED, ("residency_tags", "deployment"))
    prior = _obj(obj["quality_prior"], f"{field}.quality_prior", _WORKLOADS)
    return PriceCard(
        model_id=_id(obj["model_id"], f"{field}.model_id"),
        input_per_mtok=_num(obj["input_per_mtok"], f"{field}.input_per_mtok"),
        output_per_mtok=_num(obj["output_per_mtok"], f"{field}.output_per_mtok"),
        cache=_cache(obj["cache"], f"{field}.cache"),
        context_window=_int(obj["context_window"], f"{field}.context_window", minimum=1),
        supports_tools=_bool(obj["supports_tools"], f"{field}.supports_tools"),
        supports_vision=_bool(obj["supports_vision"], f"{field}.supports_vision"),
        deployment=DeploymentClass(_choice(obj.get("deployment", "api"), f"{field}.deployment", _DEPLOYMENTS)),
        residency_tags=frozenset(_ids(obj.get("residency_tags", []), f"{field}.residency_tags")),
        quality_prior={k: _num(prior[k], f"{field}.quality_prior.{k}", maximum=1) for k in _WORKLOADS},
        p50_latency_ms=_num(obj["p50_latency_ms"], f"{field}.p50_latency_ms"),
    )


def _backend(value: Any, field: str) -> BackendSpec:
    obj = _obj(value, field, _BACKEND_REQUIRED, _BACKEND_OPTIONAL)
    cap = obj.get("capacity_rps")
    return BackendSpec(
        backend_id=_id(obj["backend_id"], f"{field}.backend_id"),
        deployment=DeploymentClass(_choice(obj["deployment"], f"{field}.deployment", _DEPLOYMENTS)),
        models=_ids(obj["models"], f"{field}.models", nonempty=True),
        priority=_int(obj.get("priority", 0), f"{field}.priority"),
        timeout_s=_num(obj.get("timeout_s", 60), f"{field}.timeout_s", positive=True),
        max_concurrency=_int(obj.get("max_concurrency", 64), f"{field}.max_concurrency", minimum=1),
        cold_start_risk=_num(obj.get("cold_start_risk", 0), f"{field}.cold_start_risk", maximum=1),
        cost_factor=_num(obj.get("cost_factor", 1), f"{field}.cost_factor"),
        capacity_rps=None if cap is None else _num(cap, f"{field}.capacity_rps", positive=True),
    )


def parse_fleet(value: Any) -> tuple[PriceRegistry, BackendRegistry]:
    """Validate a parsed JSON value and construct independent registries.

    Use parse_fleet_json or load_fleet for files; they also reject duplicate
    JSON object keys that a general-purpose JSON parser may discard.
    """
    cfg = _obj(value, "fleet", ("schema", "models", "backends"), ("pair_tariffs",))
    schema = _choice(cfg["schema"], "fleet.schema", (FLEET_SCHEMA, FLEET_SCHEMA_V2))
    if schema == FLEET_SCHEMA and "pair_tariffs" in cfg:
        raise ValueError("fleet: unknown fields")
    if schema == FLEET_SCHEMA_V2 and "pair_tariffs" not in cfg:
        raise ValueError("fleet.pair_tariffs: required")
    cards: dict[str, PriceCard] = {}
    for i, value in enumerate(_arr(cfg["models"], "fleet.models", nonempty=True)):
        card = _model(value, f"fleet.models[{i}]")
        if card.model_id in cards:
            raise ValueError("fleet.models: duplicate model ID")
        cards[card.model_id] = card
    backends: list[BackendSpec] = []
    backend_ids: set[str] = set()
    covered: set[str] = set()
    for i, value in enumerate(_arr(cfg["backends"], "fleet.backends", nonempty=True)):
        backend = _backend(value, f"fleet.backends[{i}]")
        if backend.backend_id in backend_ids:
            raise ValueError("fleet.backends: duplicate backend ID")
        if set(backend.models) - cards.keys():
            raise ValueError(f"fleet.backends[{i}].models: unknown model ID")
        backend_ids.add(backend.backend_id)
        covered.update(backend.models)
        backends.append(backend)
    if cards.keys() - covered:
        raise ValueError("fleet.models: each model must have an explicit backend")
    pair_tariffs: list[PairTariff] = []
    if schema == FLEET_SCHEMA_V2:
        specs = {spec.backend_id: spec for spec in backends}
        seen: set[tuple[str, str]] = set()
        rate_fields = (
            "input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
            "cache_write_5m_per_mtok", "cache_write_1h_per_mtok",
        )
        rows = _arr(cfg["pair_tariffs"], "fleet.pair_tariffs", nonempty=True)
        if len(rows) > sum(len(spec.models) for spec in backends):
            raise ValueError("fleet.pair_tariffs: exceeds configured pair count")
        for i, value in enumerate(rows):
            field = f"fleet.pair_tariffs[{i}]"
            row = _obj(value, field, ("model_id", "backend_id", *rate_fields))
            model_id = _id(row["model_id"], f"{field}.model_id")
            backend_id = _id(row["backend_id"], f"{field}.backend_id")
            pair = (model_id, backend_id)
            spec = specs.get(backend_id)
            if spec is None or model_id not in spec.models:
                raise ValueError(f"{field}: unknown model/backend pair")
            if pair in seen:
                raise ValueError("fleet.pair_tariffs: duplicate exact pair")
            seen.add(pair)
            pair_tariffs.append(PairTariff(
                model_id, backend_id,
                *(_num(row[key], f"{field}.{key}") for key in rate_fields),
            ))

    # Passing an explicit mapping is intentional: do not reintroduce bundled
    # defaults or implicit wildcard backend membership.
    return PriceRegistry(cards, pair_tariffs), BackendRegistry(backends)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("fleet: duplicate JSON object field")
        result[key] = value
    return result


def _nonfinite(_value: str) -> None:
    raise ValueError("fleet: invalid JSON numeric constant")


def parse_fleet_json(text: str) -> tuple[PriceRegistry, BackendRegistry]:
    if not isinstance(text, str):
        raise ValueError("fleet: expected JSON text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise ValueError("fleet: invalid UTF-8") from None
    if size > MAX_CONFIG_BYTES:
        raise ValueError("fleet: JSON exceeds 1 MiB")
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_nonfinite)
    except (json.JSONDecodeError, RecursionError):
        # Do not echo malformed config contents (which may include credentials).
        raise ValueError("fleet: invalid JSON") from None
    return parse_fleet(data)


def load_fleet_with_digest(path: str | Path) -> tuple[PriceRegistry, BackendRegistry, str]:
    """Read and validate one bounded file; hash exactly the bytes parsed."""
    with open(path, "rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("fleet: JSON exceeds 1 MiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise ValueError("fleet: invalid UTF-8") from None
    prices, backends = parse_fleet_json(text)
    return prices, backends, hashlib.sha256(raw).hexdigest()


def load_fleet(path: str | Path) -> tuple[PriceRegistry, BackendRegistry]:
    """Read and validate an operator-owned UTF-8 JSON file."""
    prices, backends, _ = load_fleet_with_digest(path)
    return prices, backends


__all__ = ["FLEET_SCHEMA", "FLEET_SCHEMA_V2", "load_fleet", "load_fleet_with_digest",
           "parse_fleet", "parse_fleet_json"]
