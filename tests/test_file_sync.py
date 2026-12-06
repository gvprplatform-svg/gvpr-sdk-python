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

def test_create_session_rejects_non_nfc_and_aggregate_payload_over_ten_mib_before_network():
    calls = {"tokens": 0, "requests": 0}
    def token_provider(*_):
        calls["tokens"] += 1
        return "token"
    def handler(_):
        calls["requests"] += 1
        return httpx.Response(202, json={"id": SESSION})
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=token_provider, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TypeError):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="r", base_revision=0,
                                  operations=[{"path":"e\u0301.txt","kind":"upsert","payload":""}])
        payload_a = base64.b64encode(b"a" * (6 * 1024 * 1024)).decode()
        payload_b = base64.b64encode(b"b" * (5 * 1024 * 1024)).decode()
        with pytest.raises(TypeError, match="aggregate decoded-payload limit"):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="aggregate", base_revision=0,
                                  operations=[{"path":"a.bin","kind":"upsert","payload":payload_a},
                                              {"path":"b.bin","kind":"upsert","payload":payload_b}])
        with pytest.raises(TypeError):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="bad\nrequest", base_revision=0,
                                  operations=[{"path":"a.bin","kind":"upsert","payload":""}])
    assert calls == {"tokens": 0, "requests": 0}


def test_file_sync_response_body_is_bounded():
    def handler(_):
        return httpx.Response(200, content=b"x" * (8 * 1024 * 1024 + 1))
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=lambda *_: "token",
                        transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError) as raised:
            client.get_session(ORG, PROJECT, WORKSPACE, SESSION)
    assert raised.value.service == "file-sync"
    assert raised.value.status == 502
    assert raised.value.code == "response_too_large"

def test_file_sync_preserves_supported_git_modes_and_rejects_gitlinks():
    seen = {}
    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json={"id": SESSION, "state": "queued"})
    with FileSyncClient(file_sync_url="https://sync.example.test", token_provider=lambda *_: "token",
                        transport=httpx.MockTransport(handler)) as client:
        client.create_session(
            ORG, PROJECT, WORKSPACE, request_id="mode-1", base_revision=0,
            operations=[
                {"path":"bin/tool","kind":"upsert","mode":"100755","payload":base64.b64encode(b"#!/bin/sh").decode()},
                {"path":"docs/current","kind":"upsert","mode":"120000","payload":base64.b64encode(b"../manual/current.md").decode()},
            ],
        )
        assert [item["mode"] for item in seen["body"]["operations"]] == ["100755", "120000"]
        with pytest.raises(TypeError):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="mode-2", base_revision=0,
                                  operations=[{"path":"module","kind":"upsert","mode":"160000","payload":""}])
        with pytest.raises(TypeError):
            client.create_session(ORG, PROJECT, WORKSPACE, request_id="mode-3", base_revision=0,
                                  operations=[{"path":"module","kind":"delete","mode":"100755","base_remote_etag":"etag"}])
