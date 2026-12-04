from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeAlias
from urllib.parse import urlsplit, urlencode

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

ProjectContextTokenProvider: TypeAlias = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-project-context-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")
_KINDS = {"file", "source_control", "environment", "runtime", "workspace", "dependency"}


def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("Project Context URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("Project Context URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Project Context URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("Project Context URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _resource_path(organization_id: str, project_id: str) -> str:
    if not _UUID.fullmatch(organization_id) or not _UUID.fullmatch(project_id):
        raise TypeError("Organization and project IDs must be UUIDs.")
    return f"/v1/organizations/{organization_id}/projects/{project_id}/context"


def _validate_manifest(manifest: Mapping[str, Any]) -> None:
    if not isinstance(manifest, Mapping) or manifest.get("schema_version") != 1:
        raise TypeError("Project Context manifest must use schema version 1.")
    metadata = manifest.get("metadata")
    if metadata is not None and (not isinstance(metadata, Mapping) or _sensitive_metadata(metadata)):
        raise TypeError("Project Context manifest metadata must be a non-sensitive object.")
    entries = manifest.get("entries")
    if not isinstance(entries, list) or len(entries) > 4096:
        raise TypeError("Project Context manifest must contain at most 4096 entries.")
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("kind") not in _KINDS:
            raise TypeError("Project Context manifest contains an invalid entry kind.")
        uri = entry.get("uri")
        if not isinstance(uri, str) or not uri or len(uri) > 2048 or "\\" in uri or any(ord(ch) < 32 or ord(ch) == 127 for ch in uri):
            raise TypeError("Project Context manifest contains an invalid URI.")
        parsed = urlsplit(uri)
        if parsed.scheme and parsed.scheme not in {"https", "gavlix", "git"}:
            raise TypeError("Project Context URI scheme is not supported.")
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or "://" in uri and not parsed.netloc:
            raise TypeError("Project Context URI must not contain credentials, query or fragment.")
        digest = entry.get("digest")
        if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise TypeError("Project Context entry digest must be a lowercase SHA-256 value.")
        metadata = entry.get("metadata")
        if metadata is not None and (not isinstance(metadata, Mapping) or _sensitive_metadata(metadata)):
            raise TypeError("Project Context metadata must be a non-sensitive object.")


def _sensitive_metadata(value: Any) -> bool:
    if isinstance(value, Mapping):
        needles = ("secret", "password", "passwd", "token", "credential", "authorization", "private_key", "api_key")
        for key, child in value.items():
            normalized = str(key).lower().replace("-", "_").replace(" ", "_")
            if any(needle in normalized for needle in needles) or _sensitive_metadata(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_sensitive_metadata(child) for child in value)
    return False


class ProjectContextClient:
    """Client for immutable, revisioned Project Context manifests.

    Writes use optimistic concurrency and caller-provided idempotency keys;
    this client deliberately does not retry mutations automatically.
    """

    def __init__(
        self,
        *,
        project_context_url: str,
        token_provider: ProjectContextTokenProvider,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(project_context_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False, trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ProjectContextClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, path: str, method: str, scope: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not path.startswith("/v1/") or path.startswith("//") or "\\" in path or any(part in {".", ".."} for part in path.split("?", 1)[0].split("/")):
            raise TypeError("Project Context API path is invalid.")
        token = self._token_provider(_AUDIENCE, (scope,))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid access token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = bounded_request(self._client, method, self._origin + path, service="project-context", max_response_bytes=2 * 1024 * 1024, content=bounded_json_body(body, "project-context") if body is not None else None, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("project-context", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if response.status_code < 200 or response.status_code >= 300:
            raw = response.text[:2048]
            code, message = "request_failed", raw or "Project Context request failed."
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("error"), str):
                        code = parsed["error"]
                    if isinstance(parsed.get("message"), str):
                        message = parsed["message"]
            except (ValueError, json.JSONDecodeError):
                pass
            raise GvprApiError("project-context", response.status_code, code, message)
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned malformed JSON.") from exc
        if not isinstance(value, dict):
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned an invalid snapshot.")
        required = ("id", "organization_id", "project_id", "created_by")
        if any(not isinstance(value.get(key), str) or not _UUID.fullmatch(value[key]) for key in required):
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned invalid resource identifiers.")
        if isinstance(value.get("revision"), bool) or not isinstance(value.get("revision"), int) or value["revision"] < 1:
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned an invalid revision.")
        if not isinstance(value.get("request_id"), str) or not _DIGEST.fullmatch(str(value.get("manifest_sha256", ""))):
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned invalid snapshot metadata.")
        try:
            _validate_manifest(value["manifest"])
        except (KeyError, TypeError) as exc:
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned an invalid manifest.") from exc
        if not isinstance(value.get("created_at"), str):
            raise GvprApiError("project-context", 502, "invalid_response", "Project Context returned an invalid creation time.")
        return value

    def get_snapshot(self, organization_id: str, project_id: str, revision: int | None = None) -> dict[str, Any]:
        path = _resource_path(organization_id, project_id)
        if revision is not None:
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                raise TypeError("Revision must be a positive integer.")
            path += "?" + urlencode({"revision": revision})
        return self._request(path, "GET", "project:read")

    def put_snapshot(
        self,
        organization_id: str,
        project_id: str,
        *,
        expected_revision: int,
        request_id: str,
        manifest: Mapping[str, Any],
    ) -> dict[str, Any]:
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise TypeError("expected_revision must be a non-negative integer.")
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id) or request_id.strip() != request_id:
            raise TypeError("request_id must contain 1-128 non-control characters.")
        _validate_manifest(manifest)
        return self._request(_resource_path(organization_id, project_id), "PUT", "project:write", {
            "expected_revision": expected_revision, "request_id": request_id, "manifest": manifest,
        })
