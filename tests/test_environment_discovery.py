from __future__ import annotations

import base64
import hashlib
import json
import httpx
import pytest

from gvpr_sdk import EnvironmentDiscoveryClient, GvprApiError

ORG="123e4567-e89b-12d3-a456-426614174000"
PROJECT="123e4567-e89b-12d3-a456-426614174001"
WORKSPACE="123e4567-e89b-12d3-a456-426614174002"
DISCOVERY="123e4567-e89b-12d3-a456-426614174003"


def test_discovery_posts_only_bounded_base64_files_and_required_delegated_scopes():
    seen={}
    content=b'{"dependencies":{"react":"^19.0.0"}}'
    def token_provider(audience,scopes):
        seen["audience"]=audience;seen["scopes"]=tuple(scopes);return "user-token"
    def handler(request):
        seen["url"]=str(request.url);seen["body"]=json.loads(request.content)
        return httpx.Response(201,json={"id":DISCOVERY,"request_id":"scan-1","result":{"ecosystems":["node"]}})
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=token_provider,transport=httpx.MockTransport(handler)) as client:
        result=client.create(ORG,PROJECT,WORKSPACE,request_id="scan-1",files=[{"path":"package.json","content":content}],source_revision="a"*40)
    assert result["id"]==DISCOVERY
    assert seen["audience"]=="gavlix-environment-discovery-service"
    assert seen["scopes"]==("environment:discover","workspace:read","authorization:check")
    item=seen["body"]["files"][0]
    assert base64.b64decode(item["content_base64"])==content
    assert item["sha256"]==hashlib.sha256(content).hexdigest()
    assert "/workspaces/"+WORKSPACE+"/discoveries" in seen["url"]


def test_discovery_rejects_secret_paths_traversal_duplicate_and_oversized_files():
    calls=[]
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(lambda request:(calls.append(request) or httpx.Response(201,json={})))) as client:
        for path in ("../package.json",".env.production","secrets/token.txt","C:/project/package.json"):
            with pytest.raises(TypeError):
                client.create(ORG,PROJECT,WORKSPACE,request_id="scan-1",files=[{"path":path,"content":b"x"}])
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,request_id="scan-1",files=[{"path":"package.json","content":b"x"},{"path":"package.json","content":b"y"}])
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,request_id="scan-1",files=[{"path":"large.lock","content":b"x"*(10*1024*1024+1)}])
    assert calls==[]


def test_discovery_maps_tenant_conflict_without_retrying_mutation():
    def handler(_):
        return httpx.Response(409,json={"error":"idempotency_conflict","message":"request id already used"})
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError) as raised:
            client.create(ORG,PROJECT,WORKSPACE,request_id="scan-1",files=[{"path":"package.json","content":b"{}"}])
    assert raised.value.service=="environment-discovery"
    assert raised.value.status==409
    assert raised.value.code=="idempotency_conflict"

def test_discovery_binds_pinned_vfs_snapshot_and_go_module_root():
    seen={}
    def handler(request):
        seen["body"]=json.loads(request.content)
        return httpx.Response(201,json={"id":DISCOVERY,"request_id":"scan-go","result":{"workspace_snapshot_id":"123e4567-e89b-12d3-a456-426614174004","go_module_root":"services/app"}})
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        result=client.create(ORG,PROJECT,WORKSPACE,request_id="scan-go",files=[{"path":"services/app/go.mod","content":b"module example.com/app\\n"}],workspace_snapshot_id="123e4567-e89b-12d3-a456-426614174004",go_module_root="services/app")
    assert seen["body"]["workspace_snapshot_id"]=="123e4567-e89b-12d3-a456-426614174004"
    assert seen["body"]["go_module_root"]=="services/app"
    assert result["id"]==DISCOVERY
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,request_id="scan-bad",files=[{"path":"go.mod","content":b"module example.com/app\\n"}],go_module_root="../escape")


def test_gradle_evaluation_status_and_cancellation_are_tenant_scoped():
    seen=[]
    evaluation={"evaluation_id":"123e4567-e89b-12d3-a456-426614174005","request_id":"scan-1","organization_id":ORG,"project_id":PROJECT,"workspace_id":WORKSPACE,"snapshot_id":"123e4567-e89b-12d3-a456-426614174006","status":"RUNNING","diagnostics":[]}
    def handler(request):
        seen.append(request)
        value={**evaluation,"status":"CANCELLED" if request.method=="DELETE" else "RUNNING"}
        return httpx.Response(200,json=value)
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        current=client.get_gradle_evaluation(ORG,PROJECT,WORKSPACE,DISCOVERY)
        cancelled=client.cancel_gradle_evaluation(ORG,PROJECT,WORKSPACE,DISCOVERY)
    assert current["status"]=="RUNNING"
    assert cancelled["status"]=="CANCELLED"
    assert [request.method for request in seen]==["GET","DELETE"]
    assert all(request.url.path.endswith("/"+DISCOVERY+"/gradle-evaluation") for request in seen)

def test_wait_for_gradle_evaluation_returns_only_identity_bound_complete_model():
    calls=[]
    evaluation={"evaluation_id":"123e4567-e89b-12d3-a456-426614174005","request_id":"scan-1",
                "organization_id":ORG,"project_id":PROJECT,"workspace_id":WORKSPACE,
                "snapshot_id":"123e4567-e89b-12d3-a456-426614174006","diagnostics":[]}
    def handler(request):
        calls.append(request)
        if len(calls)==1:
            return httpx.Response(200,json={**evaluation,"status":"RUNNING"})
        model={"schema_version":"gvpr.gradle-model/v1","request_id":"scan-1",
               "evaluation_id":evaluation["evaluation_id"],"organization_id":ORG,"project_id":PROJECT,
               "workspace_id":WORKSPACE,"snapshot_id":evaluation["snapshot_id"],"status":"complete"}
        return httpx.Response(200,json={**evaluation,"status":"SUCCEEDED","result":model})
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",
                                    token_provider=lambda *_:"token",
                                    transport=httpx.MockTransport(handler)) as client:
        result=client.wait_for_gradle_evaluation(ORG,PROJECT,WORKSPACE,DISCOVERY,timeout=2,interval=0.1)
    assert result["status"]=="SUCCEEDED"
    assert len(calls)==2

def test_discovery_sends_explicit_nested_gradle_root_and_rejects_traversal():
    seen={}
    def handler(request):
        seen["body"]=json.loads(request.content)
        return httpx.Response(201,json={"id":DISCOVERY,"request_id":"scan-gradle"})
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        client.create(ORG,PROJECT,WORKSPACE,request_id="scan-gradle",
                      files=[{"path":"apps/service/settings.gradle.kts","content":b'rootProject.name = "service"'}],
                      workspace_snapshot_id="123e4567-e89b-12d3-a456-426614174004",
                      gradle_root_dir="apps/service")
    assert seen["body"]["gradle_root_dir"]=="apps/service"
    with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,request_id="scan-gradle-bad",
                          files=[{"path":"settings.gradle","content":b"rootProject.name = 'root'"}],
                          gradle_root_dir="../outside")
    for invalid_root in ("é" * 600, "apps/.GIT/build"):
        with EnvironmentDiscoveryClient(discovery_url="https://discovery.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(TypeError):
                client.create(ORG,PROJECT,WORKSPACE,request_id="scan-gradle-invalid",
                              files=[{"path":"settings.gradle","content":b"rootProject.name = 'root'"}],
                              gradle_root_dir=invalid_root)

