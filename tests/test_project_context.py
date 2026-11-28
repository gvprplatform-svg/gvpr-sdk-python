from __future__ import annotations

import json

import httpx
import pytest

from gvpr_sdk import ProjectContextClient, GvprApiError

ORG = "00000000-0000-4000-8000-000000000001"
PROJECT = "00000000-0000-4000-8000-000000000002"
ACTOR = "00000000-0000-4000-8000-000000000003"
SNAPSHOT = "00000000-0000-4000-8000-000000000004"


def snapshot():
    return {
        "id": SNAPSHOT, "organization_id": ORG, "project_id": PROJECT, "revision": 1,
        "created_by": ACTOR, "request_id": "req-1",
        "manifest": {"schema_version": 1, "entries": []},
        "manifest_sha256": "a" * 64, "created_at": "2026-11-28T00:00:00Z",
    }


def make_client(handler):
    requests = []
    tokens = []
    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)
    def token_provider(audience, scopes):
        tokens.append((audience, tuple(scopes)))
        return "delegated-token"
    client = ProjectContextClient(
        project_context_url="https://context.test",
        token_provider=token_provider,
        transport=httpx.MockTransport(transport),
    )
    return client, requests, tokens


def test_project_context_get_uses_dedicated_audience_and_read_scope():
    client, requests, tokens = make_client(lambda request: httpx.Response(200, json=snapshot()))
    result = client.get_snapshot(ORG, PROJECT, revision=1)
    assert result["revision"] == 1
    assert tokens == [("gavlix-project-context-service", ("project:read",))]
    assert requests[0].url.path == f"/v1/organizations/{ORG}/projects/{PROJECT}/context"
    assert requests[0].url.params["revision"] == "1"
    assert requests[0].headers["Authorization"] == "Bearer delegated-token"
    assert "cookie" not in requests[0].headers
    client.close()


def test_project_context_put_uses_optimistic_revision_and_request_id():
    def handler(request):
        assert request.method == "PUT"
        body = json.loads(request.content)
        assert body["expected_revision"] == 0
        assert body["request_id"] == "req-1"
        assert body["manifest"] == {"schema_version": 1, "entries": []}
        return httpx.Response(201, json=snapshot())
    client, requests, tokens = make_client(handler)
    result = client.put_snapshot(ORG, PROJECT, expected_revision=0, request_id="req-1", manifest={"schema_version": 1, "entries": []})
    assert result["revision"] == 1
    assert tokens == [("gavlix-project-context-service", ("project:write",))]
    assert requests[0].headers["Content-Type"] == "application/json"
    client.close()


def test_project_context_rejects_bad_scope_and_sensitive_metadata():
    client, _, _ = make_client(lambda request: pytest.fail("request must not be sent"))
    with pytest.raises(TypeError):
        client.get_snapshot("not-a-uuid", PROJECT)
    with pytest.raises(TypeError):
        client.put_snapshot(ORG, PROJECT, expected_revision=0, request_id="req-1", manifest={
            "schema_version": 1, "entries": [{"kind": "file", "uri": "gavlix://vfs/file/1", "metadata": {"api_key": "secret"}}]
        })
    with pytest.raises(TypeError):
        client.put_snapshot(ORG, PROJECT, expected_revision=0, request_id="req-2", manifest={"schema_version": 1, "entries": [], "metadata": {"private_key": "secret"}})
    with pytest.raises(TypeError):
        client.put_snapshot(ORG, PROJECT, expected_revision=0, request_id="req-2", manifest={"schema_version": 1, "entries": [{"kind": "file", "uri": "https://"}]})
    client.close()


def test_project_context_maps_conflicts_to_retryable_api_errors():
    client, _, _ = make_client(lambda request: httpx.Response(409, json={"error": "context_revision_conflict"}))
    with pytest.raises(GvprApiError) as exc:
        client.put_snapshot(ORG, PROJECT, expected_revision=0, request_id="req-1", manifest={"schema_version": 1, "entries": []})
    assert exc.value.status == 409
    assert exc.value.retryable is False
    client.close()
