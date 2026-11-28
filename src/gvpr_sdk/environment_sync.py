from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from .errors import GvprApiError

EnvironmentSyncTokenProvider = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-environment-sync-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:[-+][0-9A-Za-z.-]+)?$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("Environment Sync URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("Environment Sync URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Environment Sync URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("Environment Sync URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _scope_path(org: str, project: str, workspace: str) -> str:
    if not all(_UUID.fullmatch(value) for value in (org, project, workspace)):
        raise TypeError("Organization, project and workspace IDs must be UUIDs.")
    return f"/v1/organizations/{org}/projects/{project}/workspaces/{workspace}/environment-sync-sessions"


def _validate_request(value: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(value)
    if set(request) != {"request_id", "resolution_id", "name", "version", "policy"}:
        raise TypeError("Environment Sync request contains missing or unsupported fields.")
    if not isinstance(request["request_id"], str) or not _REQUEST_ID.fullmatch(request["request_id"]):
        raise TypeError("Environment Sync request ID is invalid.")
    if not isinstance(request["resolution_id"], str) or not _UUID.fullmatch(request["resolution_id"]):
        raise TypeError("Resolution ID must be a UUID.")
    if not isinstance(request["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", request["name"]):
        raise TypeError("Environment name is invalid.")
    if not isinstance(request["version"], str) or not _VERSION.fullmatch(request["version"]):
        raise TypeError("Environment version must be semantic version X.Y.Z.")
    policy = request["policy"]
    if not isinstance(policy, Mapping) or set(policy) - {"image", "image_digest", "network", "resources", "secret_refs", "executables"}:
        raise TypeError("Environment Sync policy is invalid.")
    if not isinstance(policy.get("image"), str) or not policy["image"].strip() or len(policy["image"]) > 512:
        raise TypeError("An OCI image reference is required.")
    if not isinstance(policy.get("image_digest"), str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", policy["image_digest"]):
        raise TypeError("An immutable SHA-256 OCI image digest is required.")
    network = policy.get("network")
    if not isinstance(network, Mapping) or network.get("mode") not in {"disabled", "restricted", "enabled"} or set(network) - {"mode", "allowlist"}:
        raise TypeError("Environment Sync network policy is invalid.")
    allowlist = network.get("allowlist", [])
    if not isinstance(allowlist, list) or len(allowlist) > 128 or len(set(allowlist)) != len(allowlist) or any(not isinstance(x, str) or not x or len(x) > 253 for x in allowlist):
        raise TypeError("Environment Sync network allowlist is invalid.")
    resources = policy.get("resources")
    bounds = {"cpu_millis": (1, 64000), "memory_mib": (16, 1048576), "pids_limit": (1, 65536), "timeout_seconds": (1, 86400)}
    if not isinstance(resources, Mapping) or set(resources) != set(bounds):
        raise TypeError("All four bounded resource limits are required.")
    for key, (minimum, maximum) in bounds.items():
        number = resources[key]
        if isinstance(number, bool) or not isinstance(number, int) or not minimum <= number <= maximum:
            raise TypeError(f"Environment Sync resource limit {key} is invalid.")
    refs = policy.get("secret_refs")
    if not isinstance(refs, Mapping) or len(refs) > 128:
        raise TypeError("secret_refs must be an explicit object.")
    for key, ref in refs.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key) or not isinstance(ref, str) or not ref or len(ref) > 512:
            raise TypeError("Secret references must be bounded references, never secret values.")
    executables = policy.get("executables", {})
    if not isinstance(executables, Mapping) or len(executables) > 256:
        raise TypeError("Executable allowlist must contain at most 256 entries.")
    for path, digest in executables.items():
        if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or ":" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
            raise TypeError("Executable allowlist contains an invalid path or digest.")
    request["policy"] = dict(policy)
    return request


def _valid_session(value: Any, organization_id: str, project_id: str, workspace_id: str) -> bool:
    if not isinstance(value, dict):
        return False
    return (_UUID.fullmatch(str(value.get("id", ""))) is not None
            and value.get("organization_id") == organization_id
            and value.get("project_id") == project_id
            and value.get("workspace_id") == workspace_id
            and _UUID.fullmatch(str(value.get("resolution_id", ""))) is not None
            and value.get("state") in {"queued", "running", "retry_wait", "conflict", "complete", "failed", "cancelled"}
            and value.get("phase") in {"validate_resolution", "publish_registry", "append_project_context", "complete"}
            and isinstance(value.get("attempt"), int) and not isinstance(value.get("attempt"), bool)
            and isinstance(value.get("created_at"), str) and isinstance(value.get("updated_at"), str))


class EnvironmentSyncClient:
    """Durable Environment Sync API client; it never resolves or approves environments itself."""

    def __init__(self, *, environment_sync_url: str, token_provider: EnvironmentSyncTokenProvider,
                 timeout: float = 30.0, transport: httpx.BaseTransport | None = None,
                 client: httpx.Client | None = None) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(environment_sync_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                              trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EnvironmentSyncClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, method: str, path: str, org: str, project: str, workspace: str,
                 body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        scopes = ("environment:sync:read",) if method == "GET" else ("environment:sync",)
        token = self._token_provider(_AUDIENCE, scopes)
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Environment Sync token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = self._client.request(method, self._origin + path, json=body, headers=headers,
                                            follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("environment-sync", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if len(response.content) > 256 * 1024:
            raise GvprApiError("environment-sync", 502, "response_too_large", "Environment Sync response exceeded 256 KiB.")
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Environment Sync request failed."
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    if isinstance(payload.get("error"), str):
                        code = payload["error"]
                    if isinstance(payload.get("message"), str):
                        message = payload["message"]
            except ValueError:
                pass
            retry = response.headers.get("Retry-After")
            retry_seconds = int(retry) if retry and retry.isdigit() else None
            raise GvprApiError("environment-sync", response.status_code, code, message, retry_seconds)
        try:
            value = response.json()
        except ValueError as exc:
            raise GvprApiError("environment-sync", 502, "invalid_response", "Malformed Environment Sync response.") from exc
        if not _valid_session(value, org, project, workspace):
            raise GvprApiError("environment-sync", 502, "invalid_response", "Malformed or incorrectly scoped Environment Sync session.")
        return value

    def create(self, organization_id: str, project_id: str, workspace_id: str,
               request: Mapping[str, Any]) -> dict[str, Any]:
        body = _validate_request(request)
        return self._request("POST", _scope_path(organization_id, project_id, workspace_id),
                             organization_id, project_id, workspace_id, body)

    def get(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not _UUID.fullmatch(session_id):
            raise TypeError("Environment Sync session ID must be a UUID.")
        return self._request("GET", _scope_path(organization_id, project_id, workspace_id) + "/" + quote(session_id, safe=""),
                             organization_id, project_id, workspace_id)

    def resume(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not _UUID.fullmatch(session_id):
            raise TypeError("Environment Sync session ID must be a UUID.")
        return self._request("POST", _scope_path(organization_id, project_id, workspace_id) + "/" + quote(session_id, safe="") + "/resume",
                             organization_id, project_id, workspace_id, {})

    def cancel(self, organization_id: str, project_id: str, workspace_id: str, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not _UUID.fullmatch(session_id):
            raise TypeError("Environment Sync session ID must be a UUID.")
        return self._request("POST", _scope_path(organization_id, project_id, workspace_id) + "/" + quote(session_id, safe="") + "/cancel",
                             organization_id, project_id, workspace_id, {})
