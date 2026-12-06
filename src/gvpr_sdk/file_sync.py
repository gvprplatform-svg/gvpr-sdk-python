from __future__ import annotations

import base64
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeAlias
from urllib.parse import quote

import httpx

from .errors import GvprApiError
from .transport import bounded_body

FileSyncTokenProvider: TypeAlias = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-file-sync-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_RESOLUTIONS = {"local_wins", "remote_wins", "keep_both", "manual"}


def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("File Sync URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("File Sync URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("File Sync URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("File Sync URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _scope_path(organization_id: str, project_id: str, workspace_id: str) -> str:
    for name, value in (("organization_id", organization_id), ("project_id", project_id), ("workspace_id", workspace_id)):
        if not _UUID.fullmatch(value):
            raise TypeError(f"{name} must be a UUID.")
    return (f"/v1/organizations/{organization_id}/projects/{project_id}"
            f"/workspaces/{workspace_id}/sync-sessions")


def _validate_operations(operations: Sequence[Mapping[str, Any]]) -> None:
    if not isinstance(operations, (list, tuple)) or not 1 <= len(operations) <= 4096:
        raise TypeError("File Sync operations must contain 1–4096 entries.")
    seen: set[str] = set()
    aggregate_payload_bytes = 0
    for operation in operations:
        if not isinstance(operation, Mapping):
            raise TypeError("Each File Sync operation must be an object.")
        path = operation.get("path")
        if (not isinstance(path, str) or not path or len(path.encode("utf-8")) > 1024
                or unicodedata.normalize("NFC", path) != path
                or path.startswith("/") or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or any(part in {"", ".", ".."} for part in path.split("/"))):
            raise TypeError("File Sync operation path must be NFC-normalized and workspace-relative.")
        if path in seen:
            raise TypeError("File Sync request contains duplicate paths.")
        seen.add(path)
        kind = operation.get("kind")
        mode = operation.get("mode")
        if mode is not None and mode not in {"100644", "100755", "120000"}:
            raise TypeError("File Sync Git mode is unsupported.")
        payload = operation.get("payload")
        etag = operation.get("base_remote_etag", "")
        if not isinstance(etag, str) or len(etag.encode("utf-8")) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in etag):
            raise TypeError("File Sync base ETag is invalid.")
        if kind == "upsert":
            if not isinstance(payload, str) or len(payload) > 13_981_016:
                raise TypeError("Upsert payload must be bounded base64.")
            try:
                decoded = base64.b64decode(payload, validate=True)
            except (ValueError, TypeError) as exc:
                raise TypeError("Upsert payload must be valid base64.") from exc
            if len(decoded) > 10 * 1024 * 1024:
                raise TypeError("A File Sync upsert exceeds the 10 MiB decoded file limit.")
            aggregate_payload_bytes += len(decoded)
            if aggregate_payload_bytes > 10 * 1024 * 1024:
                raise TypeError("File Sync session exceeds the 10 MiB aggregate decoded-payload limit.")
        elif kind == "delete":
            if not etag or etag == "*" or payload is not None or mode is not None:
                raise TypeError("Delete requires a concrete base remote ETag and no payload or Git mode.")
        else:
            raise TypeError("File Sync operation kind must be upsert or delete.")
        digest = operation.get("base_digest")
        if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise TypeError("Base digest must be lowercase SHA-256.")


class FileSyncClient:
    """Synchronous client for durable File Sync sessions and conflict resolution.

    The application owns authentication. TokenProvider receives the exact service
    audience and scope; mutations are not retried automatically.
    """

    def __init__(
        self, *, file_sync_url: str, token_provider: FileSyncTokenProvider,
        timeout: float = 15.0, transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(file_sync_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(timeout), follow_redirects=False,
            trust_env=False, transport=transport,
        )
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> FileSyncClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, path: str, method: str, scope: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not path.startswith("/v1/") or path.startswith("//") or "\\" in path or any(part in {".", ".."} for part in path.split("?", 1)[0].split("/")):
            raise TypeError("File Sync API path is invalid.")
        token = self._token_provider(_AUDIENCE, (scope,))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid File Sync access token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        content = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else None
        content = bounded_body(content, "file-sync")
        try:
            with self._client.stream(
                method, self._origin + path, content=content, headers=headers, follow_redirects=False,
            ) as response:
                status_code = response.status_code
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > 8 * 1024 * 1024:
                        raise GvprApiError("file-sync", 502, "response_too_large", "File Sync response exceeded 8 MiB.")
                    chunks.append(chunk)
                raw = b"".join(chunks)
        except GvprApiError:
            raise
        except httpx.HTTPError as exc:
            raise GvprApiError("file-sync", 503, "transport_unavailable", str(exc)) from exc
        finally:
            self._client.cookies.clear()
        if status_code < 200 or status_code >= 300:
            message = raw[:2048].decode("utf-8", errors="replace") or "File Sync request failed."
            code = "request_failed"
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("error"), str):
                        code = parsed["error"]
                    if isinstance(parsed.get("message"), str):
                        message = parsed["message"]
            except (ValueError, json.JSONDecodeError):
                pass
            raise GvprApiError("file-sync", status_code, code, message)
        if status_code == 204:
            return {}
        try:
            value = json.loads(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise GvprApiError("file-sync", 502, "invalid_response", "File Sync returned malformed JSON.") from exc
        if not isinstance(value, dict):
            raise GvprApiError("file-sync", 502, "invalid_response", "File Sync returned an invalid response.")
        return value

    def create_session(
        self, organization_id: str, project_id: str, workspace_id: str, *,
        request_id: str, base_revision: int, operations: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        if not isinstance(request_id, str) or not request_id or request_id.strip() != request_id or len(request_id.encode("utf-8")) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in request_id):
            raise TypeError("File Sync requires a stable request ID of 1–128 characters.")
        if not isinstance(base_revision, int) or isinstance(base_revision, bool) or base_revision < 0:
            raise TypeError("File Sync base revision must be a non-negative integer.")
        _validate_operations(operations)
        return self._request(_scope_path(organization_id, project_id, workspace_id), "POST", "file-sync:write",
                             {"request_id": request_id, "base_revision": base_revision, "operations": list(operations)})

    def get_session(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not _UUID.fullmatch(session_id):
            raise TypeError("Sync session ID must be a UUID.")
        return self._request(_scope_path(organization_id, project_id, workspace_id) + "/" + session_id, "GET", "file-sync:read")

    def list_operations(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> list[dict[str, Any]]:
        if not _UUID.fullmatch(session_id):
            raise TypeError("Sync session ID must be a UUID.")
        result = self._request(_scope_path(organization_id, project_id, workspace_id) + "/" + session_id + "/operations", "GET", "file-sync:read")
        items = result.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise GvprApiError("file-sync", 502, "invalid_response", "File Sync returned an invalid operation list.")
        return items

    def list_conflicts(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> list[dict[str, Any]]:
        if not _UUID.fullmatch(session_id):
            raise TypeError("Sync session ID must be a UUID.")
        result = self._request(_scope_path(organization_id, project_id, workspace_id) + "/" + session_id + "/conflicts", "GET", "file-sync:read")
        items = result.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise GvprApiError("file-sync", 502, "invalid_response", "File Sync returned an invalid conflict list.")
        return items

    def resume(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not _UUID.fullmatch(session_id):
            raise TypeError("Sync session ID must be a UUID.")
        return self._request(_scope_path(organization_id, project_id, workspace_id) + "/" + session_id + "/resume", "POST", "file-sync:write", {})

    def cancel(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not _UUID.fullmatch(session_id):
            raise TypeError("Sync session ID must be a UUID.")
        return self._request(_scope_path(organization_id, project_id, workspace_id) + "/" + session_id + "/cancel", "POST", "file-sync:write", {})

    def resolve_conflict(
        self, organization_id: str, project_id: str, workspace_id: str, conflict_id: str, *,
        resolution: str, replacement_content: str | None = None,
    ) -> dict[str, Any]:
        if not _UUID.fullmatch(conflict_id):
            raise TypeError("Conflict ID must be a UUID.")
        if resolution not in _RESOLUTIONS:
            raise TypeError("Unsupported File Sync conflict resolution.")
        if resolution == "manual":
            if not isinstance(replacement_content, str) or len(replacement_content) > 13_981_016:
                raise TypeError("Manual resolution requires bounded base64 replacement content.")
            try:
                decoded = base64.b64decode(replacement_content, validate=True)
            except (ValueError, TypeError) as exc:
                raise TypeError("Manual replacement content must be valid base64.") from exc
            if len(decoded) > 10 * 1024 * 1024:
                raise TypeError("Manual replacement content exceeds the 10 MiB decoded file limit.")
        elif replacement_content is not None:
            raise TypeError("Replacement content is only valid for manual resolution.")
        body: dict[str, Any] = {"resolution": resolution}
        if replacement_content is not None:
            body["replacement_content"] = replacement_content
        return self._request(_scope_path(organization_id, project_id, workspace_id) + "/conflicts/" + conflict_id + "/resolve", "POST", "file-sync:resolve", body)
