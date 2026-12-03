"""Shared primitives for desktop runtime modules."""

from __future__ import annotations

from datetime import datetime, timezone
from importlib import import_module
import json
from typing import Any
from uuid import uuid4

from .protocol import sha256_hex


_TERMINAL = frozenset({"completed", "verified", "already_verified", "failed", "failed_provider", "cancelled"})


class ServiceError(RuntimeError):
    """A desktop service failure with an HTTP status and a stable wire error code."""

    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code or {
            400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict",
            413: "too_large", 429: "rate_limited", 503: "unavailable",
        }.get(status, "service_error")


def utc_now() -> str:
    """Return the current UTC time as an ISO 8601 timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    """Serialize state deterministically, rejecting non-finite numbers."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _id(kind: str) -> str:
    """Generate a type-prefixed identifier."""
    return f"{kind}_{uuid4().hex}"


def _module(name: str) -> Any:
    """Import an optional desktop sibling without masking errors in its dependencies."""
    try:
        return import_module(f".{name}", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.{name}":
            raise
        return None


def _hash(data: bytes | None) -> str | None:
    """Hash file bytes, preserving None for a missing file."""
    return sha256_hex(data) if data is not None else None


def _text(value: object, label: str, *, limit: int = 32_000) -> str:
    """Validate and trim non-empty, bounded UTF-8 text."""
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ServiceError(400, f"{label} must be a non-empty string of at most {limit} characters.")
    value.encode("utf-8")
    return value.strip()
