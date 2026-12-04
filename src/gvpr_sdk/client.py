from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal, TypeAlias
from urllib.parse import quote, urlencode

import httpx

from .transport import bounded_body, bounded_request

from .errors import GvprApiError
from .types import (
    CancelResult, ExecutionAttachResponse, FileEntry, FileList, ReadFileResult,
    SnapshotDetail, SnapshotList, SnapshotRestoreResult, TenantScope, WorkspaceSnapshot,
)

TokenProvider: TypeAlias = Callable[[str, Sequence[str]], str]
_EXEC_AUD = "gavlix-execution-api-service"
_VFS_AUD = "gavlix-virtual-filesystem-service"
_EXEC_CREATE = ("execution:create",)
_EXEC_READ = ("execution:read",)
_EXEC_CANCEL = ("execution:cancel",)
_VFS_READ = ("vfs:file:read", "workspace:read", "authorization:check")
_VFS_WRITE = ("vfs:file:write", "workspace:read", "authorization:check", "project:write")
_VFS_SNAPSHOT_CREATE = ("vfs:snapshot:create", "workspace:read", "authorization:check", "project:write")
_VFS_SNAPSHOT_RESTORE = ("vfs:snapshot:restore", "workspace:read", "authorization:check", "project:write")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_ENV = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_IDEMPOTENCY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_FILE_BYTES = 10 * 1024 * 1024


def _origin(value: str, label: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError(f"{label} must be a valid URL origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError(f"{label} must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError(f"{label} must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError(f"{label} still points to a placeholder host.")
    return str(url).rstrip("/")


def _scope_path(scope: TenantScope) -> str:
    for name, value in (
        ("organization_id", scope.organization_id),
        ("project_id", scope.project_id),
        ("workspace_id", scope.workspace_id),
    ):
        if not _UUID.fullmatch(value):
            raise TypeError(f"{name} must be a UUID.")
    return (
        f"/v1/organizations/{scope.organization_id}/projects/{scope.project_id}"
        f"/workspaces/{scope.workspace_id}"
    )


def _virtual_path(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    if (
        not normalized
        or len(normalized.encode("utf-8")) > 1024
        or normalized.startswith("/")
        or chr(92) in normalized
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized)
    ):
        raise TypeError("Virtual file path is invalid.")
    parts = normalized.split("/")
    if any(not part or part in {".", ".."} or len(part.encode("utf-8")) > 255 for part in parts):
        raise TypeError("Virtual file path contains an invalid segment.")
    return "/".join(quote(part, safe="-_.~") for part in parts)


def _file_entry(value: Mapping[str, Any]) -> FileEntry:
    try:
        entry = FileEntry(
            path=str(value["path"]), size=int(value["size"]), sha256=str(value["sha256"]),
            version=int(value["version"]), updated_at=str(value["updated_at"]),
        )
        if entry.size < 0 or entry.version < 1 or not re.fullmatch(r"[0-9a-f]{64}", entry.sha256):
            raise ValueError("invalid file metadata")
        return entry
    except (KeyError, TypeError, ValueError) as exc:
        raise GvprApiError("vfs", 502, "invalid_response", "VFS returned invalid file metadata.") from exc


def _snapshot(value: Mapping[str, Any]) -> WorkspaceSnapshot:
    try:
        result = WorkspaceSnapshot(
            id=str(value["id"]), created_at=str(value["created_at"]),
            file_count=int(value["file_count"]), total_bytes=int(value["total_bytes"]),
            created_by=str(value["created_by"]),
        )
        if not _UUID.fullmatch(result.id) or result.file_count < 0 or result.total_bytes < 0:
            raise ValueError("invalid snapshot metadata")
        return result
    except (KeyError, TypeError, ValueError) as exc:
        raise GvprApiError("vfs", 502, "invalid_response", "VFS returned invalid snapshot metadata.") from exc


class GvprClient:
    """Synchronous client for the GVPR Execution API and Virtual Filesystem API.

    The application owns authentication. TokenProvider receives the exact service
    audience and scopes and returns a user-delegated access token. Writes are not
    retried automatically.
    """

    def __init__(
        self,
        *,
        execution_api_url: str,
        virtual_filesystem_url: str,
        token_provider: TokenProvider,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._execution_origin = _origin(execution_api_url, "Execution API URL")
        self._vfs_origin = _origin(virtual_filesystem_url, "Virtual Filesystem URL")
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

    def __enter__(self) -> GvprClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(
        self,
        service: Literal["execution", "vfs"],
        path: str,
        method: str,
        scopes: Sequence[str],
        *,
        body: bytes | str | None = None,
        content_type: str | None = None,
        headers: Mapping[str, str] | None = None,
        expect: Literal["json", "bytes", "empty"] = "json",
    ) -> Any:
        if not path.startswith("/v1/") or path.startswith("//") or chr(92) in path:
            raise TypeError("GVPR API path is invalid.")
        if any(part in {".", ".."} for part in path.split("?", 1)[0].split("/")):
            raise TypeError("GVPR API path contains a traversal segment.")
        body = bounded_body(body, service)
        audience = _EXEC_AUD if service == "execution" else _VFS_AUD
        origin = self._execution_origin if service == "execution" else self._vfs_origin
        token = self._token_provider(audience, tuple(scopes))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid access token.")
        request_headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, application/octet-stream",
            "Cache-Control": "no-store",
            **dict(headers or {}),
        }
        if content_type:
            request_headers["Content-Type"] = content_type
        try:
            response = bounded_request(
                self._client, method, origin + path, service=service, max_response_bytes=40 * 1024 * 1024, content=body, headers=request_headers,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise GvprApiError(service, 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if response.status_code < 200 or response.status_code >= 300:
            raw = response.text[:2048]
            code, message = "request_failed", raw or f"GVPR {service} request failed."
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("error"), str):
                        code = parsed["error"]
                    if isinstance(parsed.get("message"), str):
                        message = parsed["message"]
            except (ValueError, json.JSONDecodeError):
                pass
            raise GvprApiError(service, response.status_code, code, message)
        if expect == "empty" or response.status_code == 204:
            return None
        if expect == "bytes":
            return response.content, response.headers
        try:
            return response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise GvprApiError(service, 502, "invalid_response", "GVPR service returned malformed JSON.") from exc

    def create_execution(self, scope: TenantScope, request: Mapping[str, Any]) -> dict[str, Any]:
        env, version, argv, key = (
            request.get("environment_name"), request.get("environment_version"),
            request.get("argv"), request.get("idempotency_key"),
        )
        if set(request) != {"environment_name", "environment_version", "lockfile_sha256", "argv", "idempotency_key"}:
            raise TypeError("Execution request contains missing or unsupported fields.")
        if not isinstance(env, str) or not _ENV.fullmatch(env):
            raise TypeError("environment_name is invalid.")
        if not isinstance(version, str) or not _SEMVER.fullmatch(version):
            raise TypeError("environment_version must be semantic version X.Y.Z.")
        if not isinstance(argv, list) or not 1 <= len(argv) <= 128 or not isinstance(argv[0], str) or not argv[0]:
            raise TypeError("argv must contain 1–128 strings and a non-empty executable.")
        if any(not isinstance(arg, str) or len(arg) > 4096 or chr(0) in arg for arg in argv):
            raise TypeError("argv contains an invalid argument.")
        lock_digest = request.get("lockfile_sha256")
        if not isinstance(lock_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", lock_digest):
            raise TypeError("lockfile_sha256 must be a lowercase SHA-256 digest.")
        if not isinstance(key, str) or not _IDEMPOTENCY.fullmatch(key):
            raise TypeError("idempotency_key is invalid.")
        return self._request(
            "execution", _scope_path(scope) + "/executions", "POST", _EXEC_CREATE,
            body=json.dumps(dict(request), separators=(",", ":")), content_type="application/json",
        )

    def get_execution(self, scope: TenantScope, execution_id: str) -> dict[str, Any]:
        if not _UUID.fullmatch(execution_id):
            raise TypeError("Execution ID must be a UUID.")
        return self._request("execution", _scope_path(scope) + "/executions/" + execution_id, "GET", _EXEC_READ)

    def attach_execution(self, scope: TenantScope, execution_id: str) -> ExecutionAttachResponse:
        if not _UUID.fullmatch(execution_id):
            raise TypeError("Execution ID must be a UUID.")
        value = self._request(
            "execution", _scope_path(scope) + "/executions/" + execution_id + "/attach",
            "POST", _EXEC_READ, body="{}", content_type="application/json",
        )
        if not isinstance(value, dict) or value.get("allowed") is not True:
            raise GvprApiError("execution", 502, "invalid_response", "Execution API returned invalid attach metadata.")
        return ExecutionAttachResponse(allowed=True)

    def cancel_execution(self, scope: TenantScope, execution_id: str) -> CancelResult | None:
        if not _UUID.fullmatch(execution_id):
            raise TypeError("Execution ID must be a UUID.")
        value = self._request(
            "execution", _scope_path(scope) + "/executions/" + execution_id,
            "DELETE", _EXEC_CANCEL,
        )
        if value is None:
            return None
        if not isinstance(value, dict):
            raise GvprApiError("execution", 502, "invalid_response", "Execution API returned invalid cancellation metadata.")
        status = value.get("status") if isinstance(value.get("status"), str) else None
        return CancelResult(accepted=True, status=status)

    def list_files(self, scope: TenantScope, *, prefix: str | None = None, limit: int = 500) -> FileList:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise TypeError("File list limit must be between 1 and 2000.")
        query: dict[str, str] = {"limit": str(limit)}
        if prefix:
            query["prefix"] = unicodedata.normalize("NFC", prefix)
        value = self._request("vfs", _scope_path(scope) + "/files?" + urlencode(query), "GET", _VFS_READ)
        try:
            return FileList(tuple(_file_entry(item) for item in value["items"]), int(value["limit"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise GvprApiError("vfs", 502, "invalid_response", "VFS returned an invalid file list.") from exc

    def read_file(self, scope: TenantScope, file_path: str) -> ReadFileResult:
        encoded = _virtual_path(file_path)
        content, headers = self._request(
            "vfs", _scope_path(scope) + "/files/" + encoded, "GET", _VFS_READ, expect="bytes",
        )
        etag = headers.get("ETag", "")
        match = re.fullmatch(r'"([1-9][0-9]*)"', etag)
        digest = headers.get("X-Content-SHA256", "")
        if not match or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise GvprApiError("vfs", 502, "invalid_metadata", "VFS did not return a valid ETag and SHA-256 digest.")
        if len(content) > _MAX_FILE_BYTES:
            raise GvprApiError("vfs", 502, "file_too_large", "VFS file exceeds the configured client size limit.")
        if hashlib.sha256(content).hexdigest() != digest:
            raise GvprApiError("vfs", 502, "content_digest_mismatch", "VFS file bytes do not match the advertised digest.")
        modified = headers.get("Last-Modified", "")
        if modified:
            try:
                modified = parsedate_to_datetime(modified).astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError):
                modified = ""
        return ReadFileResult(
            path=unicodedata.normalize("NFC", file_path), size=len(content), sha256=digest,
            version=int(match.group(1)), updated_at=modified, content=content, etag=etag,
        )

    def write_file(
        self, scope: TenantScope, file_path: str, content: bytes, *,
        expected_version: int | None = None, create_only: bool = False,
    ) -> FileEntry:
        if (expected_version is None) == (not create_only):
            raise TypeError("Supply exactly one of expected_version or create_only=True.")
        if not isinstance(content, bytes) or len(content) > _MAX_FILE_BYTES:
            raise TypeError("File content must be bytes no larger than 10 MiB.")
        if expected_version is not None and (isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1):
            raise TypeError("expected_version must be a positive integer.")
        headers = {"If-Match": f'"{expected_version}"'} if expected_version is not None else {"If-None-Match": "*"}
        value = self._request(
            "vfs", _scope_path(scope) + "/files/" + _virtual_path(file_path), "PUT", _VFS_WRITE,
            body=content, content_type="application/octet-stream", headers=headers,
        )
        if not isinstance(value, dict):
            raise GvprApiError("vfs", 502, "invalid_response", "VFS returned invalid write metadata.")
        return _file_entry(value)

    def delete_file(self, scope: TenantScope, file_path: str, expected_version: int) -> None:
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise TypeError("Delete requires a positive expected_version.")
        self._request(
            "vfs", _scope_path(scope) + "/files/" + _virtual_path(file_path), "DELETE", _VFS_WRITE,
            headers={"If-Match": f'"{expected_version}"'}, expect="empty",
        )

    def create_snapshot(self, scope: TenantScope) -> WorkspaceSnapshot:
        return _snapshot(self._request("vfs", _scope_path(scope) + "/snapshots", "POST", _VFS_SNAPSHOT_CREATE))

    def list_snapshots(self, scope: TenantScope, limit: int = 500) -> SnapshotList:
        if not 1 <= limit <= 2000:
            raise TypeError("Snapshot list limit must be between 1 and 2000.")
        value = self._request("vfs", _scope_path(scope) + "/snapshots?" + urlencode({"limit": limit}), "GET", _VFS_READ)
        try:
            return SnapshotList(tuple(_snapshot(item) for item in value["items"]), int(value["limit"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise GvprApiError("vfs", 502, "invalid_response", "VFS returned an invalid snapshot list.") from exc

    def get_snapshot(self, scope: TenantScope, snapshot_id: str) -> SnapshotDetail:
        if not _UUID.fullmatch(snapshot_id):
            raise TypeError("Snapshot ID must be a UUID.")
        value = self._request("vfs", _scope_path(scope) + "/snapshots/" + snapshot_id, "GET", _VFS_READ)
        try:
            return SnapshotDetail(_snapshot(value["snapshot"]), tuple(_file_entry(item) for item in value["items"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise GvprApiError("vfs", 502, "invalid_response", "VFS returned an invalid snapshot manifest.") from exc

    def restore_snapshot(self, scope: TenantScope, snapshot_id: str) -> SnapshotRestoreResult:
        if not _UUID.fullmatch(snapshot_id):
            raise TypeError("Snapshot ID must be a UUID.")
        value = self._request(
            "vfs", _scope_path(scope) + "/snapshots/" + snapshot_id + "/restore",
            "POST", _VFS_SNAPSHOT_RESTORE,
        )
        if not isinstance(value, dict) or value.get("restored") is not True:
            raise GvprApiError("vfs", 502, "invalid_response", "VFS returned an invalid snapshot restore result.")
        return SnapshotRestoreResult(True, _snapshot(value["snapshot"]))
