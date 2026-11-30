from __future__ import annotations

import json
import httpx
import pytest

from gvpr_sdk import (
    EnvironmentResolutionClient,
    GvprApiError,
    GradleAppliedPlugin,
    GradlePluginRequest,
    GradlePluginManagement,
    GradleVersionCatalog,
    GradleModel,
    GradleModelProject,
    GradleModelArtifact,
    GradleResolvedDependency,
    GradleResolvedArtifact,
    GradleCapability,
    GradleDependencyConstraint,
    GradleDependencySubstitution,
    GradleCatalogVersion,
)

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


def test_resolution_preserves_go_replacement_identity_and_exclusion_metadata():
    payload={
        "schema_version":"gvpr.environment-resolution/v1","id":RESOLUTION,
        "packages":[{
            "ecosystem":"go","name":"example.com/original","source_name":"example.com/fork",
            "version":"v1.2.0","source_version":"v2.4.0","version_scheme":"gomod","source_integrity":"h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            "source_go_mod_integrity":"h1:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
            "artifact_ref":"123e4567-e89b-42d3-a456-426614174007","scope":"runtime",
            "integrity":"a"*64,"size_bytes":128,
        }],
        "go_resolution":{
            "replacements":[{"old_path":"example.com/original","new_path":"example.com/fork","new_version":"v2.4.0","source_file":"go.mod","applied":True,"selected_version":"v1.2.0","resolved_coordinate":"gomod/x","resolved_version":"v2.4.0"}],
            "exclusions":[{"path":"example.com/original","version":"v1.1.0","source_file":"go.mod","applied":True,"selected_version":"v1.2.0"}],
        },
    }
    with EnvironmentResolutionClient(
        resolution_url="https://resolution.example.test",
        token_provider=lambda *_:"token",
        transport=httpx.MockTransport(lambda _:httpx.Response(200,json=payload)),
    ) as client:
        result=client.get(ORG,PROJECT,WORKSPACE,RESOLUTION)
    assert result["packages"][0]["source_name"]=="example.com/fork"
    assert result["packages"][0]["source_version"]=="v2.4.0"
    assert result["go_resolution"]["replacements"][0]["resolved_version"]=="v2.4.0"
    assert result["go_resolution"]["exclusions"][0]["applied"] is True


def test_gradle_target_attributes_and_capabilities_are_validated_and_preserved():
    from gvpr_sdk.environment_resolution import _validate_request
    target = {
        "os": "linux",
        "arch": "amd64",
        "gradle_attributes": {"org.gradle.usage": "java-runtime", "org.gradle.category": "library"},
        "gradle_capabilities": ["org.example:codec:1.2"],
    }
    request = {"request_id": "gradle-target", "discovery_id": DISCOVERY, "target": target}
    assert _validate_request(request)["target"] == target
    with pytest.raises(TypeError):
        _validate_request({**request, "target": {**target, "gradle_capabilities": ["org.example:codec", "org.example:codec"]}})
    with pytest.raises(TypeError):
        _validate_request({**request, "target": {**target, "gradle_attributes": {"": "bad"}}})

def test_resolution_rejects_container_targets_with_missing_or_mismatched_libc():
    from gvpr_sdk.environment_resolution import _validate_request
    base = {"request_id": "container-target", "discovery_id": DISCOVERY}
    local = {**base, "target": {"os": "linux", "arch": "amd64", "libc": "none"}}
    assert _validate_request(local)["target"]["libc"] == "none"
    with pytest.raises(TypeError):
        _validate_request({**base, "target": {"os": "linux", "arch": "amd64", "execution_mode": "cloud-container", "libc": "none"}})
    with pytest.raises(TypeError):
        _validate_request({**base, "target": {"os": "windows", "arch": "amd64", "execution_mode": "cloud-container", "libc": "glibc"}})
    valid = {**base, "target": {"os": "linux", "arch": "amd64", "execution_mode": "cloud-container", "libc": "glibc"}}
    assert _validate_request(valid)["target"]["libc"] == "glibc"

def test_gradle_model_metadata_types_are_public():
    plugin: GradleAppliedPlugin = {"build_path": ":", "project": ":app", "id": "org.example.plugin", "origin": "plugins-block"}
    request: GradlePluginRequest = {"id": "org.example.plugin", "requested_version": "1.0", "target_version": "2.0", "target_group": "org.example", "target_name": "plugin-impl"}
    management: GradlePluginManagement = {"build_path": ":", "repositories": [], "included_plugin_builds": [], "resolution_strategy_configured": True, "plugin_requests": [request]}
    catalog_version: GradleCatalogVersion = {"alias": "kotlin", "required": "2.0", "preferred": "", "strict": "", "rejected": [], "reject_all": False}
    catalog: GradleVersionCatalog = {"build_path": ":", "name": "libs", "versions": [catalog_version], "libraries": [], "bundles": [], "plugins": []}
    artifact: GradleModelArtifact = {"configuration": "runtimeClasspath", "group": "org.example", "name": "lib", "version": "1.0", "build_path": ":", "project_path": ":app", "file_name": "lib-1.0.jar", "size": 123, "sha256": "a" * 64, "provenance": "gradle-tooling-api-cache", "variant_name": "runtimeElements", "variant_attributes": {}, "capabilities": [GradleCapability(group="org.example", name="lib", version="1.0")]}
    resolved: GradleResolvedDependency = {"configuration": "runtimeClasspath", "requested": "org.example:lib:1.0", "selected_kind": "module", "group": "org.example", "name": "lib", "version": "1.0", "build_path": ":", "project_path": "", "selection_reason": "requested", "is_constraint": False, "requested_attributes": {}, "variant_attributes": {}, "capabilities": [GradleCapability(group="org.example", name="library", version="1.0")]}
    dependency_constraint: GradleDependencyConstraint = {"group": "org.example", "name": "lib", "configuration": "runtimeClasspath", "version_constraint": {"required": "1.0", "preferred": "", "strict": "", "rejected": [], "reject_all": False}}
    substitution: GradleDependencySubstitution = {"configuration": "runtimeClasspath", "from_group": "org.legacy", "from_name": "lib", "to_group": "org.example", "to_name": "lib", "to_version": "1.0"}
    project: GradleModelProject = {"build_path": ":", "path": ":app", "directory": "app", "group": "org.example", "name": "app", "version": "1.0", "dependencies": [], "resolved_dependencies": [resolved], "artifacts": [artifact], "constraints": [dependency_constraint], "substitutions": [substitution]}
    model: GradleModel = {"schema_version": "gvpr.gradle-model/v1", "plugins": [plugin], "version_catalogs": [catalog], "plugin_management": [management], "projects": [project]}
    assert model["plugins"][0]["id"] == "org.example.plugin"
    assert model["plugin_management"][0]["plugin_requests"][0]["target_version"] == "2.0"
    assert model["projects"][0]["artifacts"][0]["file_name"] == "lib-1.0.jar"
    resolved_artifact: GradleResolvedArtifact = {"build_path": ":", "project_path": ":app", "configuration": "runtimeClasspath", "coordinate": "maven/xn5zgoltfpbqw24dmmu_core", "group": "org.example", "name": "lib", "version": "1.0", "variant": "runtimeElements", "filename": "lib-1.0.jar", "package_id": "11111111-1111-4111-8111-111111111111", "version_id": "22222222-2222-4222-8222-222222222222", "artifact_id": "33333333-3333-4333-8333-333333333333", "sha256": "a" * 64, "size_bytes": 123, "variant_attributes": {}, "capabilities": [GradleCapability(group="org.example", name="lib", version="1.0")]}
    assert resolved_artifact["capabilities"][0]["name"] == "lib"
