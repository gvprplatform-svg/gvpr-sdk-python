from __future__ import annotations

import httpx
import pytest

from gvpr_sdk import BuildClient, GvprApiError

LOCK = {
    "schema_version": "gvpr.lock/v1",
    "lockfile_sha256": "a" * 64,
    "roots": [{"coordinate": "npm/left-pad", "constraint": "^1.0.0"}],
    "packages": [{"coordinate": "npm/left-pad", "artifact_id": "123e4567-e89b-12d3-a456-426614174000",
                  "sha256": "b" * 64, "size_bytes": 32}],
    "install_order": ["npm/left-pad"],
    "target": {"os": "linux", "arch": "amd64", "libc": "glibc", "execution_mode": "local-process"},
    "target_decisions": [{"coordinate": "npm/left-pad", "compatible": True, "checks": ["platform"], "reasons": []}],
}
TARGET = {"operating_system": "linux", "architecture": "amd64", "libc": "glibc", "execution_mode": "local-process"}


def test_build_client_uses_required_scopes_and_preserves_compatibility_boundary():
    seen = {}
    def token_provider(audience, scopes):
        seen["audience"] = audience
        seen["scopes"] = tuple(scopes)
        return "delegated-token"
    def handler(request):
        seen["body"] = request.read()
        seen["authorization"] = request.headers["authorization"]
        return httpx.Response(200, json={
            "status": "lock_and_artifacts_verified",
            "registry_verified": True,
            "target_compatibility": "compatible",
            "lockfile_sha256": LOCK["lockfile_sha256"],
            "target": TARGET,
            "verified_artifacts": [{"coordinate": "npm/left-pad", "artifact_id": LOCK["packages"][0]["artifact_id"],
                                    "sha256": "b" * 64, "size_bytes": 32, "content_type": "application/octet-stream"}],
            "install_order": ["npm/left-pad"],
        })
    with BuildClient(build_url="https://build.example.test", token_provider=token_provider,
                     transport=httpx.MockTransport(handler)) as client:
        result = client.validate_lock({"lockfile": LOCK, "target": TARGET})
    assert result["status"] == "lock_and_artifacts_verified"
    assert result["target_compatibility"] == "compatible"
    assert seen["audience"] == "gavlix-build-service"
    assert seen["scopes"] == ("build:execute", "artifact:inspect", "packages:read")
    assert seen["authorization"] == "Bearer delegated-token"


def test_build_client_rejects_bad_lock_and_target_before_transport():
    calls = []
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500))) as client:
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": {**LOCK, "lockfile_sha256": "bad"}, "target": TARGET})
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": LOCK, "target": {**TARGET, "architecture": "mips"}})
    assert calls == []


def test_build_client_rejects_untrusted_target_compatibility_claim():
    def handler(_):
        return httpx.Response(200, json={"status": "lock_and_artifacts_verified",
            "registry_verified": True,
                                         "target_compatibility": "verified",
                                         "lockfile_sha256": LOCK["lockfile_sha256"]})
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GvprApiError):
            client.validate_lock({"lockfile": LOCK, "target": TARGET})


def test_build_client_materializes_lock_into_authorized_vfs_workspace():
    scope = {
        "organization_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
    }
    seen = {}
    def token_provider(audience, scopes):
        seen["audience"] = audience
        seen["scopes"] = tuple(scopes)
        return "delegated-token"
    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.read()
        return httpx.Response(200, json={
            "status": "lock_and_artifacts_verified_and_materialized",
            "registry_verified": True,
            "target_compatibility": "compatible",
            "lockfile_sha256": LOCK["lockfile_sha256"],
            **scope,
            "materializations": [{"coordinate": "npm/left-pad", "files": 2, "bytes": 128,
                                 "workspace_prefix": ".gvpr/packages/a/1.0.0"}],
            "lockfile_path": ".gvpr/locks/" + LOCK["lockfile_sha256"] + ".json",
            "manifest_path": ".gvpr/materializations/" + LOCK["lockfile_sha256"] + ".json",
            "install_order": ["npm/left-pad"],
        })
    with BuildClient(build_url="https://build.example.test", token_provider=token_provider,
                     transport=httpx.MockTransport(handler)) as client:
        result = client.materialize_lock({"lockfile": LOCK, "target": TARGET, **scope})
    assert result["status"] == "lock_and_artifacts_verified_and_materialized"
    assert seen["audience"] == "gavlix-build-service"
    assert seen["scopes"] == ("build:execute", "artifact:inspect", "artifact:read", "packages:read", "vfs:file:read", "vfs:file:write")
    assert seen["path"] == "/v1/builds/materialize-lock"


def test_build_client_rejects_invalid_workspace_scope_before_transport():
    calls = []
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500))) as client:
        with pytest.raises(TypeError):
            client.materialize_lock({"lockfile": LOCK, "target": TARGET, "organization_id": "bad",
                                     "project_id": "22222222-2222-4222-8222-222222222222",
                                     "workspace_id": "33333333-3333-4333-8333-333333333333"})
    assert calls == []


def test_build_client_executes_materialized_lock_through_execution_api():
    scope = {
        "organization_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
    }
    execution = {"environment_name": "node-build", "environment_version": "1.0.0",
                 "argv": ["npm", "run", "build"], "idempotency_key": "build-0000000001"}
    seen = {}
    def token_provider(audience, scopes):
        seen["audience"] = audience
        seen["scopes"] = tuple(scopes)
        return "delegated-token"
    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.read()
        return httpx.Response(202, json={
            "status": "build_execution_queued",
            "registry_verified": True,
            "target_compatibility": "compatible",
            "lockfile_sha256": LOCK["lockfile_sha256"],
            "lockfile_path": ".gvpr/locks/a.json",
            "manifest_path": ".gvpr/materializations/a.json",
            "execution": {"id": "44444444-4444-4444-8444-444444444444", "status": "QUEUED"},
        })
    target = {**TARGET, "execution_mode": "cloud-container"}
    with BuildClient(build_url="https://build.example.test", token_provider=token_provider,
                     transport=httpx.MockTransport(handler)) as client:
        result = client.execute({"lockfile": LOCK, "target": target, **scope, **execution})
    assert result["status"] == "build_execution_queued"
    assert result["execution"]["id"] == "44444444-4444-4444-8444-444444444444"
    assert seen["audience"] == "gavlix-build-service"
    assert seen["scopes"] == ("build:execute", "artifact:inspect", "artifact:read", "packages:read", "vfs:file:read", "vfs:file:write", "execution:create", "execution:cancel")
    assert seen["path"] == "/v1/builds/execute"


def test_build_client_rejects_non_linux_execution_target():
    scope = {"organization_id": "11111111-1111-4111-8111-111111111111",
             "project_id": "22222222-2222-4222-8222-222222222222",
             "workspace_id": "33333333-3333-4333-8333-333333333333"}
    execution = {"environment_name": "node-build", "environment_version": "1.0.0",
                 "argv": ["npm", "run", "build"], "idempotency_key": "build-0000000001"}
    calls = []
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500))) as client:
        with pytest.raises(TypeError):
            client.execute({"lockfile": LOCK, "target": {**TARGET, "architecture": "arm64",
                                 "execution_mode": "cloud-container"}, **scope, **execution})
    assert calls == []

def _local_lock():
    import copy
    lock = copy.deepcopy(LOCK)
    lock["packages"][0]["coordinate"] = "gomod/abcdefghijklmnopqrstuvwxyz234567"
    lock["packages"][0]["version"] = "v1.2.3"
    lock["packages"][0]["version_scheme"] = "gomod"
    lock["packages"][0]["local_source"] = {
        "provenance_id": "44444444-4444-4444-8444-444444444444",
        "organization_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "snapshot_id": "55555555-5555-4555-8555-555555555555",
        "module_path": "example.com/local",
        "module_root": "modules/local",
        "source_file": "app/go.mod",
        "source_sha256": "c" * 64,
        "tree_sha256": "d" * 64,
        "archive_sha256": "b" * 64,
    }
    return lock


def test_build_client_accepts_local_artifact_without_registry_verification():
    lock = _local_lock()
    def handler(_):
        return httpx.Response(200, json={
            "status": "lock_and_artifacts_verified",
            "registry_verified": False,
            "target_compatibility": "compatible",
            "lockfile_sha256": lock["lockfile_sha256"],
            "target": TARGET,
            "verified_artifacts": [{"coordinate": lock["packages"][0]["coordinate"], "artifact_id": "66666666-6666-4666-8666-666666666666",
                                    "sha256": "b" * 64, "size_bytes": 32, "content_type": "application/zip"}],
            "install_order": [lock["packages"][0]["coordinate"]],
        })
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(handler)) as client:
        result = client.validate_lock({"lockfile": lock, "target": TARGET})
    assert result["registry_verified"] is False


def test_build_client_requires_local_go_overlay_after_materialization():
    lock = _local_lock()
    scope = {"organization_id": "11111111-1111-4111-8111-111111111111",
             "project_id": "22222222-2222-4222-8222-222222222222",
             "workspace_id": "33333333-3333-4333-8333-333333333333"}
    def handler(_):
        return httpx.Response(200, json={
            "status": "lock_and_artifacts_verified_and_materialized",
            "registry_verified": False,
            "target_compatibility": "compatible",
            "lockfile_sha256": lock["lockfile_sha256"],
            **scope,
            "materializations": [{"coordinate": lock["packages"][0]["coordinate"], "files": 2, "bytes": 128, "workspace_prefix": ".gvpr/packages/local/v1.2.3"}],
            "lockfile_path": ".gvpr/locks/" + lock["lockfile_sha256"] + ".json",
            "manifest_path": ".gvpr/materializations/" + lock["lockfile_sha256"] + ".json",
            "install_order": [lock["packages"][0]["coordinate"]],
            "go_mod_overlay_path": "app/.gvpr-" + lock["lockfile_sha256"] + "-none.mod",
        })
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(handler)) as client:
        result = client.materialize_lock({"lockfile": lock, "target": TARGET, **scope})
    assert result["registry_verified"] is False
    assert result["go_mod_overlay_path"].endswith(".mod")


def test_build_client_preserves_and_validates_complete_ecosystem_target():
    selectors = {
        "gradle_attributes": {"org.gradle.usage": "java-runtime", "org.gradle.category": "library"},
        "gradle_capabilities": ["org.example:codec:1.2"],
        "rust_features": ["serde"],
        "python_extras": ["security"],
        "pep508_environment": {"python_version": "3.12", "sys_platform": "linux"},
    }
    seen = {}
    def handler(request):
        seen["target"] = __import__("json").loads(request.read())["target"]
        return httpx.Response(200, json={
            "status": "lock_and_artifacts_verified", "registry_verified": True,
            "target_compatibility": "compatible", "lockfile_sha256": LOCK["lockfile_sha256"],
            "target": {**TARGET, **selectors}, "verified_artifacts": [
                {"coordinate": "npm/left-pad", "artifact_id": LOCK["packages"][0]["artifact_id"],
                 "sha256": "b" * 64, "size_bytes": 32, "content_type": "application/octet-stream"}],
            "install_order": ["npm/left-pad"],
        })
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(handler)) as client:
        client.validate_lock({"lockfile": LOCK, "target": {**TARGET, **selectors}})
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": LOCK, "target": {**TARGET, "gradle_attributes": {"": "bad"}}})
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": LOCK, "target": {**TARGET, "gradle_capabilities": ["x", "x"]}})
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": LOCK, "target": {**TARGET, "pep508_environment": {"Python-Version": "3.12"}}})
    assert seen["target"]["gradle_attributes"] == selectors["gradle_attributes"]
    assert seen["target"]["gradle_capabilities"] == selectors["gradle_capabilities"]
    assert seen["target"]["rust_features"] == selectors["rust_features"]
    assert seen["target"]["python_extras"] == selectors["python_extras"]
    assert seen["target"]["pep508_environment"] == selectors["pep508_environment"]


def test_build_client_rejects_native_file_evidence_not_bound_to_package_artifact():
    invalid = {**LOCK, "target_decisions": [{
        "coordinate": "npm/left-pad", "compatible": True, "checks": ["platform"], "reasons": [],
        "selected_native_files": ["prebuilds/linux.node"],
        "selected_native_binaries": [{
            "path": "prebuilds/linux.node", "sha256": "c" * 64, "artifact_sha256": "d" * 64,
            "registration": "node-api",
        }],
    }]}
    calls = []
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500))) as client:
        with pytest.raises(TypeError):
            client.validate_lock({"lockfile": invalid, "target": TARGET})
    assert calls == []

def test_build_client_binds_verified_gradle_artifacts_to_version_variant_and_digest():
    coordinate = "maven/xn5zgoltfpbqw24dmmu_core"
    gradle_package = {
        **LOCK["packages"][0],
        "coordinate": coordinate,
        "version": "1.2.3",
        "version_scheme": "maven",
        "gradle_variant": "runtimeElements",
        "gradle_artifacts": [{
            "variant": "runtimeElements",
            "filename": "core-1.2.3.jar",
            "artifact_id": "66666666-6666-4666-8666-666666666666",
            "sha256": "c" * 64,
            "size_bytes": 128,
        }],
    }
    gradle_lock = {**LOCK, "packages": [gradle_package], "install_order": [coordinate]}
    response = {
        "status": "lock_and_artifacts_verified",
        "registry_verified": True,
        "target_compatibility": "compatible",
        "lockfile_sha256": LOCK["lockfile_sha256"],
        "verified_artifacts": [{"coordinate": coordinate, "artifact_id": gradle_package["artifact_id"],
                                "sha256": gradle_package["sha256"], "size_bytes": 32,
                                "content_type": "application/octet-stream"}],
        "verified_gradle_artifacts": [{
            "coordinate": coordinate, "version": "1.2.3", "variant": "runtimeElements",
            "filename": "core-1.2.3.jar", "artifact_id": "66666666-6666-4666-8666-666666666666",
            "sha256": "c" * 64, "size_bytes": 128,
        }],
        "install_order": [coordinate],
    }
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        assert client.validate_lock({"lockfile": gradle_lock, "target": TARGET})["verified_gradle_artifacts"] == response["verified_gradle_artifacts"]

    mismatched = {**response, "verified_gradle_artifacts": [{**response["verified_gradle_artifacts"][0], "variant": "apiElements"}]}
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda _: httpx.Response(200, json=mismatched))) as client:
        with pytest.raises(GvprApiError):
            client.validate_lock({"lockfile": gradle_lock, "target": TARGET})

def test_build_client_requires_complete_gradle_variant_materialization():
    coordinate = "maven/xn5zgoltfpbqw24dmmu_core"
    gradle_lock = {
        **LOCK,
        "packages": [{
            **LOCK["packages"][0], "coordinate": coordinate, "version": "1.2.3",
            "version_scheme": "maven", "gradle_variant": "runtimeElements",
            "gradle_artifacts": [
                {"variant": "runtimeElements", "filename": "core-1.2.3.jar", "artifact_id": "66666666-6666-4666-8666-666666666666", "sha256": "c" * 64, "size_bytes": 4},
                {"variant": "runtimeElements", "filename": "core-1.2.3.pom", "artifact_id": "77777777-7777-4777-8777-777777777777", "sha256": "d" * 64, "size_bytes": 2},
            ],
        }],
        "install_order": [coordinate],
    }
    scope = {
        "organization_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
    }
    response = {
        "status": "lock_and_artifacts_verified_and_materialized",
        "registry_verified": True,
        "target_compatibility": "compatible",
        "lockfile_sha256": LOCK["lockfile_sha256"],
        **scope,
        "materializations": [{
            "coordinate": coordinate, "version": "1.2.3", "gradle_variants": ["runtimeElements"],
            "files": 2, "bytes": 6, "workspace_prefix": ".gvpr/packages/core/1.2.3",
        }],
        "lockfile_path": ".gvpr/locks/a.json", "manifest_path": ".gvpr/materializations/a.json",
        "install_order": [coordinate],
    }
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        assert client.materialize_lock({"lockfile": gradle_lock, "target": TARGET, **scope})["materializations"][0]["files"] == 2
    incomplete = {**response, "materializations": [{**response["materializations"][0], "files": 1}]}
    with BuildClient(build_url="https://build.example.test", token_provider=lambda *_: "token",
                     transport=httpx.MockTransport(lambda _: httpx.Response(200, json=incomplete))) as client:
        with pytest.raises(GvprApiError):
            client.materialize_lock({"lockfile": gradle_lock, "target": TARGET, **scope})
