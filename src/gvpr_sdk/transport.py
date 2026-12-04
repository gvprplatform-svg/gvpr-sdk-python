from __future__ import annotations

import json
from typing import Any, Mapping

import httpx

from .errors import GvprApiError

MAX_REQUEST_BYTES = 16 * 1024 * 1024
DEFAULT_RESPONSE_BYTES = 8 * 1024 * 1024


class BoundedResponse:
    def __init__(self, status_code: int, headers: Mapping[str, str], content: bytes) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers)
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.content)


def bounded_request(client: httpx.Client, method: str, url: str, *, service: str,
                    max_response_bytes: int = DEFAULT_RESPONSE_BYTES, **kwargs: Any) -> BoundedResponse:
    if not isinstance(max_response_bytes, int) or isinstance(max_response_bytes, bool) or max_response_bytes < 1:
        raise ValueError("Response byte limit must be a positive integer.")
    try:
        with client.stream(method, url, **kwargs) as response:
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_response_bytes:
                raise GvprApiError(service, 502, "response_too_large",
                                   f"{service} response exceeded {max_response_bytes} bytes.")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_response_bytes:
                    raise GvprApiError(service, 502, "response_too_large",
                                       f"{service} response exceeded {max_response_bytes} bytes.")
                chunks.append(chunk)
            return BoundedResponse(response.status_code, response.headers, b"".join(chunks))
    except GvprApiError:
        raise
    except httpx.HTTPError:
        raise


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
