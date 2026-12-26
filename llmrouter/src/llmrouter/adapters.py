"""Backend adapters: the only part that touches the network.

`httpx` is an OPTIONAL dependency. The decision engine never imports it, so the
router is usable as a pure policy library with zero installed dependencies — you
can drive your own HTTP client and just call `Router.decide()`.

Each adapter does three jobs:
  1. build the provider-shaped request body (incl. cache_control breakpoints)
  2. send it
  3. **parse the usage counters back out** — this is how the router learns the
     real cache hit rate instead of assuming one
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from .economics import Breakpoint
from .types import Message, SegmentKind


@dataclass(frozen=True)
class Usage:
    """Normalized provider counters.

    The ordinary input, cache-read and cache-write token counts are disjoint
    *billing* buckets, not an inclusive prompt total. Use total_input_tokens
    for the full prompt size. Some providers report automatic-cache misses
    rather than billed writes: those misses teach affinity through the optional
    cache_miss_tokens field, which is not another billing bucket. With no
    override, the explicit write count remains the cache-learning denominator.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model: str | None = None
    raw: Mapping[str, Any] | None = None
    cache_miss_tokens: int | None = None
    # A subset of cache_write_tokens, not an additional charge. If the
    # provider does not expose the TTL breakdown, price writes at the card's
    # default tier (the historical behavior).
    cache_write_1h_tokens: int | None = None
    # Report provenance for decision-side feedback. False means the report
    # contained no explicit billable counter; cache learning may still use
    # optional miss metadata. None preserves direct/legacy Usage callers.
    billable_counters_known: bool | None = None

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def learning_miss_tokens(self) -> int:
        return (self.cache_write_tokens if self.cache_miss_tokens is None
                else self.cache_miss_tokens)

    @property
    def hit_rate(self) -> float:
        total = self.cache_read_tokens + self.learning_miss_tokens
        return self.cache_read_tokens / total if total else 0.0


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage
    model: str
    backend_id: str
    latency_ms: float
    raw: Mapping[str, Any] | None = None


class Transport(Protocol):
    """Minimal async HTTP surface. Satisfied by httpx.AsyncClient."""

    async def post(self, url: str, *, headers: Mapping[str, str] | None = None,
                   json: Mapping[str, Any] | None = None,
                   timeout: float | None = None) -> Any: ...

    def stream(self, method: str, url: str, *,
               headers: Mapping[str, str] | None = None,
               json: Mapping[str, Any] | None = None,
               timeout: float | None = None) -> Any:
        """Async context manager yielding a response with `status_code` and
        `aiter_lines()`. Satisfied by httpx.AsyncClient.stream — the response
        exposes the same JSON payload semantics as `post` when read fully."""
        ...


class ModelAdapter(Protocol):
    name: str

    def build_body(self, messages: Sequence[Message], *, tools: Sequence[Mapping[str, Any]],
                   breakpoints: Sequence[Breakpoint], model: str,
                   cache_key: str | None, **kwargs: Any) -> Mapping[str, Any]: ...

    def parse(self, payload: Mapping[str, Any], *, model: str,
              backend_id: str, latency_ms: float) -> Completion: ...

    def parse_stream_event(self, event: Mapping[str, Any]) -> StreamEvent: ...


# --------------------------------------------------------------------------- #
# Streaming (SSE)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StreamEvent:
    """One parsed provider stream event: a text delta and/or a usage update.

    Usage arrives at different points per provider (Anthropic: message_start +
    message_delta; OpenAI: a final chunk when include_usage is set), so the
    collector keeps the latest non-empty value per field.
    """

    text_delta: str = ""
    usage: Usage | None = None


def parse_sse_line(line: str) -> Mapping[str, Any] | None:
    """`data: {...}` -> dict; anything else (comments, blank, [DONE]) -> None."""
    line = line.strip()
    if not line or not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    obj = json.loads(payload)
    return obj if isinstance(obj, Mapping) else None


def _merge_usage(old: Usage | None, new: Usage | None) -> Usage | None:
    if old is None:
        return new
    if new is None:
        return old

    # OpenAI-style cumulative usage updates contain an inclusive prompt total.
    # Replace all three normalized prompt buckets together, including zeros:
    # merging them independently can reintroduce overlap after a correction.
    whole_prompt = new.raw is not None and (
        new.raw.get("prompt_tokens") is not None
        or (new.raw.get("prompt_cache_hit_tokens") is not None
            and new.raw.get("prompt_cache_miss_tokens") is not None)
    )
    creation = (new.raw or {}).get("cache_creation")
    has_write_split = isinstance(creation, Mapping) and (
        "ephemeral_5m_input_tokens" in creation
        or "ephemeral_1h_input_tokens" in creation
    )

    def latest(a: int, b: int, key: str) -> int:
        # Anthropic puts input counters at message_start and output at
        # message_delta. Preserve absent fields, but accept explicit zeros.
        return b if b or (new.raw is not None and key in new.raw) else a

    return Usage(
        input_tokens=(new.input_tokens if whole_prompt else
                      latest(old.input_tokens, new.input_tokens, "input_tokens")),
        output_tokens=(new.output_tokens if new.raw is not None
                       and "completion_tokens" in new.raw else
                       latest(old.output_tokens, new.output_tokens, "output_tokens")),
        cache_read_tokens=(new.cache_read_tokens if whole_prompt else
                           latest(old.cache_read_tokens, new.cache_read_tokens,
                                  "cache_read_input_tokens")),
        cache_write_tokens=(new.cache_write_tokens if whole_prompt or has_write_split else
                            latest(old.cache_write_tokens, new.cache_write_tokens,
                                   "cache_creation_input_tokens")),
        model=new.model or old.model,
        raw=new.raw or old.raw,
        cache_miss_tokens=(new.cache_miss_tokens if whole_prompt
                           or new.cache_miss_tokens is not None else old.cache_miss_tokens),
        cache_write_1h_tokens=(new.cache_write_1h_tokens if whole_prompt
                               or new.cache_write_1h_tokens is not None
                               or (new.raw is not None
                                   and "cache_creation_input_tokens" in new.raw
                                   and new.cache_write_tokens != old.cache_write_tokens)
                               else old.cache_write_1h_tokens),
    )


# --------------------------------------------------------------------------- #
# Anthropic
# --------------------------------------------------------------------------- #
_SEGMENT_TO_BLOCK = {
    SegmentKind.TOOLS: "tools",
    SegmentKind.SYSTEM: "system",
    SegmentKind.RETRIEVED: "system",
    SegmentKind.HISTORY: "messages",
    SegmentKind.USER: "messages",
}


class AnthropicAdapter:
    """Explicit breakpoints with per-segment TTL.

    Ordering is a HARD constraint: a 1h entry after a 5m entry is rejected or
    silently downgraded. `emit_breakpoints` already enforces this; we re-check
    here because a hand-built request can bypass it.
    """

    name = "anthropic"

    def __init__(self, path: str = "/v1/messages", version: str = "2023-06-01") -> None:
        self.path = path
        self.version = version

    def build_body(self, messages: Sequence[Message], *,
                   tools: Sequence[Mapping[str, Any]],
                   breakpoints: Sequence[Breakpoint],
                   model: str, cache_key: str | None = None,
                   max_tokens: int = 1024, **kwargs: Any) -> Mapping[str, Any]:
        _assert_ttl_ordering(breakpoints)

        ttl_for = {bp.kind: bp.ttl for bp in breakpoints}
        body: dict[str, Any] = {"model": model, "max_tokens": max_tokens}

        if tools:
            tools_out = [dict(t) for t in tools]
            if SegmentKind.TOOLS in ttl_for:
                tools_out[-1]["cache_control"] = _cc(ttl_for[SegmentKind.TOOLS])
            body["tools"] = tools_out

        system_text = "\n".join(m.text for m in messages if m.role == "system")
        if system_text:
            block: dict[str, Any] = {"type": "text", "text": system_text}
            if SegmentKind.SYSTEM in ttl_for:
                block["cache_control"] = _cc(ttl_for[SegmentKind.SYSTEM])
            body["system"] = [block]

        convo = [m for m in messages if m.role != "system"]
        msgs: list[dict[str, Any]] = [{"role": m.role, "content": m.text} for m in convo]
        # Mark the last message so the growing history is incrementally cacheable.
        if msgs and SegmentKind.HISTORY in ttl_for:
            msgs[-1]["cache_control"] = _cc(ttl_for[SegmentKind.HISTORY])
        body["messages"] = msgs
        body.update(kwargs)
        return body

    def parse(self, payload: Mapping[str, Any], *, model: str, backend_id: str,
              latency_ms: float) -> Completion:
        usage = payload.get("usage", {}) or {}
        text = ""
        for block in payload.get("content", []) or []:
            if isinstance(block, Mapping) and block.get("type") == "text":
                text += str(block.get("text", ""))
        return Completion(
            text=text,
            usage=_anthropic_usage(usage, payload.get("model", model))
            or Usage(model=payload.get("model", model), raw=usage),
            model=payload.get("model", model),
            backend_id=backend_id,
            latency_ms=latency_ms,
            raw=payload,
        )

    def parse_stream_event(self, event: Mapping[str, Any]) -> StreamEvent:
        kind = event.get("type")
        if kind == "message_start":
            msg = event.get("message", {}) or {}
            return StreamEvent(usage=_anthropic_usage(msg.get("usage"),
                                                      msg.get("model")))
        if kind == "content_block_delta":
            delta = event.get("delta", {}) or {}
            if delta.get("type") == "text_delta":
                return StreamEvent(text_delta=str(delta.get("text", "")))
            return StreamEvent()
        if kind == "message_delta":
            # Carries the CUMULATIVE output-token count; the collector's
            # latest-non-zero merge handles that.
            return StreamEvent(usage=_anthropic_usage(event.get("usage")))
        if kind == "error":
            err = event.get("error", {}) or {}
            raise RuntimeError(
                f"anthropic stream error: {err.get('type', 'unknown')}: "
                f"{err.get('message', '')}"
            )
        return StreamEvent()


def _anthropic_usage(usage: Mapping[str, Any] | None,
                     model: str | None = None) -> Usage | None:
    if not usage:
        return None
    creation = usage.get("cache_creation") or {}
    has_split = isinstance(creation, Mapping) and (
        "ephemeral_5m_input_tokens" in creation or
        "ephemeral_1h_input_tokens" in creation
    )
    writes_1h = (max(0, int(creation.get("ephemeral_1h_input_tokens", 0) or 0))
                 if has_split else None)
    writes = max(0, int(usage.get("cache_creation_input_tokens", 0) or 0))
    if has_split and usage.get("cache_creation_input_tokens") is None:
        writes = (max(0, int(creation.get("ephemeral_5m_input_tokens", 0) or 0))
                  + (writes_1h or 0))
    return Usage(
        input_tokens=max(0, int(usage.get("input_tokens", 0) or 0)),
        output_tokens=max(0, int(usage.get("output_tokens", 0) or 0)),
        cache_read_tokens=max(0, int(usage.get("cache_read_input_tokens", 0) or 0)),
        cache_write_tokens=writes,
        model=model,
        raw=usage,
        cache_write_1h_tokens=min(writes, writes_1h) if writes_1h is not None else None,
    )


# --------------------------------------------------------------------------- #
# OpenAI
# --------------------------------------------------------------------------- #
class OpenAIAdapter:
    """Automatic caching. We pass `prompt_cache_key` so the provider does
    affinity routing inside its own fleet — the native hook for session stickiness.
    """

    name = "openai"

    def __init__(self, path: str = "/v1/chat/completions") -> None:
        self.path = path

    def build_body(self, messages: Sequence[Message], *,
                   tools: Sequence[Mapping[str, Any]],
                   breakpoints: Sequence[Breakpoint],
                   model: str, cache_key: str | None = None,
                   max_tokens: int = 1024, **kwargs: Any) -> Mapping[str, Any]:
        # TTLs do not translate to OpenAI — a cache_control ttl would be dropped,
        # so we deliberately do not emit breakpoints here.
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": m.role, "content": m.text} for m in messages],
        }
        if tools:
            body["tools"] = [{"type": "function", "function": dict(t)} for t in tools]
        if cache_key:
            body["prompt_cache_key"] = cache_key
        body.update(kwargs)
        if body.get("stream"):
            # Without this the stream carries no usage counters, and the
            # router's learning loop would see a perfect-looking call that
            # taught it nothing.
            body.setdefault("stream_options", {"include_usage": True})
        return body

    def parse(self, payload: Mapping[str, Any], *, model: str, backend_id: str,
              latency_ms: float) -> Completion:
        usage = payload.get("usage", {}) or {}
        choices = payload.get("choices", []) or []
        text = ""
        if choices:
            msg = choices[0].get("message", {}) or {}
            text = str(msg.get("content", "") or "")
        return Completion(
            text=text,
            usage=_openai_usage(usage, payload.get("model", model)),
            model=payload.get("model", model),
            backend_id=backend_id,
            latency_ms=latency_ms,
            raw=payload,
        )

    def parse_stream_event(self, event: Mapping[str, Any]) -> StreamEvent:
        usage = (_openai_usage(event["usage"], event.get("model"))
                 if event.get("usage") else None)
        choices = event.get("choices", []) or []
        if choices:
            delta = choices[0].get("delta", {}) or {}
            text = delta.get("content")
            if text:
                return StreamEvent(text_delta=str(text), usage=usage)
        return StreamEvent(usage=usage)


def _openai_usage(usage: Mapping[str, Any], model: str | None = None) -> Usage:
    """Normalize OpenAI Chat Completions (including compatible endpoints).

    prompt_tokens includes cache reads and explicit writes. An ordinary
    automatic-cache miss is input priced at list rate, not a billed write.
    DeepSeek additionally exposes prompt_cache_{hit,miss}_tokens; use its
    hit counter when the standard details are absent. Missing cache telemetry
    is not evidence of a zero hit rate (e.g. Ollama's compatibility shim).
    """
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, Mapping):
        details = {}
    read = details.get("cached_tokens")
    if read is None:
        read = usage.get("prompt_cache_hit_tokens")
    write = details.get("cache_write_tokens")
    miss = usage.get("prompt_cache_miss_tokens")
    observed_cache = read is not None or write is not None or miss is not None
    writes = max(0, int(write or 0))
    total = usage.get("prompt_tokens")
    if read is None and miss is not None and total is not None:
        read = max(0, int(total) - max(0, int(miss)))
    reads = max(0, int(read or 0))
    if total is None:
        # Some compatible responses expose only a hit/miss breakdown.
        total = reads + max(writes, max(0, int(miss or 0)))
    total = max(0, int(total))
    # A malformed provider response must not produce negative input tokens
    # or bill/learn more prompt tokens than the inclusive total allows.
    reads = min(total, reads)
    writes = min(total - reads, writes)
    return Usage(
        input_tokens=total - reads - writes,
        output_tokens=max(0, int(usage.get("completion_tokens", 0) or 0)),
        cache_read_tokens=reads,
        cache_write_tokens=writes,
        model=model,
        raw=usage,
        cache_miss_tokens=total - reads if observed_cache else None,
    )


# --------------------------------------------------------------------------- #
def _cc(ttl: str) -> dict[str, str]:
    if ttl == "1h":
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def _assert_ttl_ordering(breakpoints: Sequence[Breakpoint]) -> None:
    seen_short = False
    for bp in breakpoints:
        if bp.ttl == "5m":
            seen_short = True
        elif seen_short:
            raise ValueError(
                f"1h breakpoint ({bp.kind.value}) after a 5m breakpoint: the "
                "provider rejects or downgrades this. Reorder longer-TTL first."
            )


def adapter_for(backend_kind: str) -> ModelAdapter:
    kind = backend_kind.lower()
    if "anthropic" in kind or "claude" in kind:
        return AnthropicAdapter()
    if "openai" in kind or "gpt" in kind:
        return OpenAIAdapter()
    # Self-hosted / OpenAI-compatible servers (vLLM, SGLang, TGI, Ollama).
    return OpenAIAdapter()


__all__ = [
    "Usage",
    "Completion",
    "Transport",
    "ModelAdapter",
    "StreamEvent",
    "parse_sse_line",
    "AnthropicAdapter",
    "OpenAIAdapter",
    "adapter_for",
]
