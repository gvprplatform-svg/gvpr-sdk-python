from __future__ import annotations

import json
import httpx
import pytest

from gvpr_sdk import EnvironmentResolutionClient, GvprApiError

ORG="123e4567-e89b-12d3-a456-426614174000"
PROJECT="123e4567-e89b-12d3-a456-426614174001"
WORKSPACE="123e4567-e89b-12d3-a456-426614174002"
DISCOVERY="123e4567-e89b-12d3-a456-426614174003"
RESOLUTION="123e4567-e89b-12d3-a456-426614174004"


def test_resolution_posts_tenant_scoped_request_with_delegated_scope():
    seen={}
    def token_provider(audience,scopes):
        seen["audience"]=audience;seen["scopes"]=tuple(scopes);return "user-token"
    def handler(request):
        seen["url"]=str(request.url);seen["headers"]=request.headers;seen["body"]=json.loads(request.content)
        return httpx.Response(201,json={"schema_version":"gvpr.environment-resolution/v1","id":RESOLUTION})
    with EnvironmentResolutionClient(resolution_url="https://resolution.example.test",token_provider=token_provider,transport=httpx.MockTransport(handler)) as client:
        result=client.create(ORG,PROJECT,WORKSPACE,{"request_id":"resolve-1","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"},"runtime_overrides":[{"name":"python","constraint":">=3.11.0"}],"package_overrides":[{"ecosystem":"npm","name":"@gavlix/core-runtime","constraint":"^1.0.0"}]})
    assert result["id"]==RESOLUTION
    assert seen["audience"]=="gavlix-environment-resolution-service"
    assert seen["scopes"]==("environment:resolve",)
    assert seen["body"]["discovery_id"]==DISCOVERY
    assert seen["headers"]["authorization"]=="Bearer user-token"
    assert "/workspaces/"+WORKSPACE+"/environment-resolutions" in seen["url"]


def test_resolution_get_and_request_validation():
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json={"schema_version":"gvpr.environment-resolution/v1","id":RESOLUTION})
    with EnvironmentResolutionClient(resolution_url="https://resolution.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        assert client.get(ORG,PROJECT,WORKSPACE,RESOLUTION)["id"]==RESOLUTION
        with pytest.raises(TypeError):
            client.get(ORG,PROJECT,WORKSPACE,"bad-id")
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,{"request_id":"bad id","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"}})
        with pytest.raises(TypeError):
            client.create(ORG,PROJECT,WORKSPACE,{"request_id":"resolve-1","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"},"package_overrides":[{"ecosystem":"pypi","name":"fastapi","constraint":"^1.0.0"}]})
        result=client.create(ORG,PROJECT,WORKSPACE,{"request_id":"resolve-2","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"},"package_overrides":[{"ecosystem":"pypi","name":"FastAPI","constraint":">=0.100,<1"}]})
        assert result["schema_version"]=="gvpr.environment-resolution/v1"
    assert len(calls)==2


def test_resolution_preserves_retry_after_for_active_lease():
    def handler(_):
        return httpx.Response(409,headers={"Retry-After":"2"},json={"error":"resolution_in_progress"})
    with EnvironmentResolutionClient(resolution_url="https://resolution.example.test",token_provider=lambda *_:"token",transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError) as raised:
            client.create(ORG,PROJECT,WORKSPACE,{"request_id":"resolve-1","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"}})
    assert raised.value.service=="environment-resolution"
    assert raised.value.status==409
    assert raised.value.retryable is True
    assert raised.value.retry_after_seconds==2


def test_resolution_target_and_reserved_namespace_validation_match_contract():
    from gvpr_sdk.environment_resolution import _validate_request
    valid={"request_id":"resolve-1","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64","libc":"none","abi":"x"*64}}
    assert _validate_request(valid)["target"]["libc"]=="none"
    invalid={**valid,"target":{**valid["target"],"abi":"x"*65}}
    with pytest.raises(TypeError):
        _validate_request(invalid)
    invalid_package={"request_id":"resolve-2","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"},"package_overrides":[{"ecosystem":"gvpr","name":"npm/express","constraint":"^4.0.0"}]}
    with pytest.raises(TypeError):
        _validate_request(invalid_package)


def test_native_ecosystem_overrides_are_preserved_without_semver_coercion():
    from gvpr_sdk.environment_resolution import _validate_request
    base={"request_id":"resolve-native","discovery_id":DISCOVERY,"target":{"os":"linux","arch":"amd64"}}
    packages=[
        {"ecosystem":"go","name":"github.com/example/module/v2","constraint":"=v2.1.0"},
        {"ecosystem":"maven","name":"org.example:library","constraint":"[1.2,2.0)"},
        {"ecosystem":"rubygems","name":"rails","constraint":"~> 7.1"},
        {"ecosystem":"nuget","name":"Newtonsoft.Json","constraint":"[13.0.1]"},
    ]
    result=_validate_request({**base,"package_overrides":packages})
    assert result["package_overrides"]==packages
