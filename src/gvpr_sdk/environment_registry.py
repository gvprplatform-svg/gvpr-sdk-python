from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

EnvironmentRegistryTokenProvider = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-environment-registry-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$")
_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_IMAGE_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")


def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("Environment Registry URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("Environment Registry URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Environment Registry URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("Environment Registry URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _validate_policy(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("Publication policy must be an object.")
    policy = dict(value)
    if set(policy) - {"image", "image_digest", "rootfs_manifest_sha256", "network", "resources", "secret_refs", "executables"}:
        raise TypeError("Publication policy contains unsupported fields.")
    if not isinstance(policy.get("image"), str) or not policy["image"].strip() or len(policy["image"]) > 512:
        raise TypeError("An OCI image reference is required.")
    if not isinstance(policy.get("image_digest"), str) or not _IMAGE_DIGEST.fullmatch(policy["image_digest"]):
        raise TypeError("An immutable sha256 image digest is required.")
    if not isinstance(policy.get("rootfs_manifest_sha256"), str) or not _DIGEST.fullmatch(policy["rootfs_manifest_sha256"]):
        raise TypeError("An immutable rootfs integrity manifest digest is required.")
    network = policy.get("network")
    if not isinstance(network, Mapping) or dict(network) != {"mode": "disabled"}:
        raise TypeError("Network access must be disabled by default.")
    resources = policy.get("resources")
    bounds = {"cpu_millis": (100, 8000), "memory_mib": (128, 8192),
              "pids_limit": (16, 2048), "timeout_seconds": (1, 420)}
    if not isinstance(resources, Mapping) or set(resources) != set(bounds):
        raise TypeError("All four bounded resource limits are required.")
    for key, (minimum, maximum) in bounds.items():
        number = resources[key]
        if isinstance(number, bool) or not isinstance(number, int) or not minimum <= number <= maximum:
            raise TypeError(f"Resource limit {key} is invalid.")
    secret_refs = policy.get("secret_refs")
    if not isinstance(secret_refs, Mapping):
        raise TypeError("secret_refs must be an explicit object.")
    for key, reference in secret_refs.items():
        if not isinstance(key, str) or not key or not isinstance(reference, str) or not re.fullmatch(r"(vault|secret)://[A-Za-z0-9/_-]+", reference):
            raise TypeError("Secret references must use approved vault:// or secret:// URIs.")
    executables = policy.get("executables", {})
    if not isinstance(executables, Mapping) or len(executables) > 256:
        raise TypeError("Executable allowlist must be an object with at most 256 entries.")
    for path, digest in executables.items():
        if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or ":" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise TypeError("Executable allowlist contains an invalid path or digest.")
    return policy


def _validate_request(value: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(value)
    if set(request) != {"name", "version", "workspace_id", "resolution_id", "policy"}:
        raise TypeError("Environment publication request contains missing or unsupported fields.")
    if not isinstance(request["name"], str) or not _NAME.fullmatch(request["name"]):
        raise TypeError("Environment name is invalid.")
    if not isinstance(request["version"], str) or not _VERSION.fullmatch(request["version"]):
        raise TypeError("Environment version must be semantic version X.Y.Z.")
    if not isinstance(request["workspace_id"], str) or not _UUID.fullmatch(request["workspace_id"]):
        raise TypeError("Workspace ID must be a UUID.")
    if not isinstance(request["resolution_id"], str) or not _UUID.fullmatch(request["resolution_id"]):
        raise TypeError("Resolution ID must be a UUID.")
    request["policy"] = _validate_policy(request["policy"])
    return request


class EnvironmentRegistryClient:
    """Publishes immutable environment versions only from a resolved snapshot and Governance approval."""

    def __init__(self, *, registry_url: str, token_provider: EnvironmentRegistryTokenProvider,
                 timeout: float = 30.0, transport: httpx.BaseTransport | None = None,
                 client: httpx.Client | None = None) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(registry_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                              trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EnvironmentRegistryClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, method: str, path: str, scopes: Sequence[str], org: str, project: str,
                 name: str, version: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        token = self._token_provider(_AUDIENCE, tuple(scopes))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Environment Registry token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = bounded_request(self._client, method, self._origin + path, service="environment-registry", max_response_bytes=2 * 1024 * 1024, content=bounded_json_body(body, "environment-registry") if body is not None else None, headers=headers,
                                            follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("environment-registry", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if len(response.content) > 2 * 1024 * 1024:
            raise GvprApiError("environment-registry", 502, "response_too_large", "Environment Registry response exceeded 2 MiB.")
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Environment Registry request failed."
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    code = payload.get("error", code) if isinstance(payload.get("error"), str) else code
                    message = payload.get("message", message) if isinstance(payload.get("message"), str) else message
            except ValueError:
                pass
            raise GvprApiError("environment-registry", response.status_code, code, message)
        try:
            result = response.json()
        except ValueError as exc:
            raise GvprApiError("environment-registry", 502, "invalid_response", "Malformed Environment Registry response.") from exc
        if (not isinstance(result, dict) or not _UUID.fullmatch(str(result.get("id", "")))
                or result.get("organization_id") != org or result.get("project_id") != project
                or result.get("name") != name or result.get("version") != version
                or not _UUID.fullmatch(str(result.get("created_by", "")))
                or not _DIGEST.fullmatch(str(result.get("digest", ""))) or result.get("status") != "ACTIVE"
                or not isinstance(result.get("policy_revision"), str) or not result["policy_revision"]
                or not isinstance(result.get("created_at"), str) or not isinstance(result.get("manifest"), dict)):
            raise GvprApiError("environment-registry", 502, "invalid_response", "Environment Registry response is outside the v1 contract.")
        return result

    def publish_from_resolution(self, organization_id: str, project_id: str,
                                 request: Mapping[str, Any]) -> dict[str, Any]:
        if not _UUID.fullmatch(organization_id) or not _UUID.fullmatch(project_id):
            raise TypeError("Organization and project IDs must be UUIDs.")
        body = _validate_request(request)
        path = f"/v1/organizations/{quote(organization_id)}/projects/{quote(project_id)}/environments/from-resolution"
        return self._request("POST", path, ("environment:publish", "environment:resolve"),
                             organization_id, project_id, body["name"], body["version"], body)

    def get(self, organization_id: str, project_id: str, name: str, version: str) -> dict[str, Any]:
        if not _UUID.fullmatch(organization_id) or not _UUID.fullmatch(project_id):
            raise TypeError("Organization and project IDs must be UUIDs.")
        if not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise TypeError("Environment name or version is invalid.")
        path = f"/v1/organizations/{quote(organization_id)}/projects/{quote(project_id)}/environments/{quote(name)}/versions/{quote(version)}"
        return self._request("GET", path, ("environment:read",), organization_id, project_id, name, version)
