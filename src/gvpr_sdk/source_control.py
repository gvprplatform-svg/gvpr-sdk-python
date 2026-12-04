from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypeAlias
from urllib.parse import urlencode

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

SourceControlTokenProvider: TypeAlias = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-source-control-integration-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")
_PROVIDERS = {"github", "gitlab", "bitbucket"}


def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("Source Control URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("Source Control URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Source Control URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("Source Control URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _scope_path(organization_id: str, project_id: str) -> str:
    if not _UUID.fullmatch(organization_id) or not _UUID.fullmatch(project_id):
        raise TypeError("Organization and project IDs must be UUIDs.")
    return f"/v1/organizations/{organization_id}/projects/{project_id}/source-control/connections"


def _branch(value: str) -> str:
    if (not isinstance(value, str) or not _BRANCH.fullmatch(value)
            or value.startswith("/") or value.endswith("/") or ".." in value
            or "//" in value or "@{" in value or value.endswith(".") or value == "@"
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
        raise TypeError("Source Control branch name is invalid.")
    return value


def _file_path(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 1024
            or value.startswith("/") or chr(92) in value
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise TypeError("Source Control repository path is invalid.")
    return value


class SourceControlClient:
    """Client for tenant-scoped GitHub, GitLab and Bitbucket operations.

    Provider credentials are submitted only to Source Control Integration,
    which encrypts them at rest. This SDK never stores provider secrets.
    """

    def __init__(
        self, *, source_control_url: str,
        token_provider: SourceControlTokenProvider,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(source_control_url)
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

    def __enter__(self) -> SourceControlClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(
        self, path: str, method: str, scope: Literal["source-control:read", "source-control:write"],
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        if not path.startswith("/v1/") or path.startswith("//") or chr(92) in path:
            raise TypeError("Source Control API path is invalid.")
        if any(part in {".", ".."} for part in path.split("?", 1)[0].split("/")):
            raise TypeError("Source Control API path contains a traversal segment.")
        token = self._token_provider(_AUDIENCE, (scope,))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Source Control access token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = bounded_request(
                self._client, method, self._origin + path, service="source-control", max_response_bytes=8 * 1024 * 1024,
                content=bounded_json_body(body, "source-control") if body is not None else None,
                headers=headers, follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise GvprApiError("source-control", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Source Control request failed."
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("error"), str):
                        code = parsed["error"]
                    if isinstance(parsed.get("message"), str):
                        message = parsed["message"]
            except (ValueError, json.JSONDecodeError):
                pass
            raise GvprApiError("source-control", response.status_code, code, message)
        if response.status_code == 204 or not response.content:
            return None
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise GvprApiError("source-control", 502, "invalid_response", "Source Control returned malformed JSON.") from exc
        if not isinstance(value, (dict, list)):
            raise GvprApiError("source-control", 502, "invalid_response", "Source Control returned an invalid response.")
        return value

    def create_connection(
        self, organization_id: str, project_id: str, *,
        provider: Literal["github", "gitlab", "bitbucket"], owner: str,
        repository: str, access_token: str, webhook_secret: str,
    ) -> dict[str, Any]:
        if provider not in _PROVIDERS or not owner or len(owner) > 256 or not repository or len(repository) > 256:
            raise TypeError("Invalid Source Control provider repository.")
        if not isinstance(access_token, str) or not access_token or len(access_token) > 8192 or access_token.strip() != access_token:
            raise TypeError("Provider access token is invalid.")
        if not isinstance(webhook_secret, str) or not 32 <= len(webhook_secret) <= 512 or any(ch in webhook_secret for ch in "\r\n\x00"):
            raise TypeError("Webhook signing secret must contain 32–512 characters.")
        return self._request(_scope_path(organization_id, project_id), "POST", "source-control:write", {
            "provider": provider, "owner": owner, "repository": repository,
            "access_token": access_token, "webhook_secret": webhook_secret,
        })

    def list_connections(self, organization_id: str, project_id: str) -> list[dict[str, Any]]:
        value = self._request(_scope_path(organization_id, project_id), "GET", "source-control:read")
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            raise GvprApiError("source-control", 502, "invalid_response", "Invalid Source Control connection list.")
        return value["items"]

    def delete_connection(self, organization_id: str, project_id: str, connection_id: str) -> None:
        if not _UUID.fullmatch(connection_id):
            raise TypeError("Connection ID must be a UUID.")
        self._request(_scope_path(organization_id, project_id) + "/" + connection_id, "DELETE", "source-control:write")

    def list_branches(self, organization_id: str, project_id: str, connection_id: str) -> list[dict[str, Any]]:
        if not _UUID.fullmatch(connection_id):
            raise TypeError("Connection ID must be a UUID.")
        value = self._request(_scope_path(organization_id, project_id) + "/" + connection_id + "/branches", "GET", "source-control:read")
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            raise GvprApiError("source-control", 502, "invalid_response", "Invalid Source Control branch list.")
        return value["items"]

    def list_commits(
        self, organization_id: str, project_id: str, connection_id: str,
        *, branch: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        if not _UUID.fullmatch(connection_id) or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise TypeError("Invalid Source Control commit query.")
        params = {"limit": str(limit)}
        if branch is not None:
            params["branch"] = _branch(branch)
        value = self._request(_scope_path(organization_id, project_id) + "/" + connection_id + "/commits?" + urlencode(params), "GET", "source-control:read")
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            raise GvprApiError("source-control", 502, "invalid_response", "Invalid Source Control commit list.")
        return value["items"]

    def create_branch(
        self, organization_id: str, project_id: str, connection_id: str, *,
        request_id: str, branch: str, from_branch: str,
    ) -> dict[str, Any]:
        if not _UUID.fullmatch(connection_id) or not isinstance(request_id, str) or not 1 <= len(request_id) <= 128 or request_id.strip() != request_id:
            raise TypeError("Invalid Source Control branch request ID.")
        return self._request(_scope_path(organization_id, project_id) + "/" + connection_id + "/branches", "POST", "source-control:write", {
            "request_id": request_id, "branch": _branch(branch), "from_branch": _branch(from_branch),
        })

    def create_commit(
        self, organization_id: str, project_id: str, connection_id: str, *,
        request_id: str, branch: str, path: str, message: str,
        content: str, base_sha: str = "",
    ) -> dict[str, Any]:
        if not _UUID.fullmatch(connection_id) or not isinstance(request_id, str) or not 1 <= len(request_id) <= 128 or request_id.strip() != request_id:
            raise TypeError("Invalid Source Control commit request ID.")
        if not isinstance(message, str) or not message or len(message) > 1024:
            raise TypeError("Commit message must contain 1–1024 characters.")
        if not isinstance(content, str) or len(content.encode("utf-8")) > 10 * 1024 * 1024:
            raise TypeError("Commit content exceeds the 10 MiB limit.")
        if not isinstance(base_sha, str) or len(base_sha) not in (0, 40, 64) or base_sha and not re.fullmatch(r"[0-9a-fA-F]+", base_sha):
            raise TypeError("Base SHA must be empty or a hexadecimal Git object ID.")
        return self._request(_scope_path(organization_id, project_id) + "/" + connection_id + "/commits", "POST", "source-control:write", {
            "request_id": request_id, "branch": _branch(branch), "path": _file_path(path),
            "message": message, "content": content, "base_sha": base_sha,
        })
