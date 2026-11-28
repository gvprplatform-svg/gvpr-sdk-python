from __future__ import annotations

import json
import pytest
import httpx

from gvpr_sdk import GvprApiError, SourceControlClient

ORG="123e4567-e89b-12d3-a456-426614174000"
PROJECT="123e4567-e89b-12d3-a456-426614174001"
CONNECTION="123e4567-e89b-12d3-a456-426614174002"


def test_create_connection_uses_delegated_scope_and_does_not_persist_secrets():
    seen={}
    def handler(request):
        seen["url"]=str(request.url)
        seen["token"]=request.headers["Authorization"]
        seen["body"]=json.loads(request.content)
        return httpx.Response(201,json={"id":CONNECTION,"provider":"github","repository_name":"demo"})
    def provider(audience,scopes):
        seen["audience"]=audience;seen["scopes"]=tuple(scopes);return "user-token"
    with SourceControlClient(source_control_url="https://source.example.test",token_provider=provider,transport=httpx.MockTransport(handler)) as client:
        result=client.create_connection(ORG,PROJECT,provider="github",owner="octo",repository="demo",access_token="provider-secret",webhook_secret="w"*40)
    assert result["id"]==CONNECTION
    assert seen["audience"]=="gavlix-source-control-integration-service"
    assert seen["scopes"]==("source-control:write",)
    assert seen["token"]=="Bearer user-token"
    assert seen["body"]["access_token"]=="provider-secret"
    assert len(seen["body"]["webhook_secret"])==40


def test_branch_and_commit_operations_keep_request_id_and_revision_precondition():
    seen=[]
    def handler(request):
        seen.append((request.method,request.url.path,dict(request.url.params),json.loads(request.content) if request.content else None))
        if request.url.path.endswith("/branches"):
            return httpx.Response(201,json={"name":"feature/x","sha":"a"*40,"protected":False})
        return httpx.Response(201,json={"sha":"b"*40,"message":"update","author":"octo","date":"2026-01-01T00:00:00Z","url":"https://github.com/octo/demo/commit/"+"b"*40})
    with SourceControlClient(source_control_url="https://source.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        branch=client.create_branch(ORG,PROJECT,CONNECTION,request_id="branch-1",branch="feature/x",from_branch="main")
        commit=client.create_commit(ORG,PROJECT,CONNECTION,request_id="commit-1",branch="feature/x",path="src/main.py",message="update",content="print(1)",base_sha="a"*40)
    assert branch["name"]=="feature/x" and commit["sha"]=="b"*40
    assert seen[0][3]=={"request_id":"branch-1","branch":"feature/x","from_branch":"main"}
    assert seen[1][3]["base_sha"]=="a"*40
    assert seen[1][3]["path"]=="src/main.py"


def test_source_control_rejects_path_traversal_and_invalid_branch_before_network():
    calls=[]
    with SourceControlClient(source_control_url="https://source.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(lambda request:(calls.append(request) or httpx.Response(200,json={})))) as client:
        with pytest.raises(TypeError):
            client.create_commit(ORG,PROJECT,CONNECTION,request_id="r",branch="main",path="../secrets",message="bad",content="x")
        with pytest.raises(TypeError):
            client.create_branch(ORG,PROJECT,CONNECTION,request_id="r",branch="../main",from_branch="main")
        with pytest.raises(TypeError):
            client.create_connection(ORG,PROJECT,provider="github",owner="octo",repository="demo",access_token="secret",webhook_secret="short")
    assert calls==[]


def test_source_control_http_errors_preserve_conflict_status():
    def handler(_):
        return httpx.Response(409,json={"error":"revision_conflict","message":"head changed"})
    with SourceControlClient(source_control_url="https://source.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError) as raised:
            client.list_connections(ORG,PROJECT)
    assert raised.value.service=="source-control"
    assert raised.value.status==409
    assert raised.value.code=="revision_conflict"
