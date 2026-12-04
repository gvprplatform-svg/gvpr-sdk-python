from __future__ import annotations

import json
from typing import Any

from .errors import GvprApiError

MAX_REQUEST_BYTES = 16 * 1024 * 1024


def bounded_json_body(value: Any, service: str, max_bytes: int = MAX_REQUEST_BYTES) -> bytes:
    try:
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise GvprApiError(service, 400, "invalid_request", "Request could not be serialized as JSON.") from exc
    if len(encoded) > max_bytes:
        raise GvprApiError(service, 413, "request_too_large", f"Request exceeded {max_bytes} bytes.")
    return encoded


def bounded_body(value: bytes | str | None, service: str, max_bytes: int = MAX_REQUEST_BYTES) -> bytes | None:
    if value is None:
        return None
    encoded = value.encode("utf-8") if isinstance(value, str) else value
    if not isinstance(encoded, bytes):
        raise TypeError("Request body must be bytes, text, or None.")
    if len(encoded) > max_bytes:
        raise GvprApiError(service, 413, "request_too_large", f"Request exceeded {max_bytes} bytes.")
    return encoded
