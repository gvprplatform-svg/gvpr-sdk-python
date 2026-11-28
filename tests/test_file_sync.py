from __future__ import annotations

import base64
import json

import httpx
import pytest

from gvpr_sdk import FileSyncClient, GvprApiError

ORG = "123e4567-e89b-12d3-a456-426614174000"
PROJECT = "123e4567-e89b-12d3-a456-426614174001"
WORKSPACE = "123e4567-e89b-12d3-a456-426614174002"
SESSION = "123e4567-e89b-12d3-a456-426614174003"
CONFLICT = "123e4567-e89b-12d3-a456-426614174004"


def test_create_session_uses_delegated_file_sync_scope_and_idempotency_key():
    seen = {}
    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json={"id": SESSION, "state": "queued", "request_id": "stable-1"})
    def token_provider(audience, scopes):
        seen["audience"] = audience
        seen["scopes"] = tuple(scopes)
        return "delegated-access-token"
    transport = httpx.MockTransport(handler)
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=token_provider, transport=transport) as client:
        result = client.create_session(
            ORG, PROJECT, WORKSPACE, request_id="stable-1", base_revision=7,
            operations=[{"path":"src/main.py","kind":"upsert","payload":base64.b64encode(b"print(1)").decode(),"base_remote_etag":"*"}],
        )
    assert result["id"] == SESSION
    assert seen["audience"] == "gavlix-file-sync-service"
    assert seen["scopes"] == ("file-sync:write",)
    assert seen["authorization"] == "Bearer delegated-access-token"
    assert seen["body"]["request_id"] == "stable-1"
    assert seen["body"]["base_revision"] == 7


def test_create_session_rejects_unsafe_and_duplicate_paths_before_network():
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=lambda *_: "token", transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))) as client:
        for path in ("../secret", "/etc/passwd", "a//b", "a/./b", "a\\b"):
            with pytest.raises(TypeError):
                client.create_session(ORG, PROJECT, WORKSPACE, request_id="r", base_revision=0, operations=[{"path":path,"kind":"delete","base_remote_etag":"etag"}])
        with pytest.raises(TypeError):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="r", base_revision=0, operations=[
                {"path":"a.txt","kind":"delete","base_remote_etag":"etag"},
                {"path":"a.txt","kind":"delete","base_remote_etag":"etag"},
            ])


def test_manual_conflict_resolution_requires_valid_base64_and_uses_resolve_scope():
    seen = {}
    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json={"id": SESSION, "state": "queued"})
    def provider(audience, scopes):
        seen["audience"] = audience
        seen["scopes"] = tuple(scopes)
        return "token"
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=provider, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TypeError):
            client.resolve_conflict(ORG, PROJECT, WORKSPACE, CONFLICT, resolution="manual", replacement_content="not base64!")
        result = client.resolve_conflict(ORG, PROJECT, WORKSPACE, CONFLICT, resolution="manual", replacement_content=base64.b64encode(b"fixed").decode())
    assert result["state"] == "queued"
    assert seen["audience"] == "gavlix-file-sync-service"
    assert seen["scopes"] == ("file-sync:resolve",)
    assert seen["body"]["replacement_content"] == base64.b64encode(b"fixed").decode()


def test_file_sync_http_errors_preserve_service_status_and_code():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error":"idempotency_conflict"})
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=lambda *_: "token", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError) as raised:
            client.get_session(ORG, PROJECT, WORKSPACE, SESSION)
    assert raised.value.service == "file-sync"
    assert raised.value.status == 409
    assert raised.value.code == "idempotency_conflict"
