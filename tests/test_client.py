from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from gvpr_sdk import GvprApiError, GvprClient, TenantScope

SCOPE = TenantScope(
    organization_id="00000000-0000-4000-8000-000000000001",
    project_id="00000000-0000-4000-8000-000000000002",
    workspace_id="00000000-0000-4000-8000-000000000003",
)
SNAPSHOT = "00000000-0000-4000-8000-000000000004"


def make_client(handler):
    requests = []
    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)
    seen_tokens = []
    def token_provider(audience, scopes):
        seen_tokens.append((audience, tuple(scopes)))
        return "user-delegated-token"
    client = GvprClient(
        execution_api_url="https://execution.test",
        virtual_filesystem_url="https://vfs.test",
        token_provider=token_provider,
        transport=httpx.MockTransport(transport),
    )
    return client, requests, seen_tokens


def test_execution_create_requests_only_execution_api_scope():
    def handler(request):
        assert request.url.path.endswith("/executions")
        assert json.loads(request.content)["idempotency_key"] == "idem-1"
        return httpx.Response(202, json={"id": SNAPSHOT, "status": "QUEUED"})
    client, requests, tokens = make_client(handler)
    result = client.create_execution(SCOPE, {
        "environment_name": "python", "environment_version": "3.12.0",
        "lockfile_sha256": "a" * 64, "argv": ["python", "-V"], "idempotency_key": "idem-1",
    })
    assert result["status"] == "QUEUED"
    assert tokens[0] == ("gavlix-execution-api-service", ("execution:create",))
    assert requests[0].headers["Authorization"] == "Bearer user-delegated-token"
    assert "cookie" not in requests[0].headers
    client.close()


def test_vfs_create_only_write_and_digest_verified_read():
    body = b"print('gvpr')\n"
    digest = hashlib.sha256(body).hexdigest()
    def handler(request):
        if request.method == "PUT":
            assert request.headers["If-None-Match"] == "*"
            assert request.headers["Content-Type"] == "application/octet-stream"
            assert request.content == body
            return httpx.Response(200, json={
                "path": "src/main.py", "size": len(body), "sha256": digest,
                "version": 1, "updated_at": "2026-11-28T00:00:00Z",
            })
        return httpx.Response(200, content=body, headers={"ETag": '"1"', "X-Content-SHA256": digest})
    client, _, tokens = make_client(handler)
    written = client.write_file(SCOPE, "src/main.py", body, create_only=True)
    read = client.read_file(SCOPE, "src/main.py")
    assert written.version == 1 and read.content == body and read.version == 1
    assert tokens[0][0] == "gavlix-virtual-filesystem-service"
    client.close()


def test_snapshot_restore_requests_dedicated_scope():
    def handler(request):
        assert request.method == "POST"
        assert request.url.path.endswith(f"/snapshots/{SNAPSHOT}/restore")
        return httpx.Response(200, json={
            "restored": True,
            "snapshot": {"id": SNAPSHOT, "created_at": "2026-11-28T00:00:00Z",
                         "file_count": 1, "total_bytes": 5, "created_by": "identity-1"},
        })
    client, _, tokens = make_client(handler)
    result = client.restore_snapshot(SCOPE, SNAPSHOT)
    assert result.restored is True
    assert tokens[0][1] == ("vfs:snapshot:restore", "workspace:read", "authorization:check", "project:write")
    client.close()


def test_invalid_paths_and_unconditional_writes_are_rejected_before_network():
    client, requests, _ = make_client(lambda request: httpx.Response(204))
    with pytest.raises(TypeError):
        client.read_file(SCOPE, "../secret")
    with pytest.raises(TypeError):
        client.write_file(SCOPE, "file.txt", b"x")
    with pytest.raises(TypeError):
        client.delete_file(SCOPE, "file.txt", 0)
    assert requests == []
    client.close()


def test_redirects_are_not_followed():
    client, requests, _ = make_client(lambda request: httpx.Response(302, headers={"Location": "https://evil.test"}))
    with pytest.raises(GvprApiError) as caught:
        client.get_execution(SCOPE, SNAPSHOT)
    assert caught.value.status == 302
    assert len(requests) == 1
    client.close()


def test_invalid_service_origins_fail_closed():
    with pytest.raises(ValueError):
        GvprClient(
            execution_api_url="http://execution.example.test",
            virtual_filesystem_url="https://vfs.test",
            token_provider=lambda *_: "token",
        )


def test_execution_argv_uses_unicode_codepoint_limit():
    def handler(request):
        return httpx.Response(202, json={"id": SNAPSHOT, "status": "QUEUED"})
    client, requests, _ = make_client(handler)
    accepted = {
        "environment_name": "python", "environment_version": "3.12.0",
        "argv": ["python", "界" * 4096], "idempotency_key": "idem-unicode",
    }
    assert client.create_execution(SCOPE, accepted)["status"] == "QUEUED"
    rejected = {**accepted, "argv": ["python", "界" * 4097], "idempotency_key": "idem-too-long"}
    with pytest.raises(TypeError):
        client.create_execution(SCOPE, rejected)
    assert len(requests) == 1
    client.close()
