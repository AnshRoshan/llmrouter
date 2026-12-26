"""Versioned, language-independent identity material. No provider/network I/O.

This is deliberately a small JSON value encoding, not JSON text canonicalization.
It never coerces a custom object to a string or hashes replacement characters.
"""
from __future__ import annotations

import hashlib
import math
import struct
from dataclasses import dataclass
from typing import Any

LEGACY_V1 = "legacy-v1"
CANONICAL_V2 = "canonical-v2"
MAX_DEPTH = 64
MAX_BYTES = 16 * 1024 * 1024
MAX_SAFE_INTEGER = (1 << 53) - 1
_PREFIX = b"llmrouter-identity-v2\0"


def _utf8(value: str) -> bytes:
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeError:
        raise ValueError("canonical identity requires Unicode scalar strings") from None


def canonical_encode(value: Any) -> bytes:
    """Encode supported JSON values (and tuples) with typed, length-framed bytes.

    Numbers are finite IEEE-754 binary64; integer-valued numbers must be safe
    integers, and negative zero is normalized. Object keys sort by UTF-8 bytes.
    The depth/size bounds also reject cycles without unbounded recursion.
    """
    out = bytearray()

    def append(data: bytes) -> None:
        if len(out) + len(data) > MAX_BYTES:
            raise ValueError("canonical identity exceeds byte limit")
        out.extend(data)

    def length(n: int) -> bytes:
        if not 0 <= n <= MAX_BYTES:
            raise ValueError("canonical identity exceeds byte limit")
        return struct.pack(">I", n)

    def visit(item: Any, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise ValueError("canonical identity exceeds nesting limit")
        kind = type(item)
        if item is None:
            append(b"n")
        elif kind is bool:
            append(b"t" if item else b"f")
        elif kind in (int, float):
            if (kind is int and abs(item) > MAX_SAFE_INTEGER
                    or not math.isfinite(item)
                    or item == int(item) and abs(item) > MAX_SAFE_INTEGER):
                raise ValueError("canonical identity requires finite numbers and safe integers")
            append(b"d" + struct.pack(">d", 0.0 if item == 0 else item))
        elif kind is str:
            data = _utf8(item)
            append(b"s" + length(len(data)))
            append(data)
        elif kind in (list, tuple):
            append(b"a" + length(len(item)))
            for child in item:
                visit(child, depth + 1)
        elif kind is dict:
            if any(type(key) is not str for key in item):
                raise ValueError("canonical identity requires string object keys")
            keys = sorted((_utf8(key), key) for key in item)
            append(b"o" + length(len(keys)))
            for _, key in keys:
                visit(key, depth + 1)
                visit(item[key], depth + 1)
        else:
            raise ValueError("canonical identity supports only JSON values")
    visit(value, 0)
    return bytes(out)


def canonical_digest(domain: str, value: Any) -> str:
    """128-bit SHA-256 prefix of a versioned, domain-separated value."""
    if type(domain) is not str or not domain:
        raise ValueError("canonical identity requires a nonempty domain")
    return hashlib.sha256(_PREFIX + canonical_encode([domain, value])).hexdigest()[:32]


@dataclass(frozen=True)
class IdentityConfig:
    """Operator-owned namespace. Never derive this configuration from a request."""
    scheme: str = LEGACY_V1
    namespace: str | None = None

    def __post_init__(self) -> None:
        if self.scheme == LEGACY_V1:
            if self.namespace is not None:
                raise ValueError("identity namespace requires canonical-v2")
        elif self.scheme == CANONICAL_V2:
            n = self.namespace
            if (type(n) is not str or not 1 <= len(n) <= 128
                    or not n.strip(" ") or any(ord(ch) < 32 or ord(ch) == 127 for ch in n)):
                raise ValueError("canonical-v2 requires an operator identity namespace (1–128 characters)")
            _utf8(n)
        else:
            raise ValueError("unknown identity scheme")


DEFAULT_IDENTITY = IdentityConfig()
