from __future__ import annotations

import base64
import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, TypedDict
from urllib.parse import quote

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

EnvironmentDiscoveryTokenProvider = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-environment-discovery-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SENSITIVE = {".aws", ".ssh", "secrets", "credentials"}

class GoModuleReplacement(TypedDict, total=False):
    old_path: str
    old_version: str
    new_path: str
    new_version: str
    source_file: str


class GoModuleExclusion(TypedDict):
    path: str
    version: str
    source_file: str


class GoWorkspaceUse(TypedDict, total=False):
    path: str
    module_path: str


class GoWorkspace(TypedDict, total=False):
    go_version: str
    toolchain: str
    uses: list[GoWorkspaceUse]
    replacements: list[GoModuleReplacement]


class EnvironmentDiscoveryResult(TypedDict, total=False):
    workspace_snapshot_id: str
    go_module_root: str
    ecosystems: list[str]
    manifests: list[dict[str, Any]]
    dependencies: list[dict[str, Any]]
    runtime_constraints: list[dict[str, Any]]
    go_module_replacements: list[GoModuleReplacement]
    go_module_exclusions: list[GoModuleExclusion]
    go_module_versions: dict[str, str]
    go_workspace: GoWorkspace
    gradle_configurations: list[dict[str, Any]]
    runtime_observations: list[dict[str, Any]]
    diagnostics: list[dict[str, Any]]


class EnvironmentGradleEvaluation(TypedDict, total=False):
    evaluation_id: str
    request_id: str
    organization_id: str
    project_id: str
    workspace_id: str
    snapshot_id: str
    status: str
    diagnostics: list[dict[str, Any]]
    result: dict[str, Any]
    created_at: str
    updated_at: str


class EnvironmentDiscoverySnapshot(TypedDict, total=False):
    schema_version: str
    id: str
    organization_id: str
    project_id: str
    workspace_id: str
    created_by: str
    request_id: str
    source_revision: str
    input_sha256: str
    result: EnvironmentDiscoveryResult
    created_at: str
    gradle_evaluation: EnvironmentGradleEvaluation



def _sensitive(path: str) -> bool:
    parts = path.lower().split("/")
    name = parts[-1]
    if any(part in _SENSITIVE for part in parts):
        return True
    if name == ".env" or name.startswith(".env.") and name not in {".env.example", ".env.sample"}:
        return True
    if name in {".npmrc", ".pypirc", ".netrc", ".git-credentials", "id_rsa", "id_ed25519"}:
        return True
    return name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"))


def _relative_path(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 1024
            or value.startswith("/") or "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise TypeError("Discovery file path must be a normalized project-relative path.")
    if PurePosixPath(value).is_absolute() or len(value) > 1 and value[1] == ":":
        raise TypeError("Discovery file path must not be absolute.")
    if _sensitive(value):
        raise TypeError("Credential-bearing paths are not accepted for environment discovery.")
    return value


class EnvironmentDiscoveryClient:
    """Static, read-only manifest discovery; never executes project code or package managers."""

    def __init__(self, *, discovery_url: str, token_provider: EnvironmentDiscoveryTokenProvider,
                 timeout: float = 60.0, transport: httpx.BaseTransport | None = None,
                 client: httpx.Client | None = None) -> None:
        url = httpx.URL(discovery_url)
        loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
        if url.scheme != "https" and not (url.scheme == "http" and loopback):
            raise ValueError("Environment Discovery URL must use HTTPS outside loopback development.")
        if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError("Environment Discovery URL must be an origin without credentials, path, query or fragment.")
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = str(url).rstrip("/")
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                              trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EnvironmentDiscoveryClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, method: str, path: str, body: Mapping[str, Any] | None = None, *, scopes: Sequence[str] = ("environment:discover", "workspace:read", "authorization:check")) -> Any:
        token = self._token_provider(_AUDIENCE, scopes)
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Environment Discovery token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = bounded_request(self._client, method, self._origin + path, service="environment-discovery", max_response_bytes=8 * 1024 * 1024, content=bounded_json_body(body, "environment-discovery") if body is not None else None, headers=headers,
                                            follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("environment-discovery", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Environment Discovery request failed."
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    code = payload.get("error", code) if isinstance(payload.get("error"), str) else code
                    message = payload.get("message", message) if isinstance(payload.get("message"), str) else message
            except ValueError:
                pass
            raise GvprApiError("environment-discovery", response.status_code, code, message)
        try:
            value = response.json()
        except ValueError as exc:
            raise GvprApiError("environment-discovery", 502, "invalid_response", "Malformed discovery response.") from exc
        if not isinstance(value, dict):
            raise GvprApiError("environment-discovery", 502, "invalid_response", "Invalid discovery response.")
        return value

    def create(self, organization_id: str, project_id: str, workspace_id: str, *,
               request_id: str, files: Sequence[Mapping[str, Any]],
               source_revision: str = "",
               runtime_observations: Sequence[Mapping[str, str]] = (),
               workspace_snapshot_id: str | None = None,
               go_module_root: str = ".",
               gradle_root_dir: str | None = None) -> EnvironmentDiscoverySnapshot:
        if not all(_UUID.fullmatch(value) for value in (organization_id, project_id, workspace_id)):
            raise TypeError("Organization, project and workspace IDs must be UUIDs.")
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise TypeError("Discovery request ID is invalid.")
        if not isinstance(source_revision, str) or len(source_revision) > 512 or any(ch in source_revision for ch in "\r\n\x00"):
            raise TypeError("Source revision is invalid.")
        if workspace_snapshot_id is not None and (not isinstance(workspace_snapshot_id, str) or not _UUID.fullmatch(workspace_snapshot_id)):
            raise TypeError("Workspace snapshot ID must be a UUID.")
        if (not isinstance(go_module_root, str) or not go_module_root or len(go_module_root.encode("utf-8")) > 1024
                or go_module_root.startswith("/") or "\\" in go_module_root or ":" in go_module_root
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in go_module_root)
                or go_module_root != "." and any(part in {"", ".", ".."} for part in go_module_root.split("/"))):
            raise TypeError("Go module root must be a safe workspace-relative path.")
        if gradle_root_dir is not None and (
                not isinstance(gradle_root_dir, str) or not gradle_root_dir or len(gradle_root_dir.encode("utf-8")) > 1024
                or gradle_root_dir.startswith("/") or "\\" in gradle_root_dir or ":" in gradle_root_dir
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in gradle_root_dir)
                or gradle_root_dir != "." and any(part in {"", ".", ".."} or part.lower() == ".git" for part in gradle_root_dir.split("/"))):
            raise TypeError("Gradle root directory must be a safe workspace-relative path.")
        if not 1 <= len(files) <= 4096 or len(runtime_observations) > 64:
            raise TypeError("Discovery file or runtime observation count is outside limits.")
        encoded_files: list[dict[str, str]] = []
        total = 0
        seen: set[str] = set()
        for item in files:
            path = _relative_path(item["path"])
            if path in seen:
                raise TypeError("Discovery file paths must be unique.")
            seen.add(path)
            data = item["content"]
            if not isinstance(data, bytes) or len(data) > 10 * 1024 * 1024:
                raise TypeError("Discovery file content must be bytes no larger than 10 MiB.")
            total += len(data)
            if total > 40 * 1024 * 1024:
                raise TypeError("Discovery content exceeds the 40 MiB total limit.")
            encoded_files.append({"path": path, "content_base64": base64.b64encode(data).decode("ascii"),
                                  "sha256": hashlib.sha256(data).hexdigest()})
        body = {"request_id": request_id, "workspace_id": workspace_id, "source_revision": source_revision,
                "files": encoded_files, "runtime_observations": list(runtime_observations), "go_module_root": go_module_root}
        if workspace_snapshot_id is not None:
            body["workspace_snapshot_id"] = workspace_snapshot_id
        if gradle_root_dir is not None:
            body["gradle_root_dir"] = gradle_root_dir
        return self._request("POST", f"/v1/organizations/{quote(organization_id)}/projects/{quote(project_id)}/workspaces/{quote(workspace_id)}/discoveries", body)

    def get(self, organization_id: str, project_id: str, workspace_id: str, discovery_id: str) -> EnvironmentDiscoverySnapshot:
        if not all(_UUID.fullmatch(value) for value in (organization_id, project_id, workspace_id, discovery_id)):
            raise TypeError("Organization, project, workspace and discovery IDs must be UUIDs.")
        return self._request("GET", f"/v1/organizations/{quote(organization_id)}/projects/{quote(project_id)}/workspaces/{quote(workspace_id)}/discoveries/{quote(discovery_id)}")


    def _gradle_evaluation(self, method: str, organization_id: str, project_id: str, workspace_id: str, discovery_id: str) -> EnvironmentGradleEvaluation:
        if not all(_UUID.fullmatch(value) for value in (organization_id, project_id, workspace_id, discovery_id)):
            raise TypeError("Organization, project, workspace and discovery IDs must be UUIDs.")
        path = _scope_path(organization_id, project_id, workspace_id)
        value = self._request(method, path + "/" + quote(discovery_id, safe="") + "/gradle-evaluation")
        statuses = {"QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED", "DEAD"}
        if (not isinstance(value, dict) or not _UUID.fullmatch(str(value.get("evaluation_id", "")))
                or not _REQUEST_ID.fullmatch(str(value.get("request_id", "")))
                or value.get("organization_id") != organization_id or value.get("project_id") != project_id
                or value.get("workspace_id") != workspace_id or not _UUID.fullmatch(str(value.get("snapshot_id", "")))
                or value.get("status") not in statuses or not isinstance(value.get("diagnostics"), list)):
            raise GvprApiError("environment-discovery", 502, "invalid_gradle_evaluation",
                               "Environment Discovery returned an invalid or cross-tenant Gradle evaluation.")
        if value["status"] == "SUCCEEDED":
            model = value.get("result")
            if (not isinstance(model, dict) or model.get("schema_version") != "gvpr.gradle-model/v1"
                    or model.get("request_id") != value["request_id"] or model.get("evaluation_id") != value["evaluation_id"]
                    or model.get("organization_id") != organization_id or model.get("project_id") != project_id
                    or model.get("workspace_id") != workspace_id or model.get("snapshot_id") != value["snapshot_id"]
                    or model.get("status") != "complete"):
                raise GvprApiError("environment-discovery", 502, "invalid_gradle_model",
                                   "Successful Gradle evaluation omitted its complete identity-bound model.")
        return value

    def get_gradle_evaluation(self, organization_id: str, project_id: str, workspace_id: str, discovery_id: str) -> EnvironmentGradleEvaluation:
        return self._gradle_evaluation("GET", organization_id, project_id, workspace_id, discovery_id)

    def cancel_gradle_evaluation(self, organization_id: str, project_id: str, workspace_id: str, discovery_id: str) -> EnvironmentGradleEvaluation:
        return self._gradle_evaluation("DELETE", organization_id, project_id, workspace_id, discovery_id)

    def wait_for_gradle_evaluation(self, organization_id: str, project_id: str, workspace_id: str, discovery_id: str, *, timeout: float = 600.0, interval: float = 1.5) -> EnvironmentGradleEvaluation:
        if timeout <= 0 or interval < 0.1 or interval > 30:
            raise ValueError("Gradle evaluation polling bounds are invalid.")
        deadline = time.monotonic() + timeout
        while True:
            current = self.get_gradle_evaluation(organization_id, project_id, workspace_id, discovery_id)
            if current["status"] in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED", "DEAD"}:
                return current
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GvprApiError("environment-discovery", 408, "gradle_evaluation_timeout",
                                   "Gradle evaluation did not finish before the deadline.")
            time.sleep(min(interval, remaining))
