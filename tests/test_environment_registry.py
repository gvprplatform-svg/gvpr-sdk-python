from __future__ import annotations

import httpx
import pytest

from gvpr_sdk import EnvironmentRegistryClient, GvprApiError

ORG="123e4567-e89b-12d3-a456-426614174000"
PROJECT="123e4567-e89b-12d3-a456-426614174001"
WORKSPACE="123e4567-e89b-12d3-a456-426614174002"
RESOLUTION="123e4567-e89b-12d3-a456-426614174003"
ENVIRONMENT="123e4567-e89b-12d3-a456-426614174004"
VERSION={"id":ENVIRONMENT,"organization_id":ORG,"project_id":PROJECT,"name":"development","version":"1.0.0","digest":"a"*64,"policy_revision":"policy-v1","status":"ACTIVE","created_by":"123e4567-e89b-12d3-a456-426614174005","created_at":"2026-11-28T12:00:00Z","manifest":{}}
POLICY={"image":"ghcr.io/gvprplatform-svg/python-runtime","image_digest":"sha256:"+"b"*64,"rootfs_manifest_sha256":"c"*64,"network":{"mode":"disabled"},"resources":{"cpu_millis":1000,"memory_mib":512,"pids_limit":128,"timeout_seconds":300},"secret_refs":{}}


def test_publish_from_resolution_uses_both_scopes_and_immutable_resolution_reference():
    seen={}
    def token_provider(audience,scopes):
        seen["audience"]=audience;seen["scopes"]=tuple(scopes);return "registry-token"
    def handler(request):
        seen["url"]=str(request.url);seen["headers"]=request.headers;seen["body"]=__import__("json").loads(request.content)
        return httpx.Response(201,json=VERSION)
    with EnvironmentRegistryClient(registry_url="https://registry.example.test",token_provider=token_provider,transport=httpx.MockTransport(handler)) as client:
        result=client.publish_from_resolution(ORG,PROJECT,{"name":"development","version":"1.0.0","workspace_id":WORKSPACE,"resolution_id":RESOLUTION,"policy":POLICY})
    assert result["id"]==ENVIRONMENT
    assert seen["audience"]=="gavlix-environment-registry-service"
    assert seen["scopes"]==("environment:publish","environment:resolve")
    assert seen["body"]["resolution_id"]==RESOLUTION
    assert seen["headers"]["authorization"]=="Bearer registry-token"
    assert seen["url"].endswith("/environments/from-resolution")


def test_get_uses_environment_read_scope_and_validates_scope():
    seen={}
    def token_provider(audience,scopes):
        seen["audience"]=audience;seen["scopes"]=tuple(scopes);return "read-token"
    def handler(request):
        seen["url"]=str(request.url)
        return httpx.Response(200,json=VERSION)
    with EnvironmentRegistryClient(registry_url="https://registry.example.test",token_provider=token_provider,transport=httpx.MockTransport(handler)) as client:
        assert client.get(ORG,PROJECT,"development","1.0.0")["id"]==ENVIRONMENT
    assert seen["scopes"]==("environment:read",)
    assert seen["url"].endswith("/environments/development/versions/1.0.0")


def test_registry_rejects_network_enabled_or_incomplete_policy_before_transport():
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(201,json=VERSION)
    with EnvironmentRegistryClient(registry_url="https://registry.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        invalid={**POLICY,"network":{"mode":"enabled"}}
        with pytest.raises(TypeError):
            client.publish_from_resolution(ORG,PROJECT,{"name":"development","version":"1.0.0","workspace_id":WORKSPACE,"resolution_id":RESOLUTION,"policy":invalid})
        invalid={**POLICY,"resources":{"cpu_millis":1000}}
        with pytest.raises(TypeError):
            client.publish_from_resolution(ORG,PROJECT,{"name":"development","version":"1.0.0","workspace_id":WORKSPACE,"resolution_id":RESOLUTION,"policy":invalid})
    assert calls==[]


def test_registry_rejects_cross_project_response_substitution():
    response={**VERSION,"project_id":ORG}
    with EnvironmentRegistryClient(registry_url="https://registry.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(lambda _:httpx.Response(201,json=response))) as client:
        with pytest.raises(GvprApiError):
            client.publish_from_resolution(ORG,PROJECT,{"name":"development","version":"1.0.0","workspace_id":WORKSPACE,"resolution_id":RESOLUTION,"policy":POLICY})


def test_publish_policy_requires_rootfs_integrity_manifest_digest():
    with EnvironmentRegistryClient(registry_url="https://registry.example.test", token_provider=lambda *_: "token",
                                   transport=httpx.MockTransport(lambda request: httpx.Response(500))) as client:
        with pytest.raises(TypeError):
            client.publish_from_resolution(ORG, PROJECT, {"name": "development", "version": "1.0.0",
                "workspace_id": WORKSPACE, "resolution_id": RESOLUTION,
                "policy": {**POLICY, "rootfs_manifest_sha256": "bad"}})
        policy = dict(POLICY)
        policy.pop("rootfs_manifest_sha256")
        with pytest.raises(TypeError):
            client.publish_from_resolution(ORG, PROJECT, {"name": "development", "version": "1.0.0",
                "workspace_id": WORKSPACE, "resolution_id": RESOLUTION, "policy": policy})
