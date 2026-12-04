from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

BuildTokenProvider = Callable[[str, tuple[str, ...]], str]
_AUDIENCE = "gavlix-build-service"
_DIGEST = re.compile(r"^[a-f0-9]{64}$")


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("Build Service URL must use HTTPS outside loopback development.")
    if not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Build Service URL must be a configured origin.")
    if parsed.hostname.endswith(".example.invalid") or parsed.hostname == "example.invalid":
        raise ValueError("Build Service URL still points to a placeholder host.")
    return f"{parsed.scheme}://{parsed.netloc}"


def _expected_registry_verification(lock: Mapping[str, Any]) -> tuple[bool, bool]:
    packages = lock.get("packages")
    if not isinstance(packages, list):
        raise TypeError("Lockfile packages must be an array.")
    has_local = any(isinstance(package, Mapping) and package.get("local_source") is not None for package in packages)
    return not has_local, has_local


def _gradle_materializations_match(lock: Mapping[str, Any], materializations: Any) -> bool:
    packages = lock.get("packages", [])
    if not isinstance(materializations, list) or not isinstance(packages, list):
        return False
    resolved_artifacts = lock.get("gradle_resolved_artifacts", []) or []
    has_gradle = bool(resolved_artifacts) or any(
        isinstance(package, Mapping) and package.get("gradle_artifacts")
        for package in packages
    )
    if not has_gradle:
        coordinates = {package.get("coordinate") for package in packages if isinstance(package, Mapping)}
        seen = set()
        for item in materializations:
            if not isinstance(item, Mapping) or not isinstance(item.get("coordinate"), str):
                return False
            coordinate = item["coordinate"]
            if coordinate not in coordinates or coordinate in seen:
                return False
            if not isinstance(item.get("files"), int) or item["files"] < 1 or not isinstance(item.get("bytes"), int) or item["bytes"] < 1:
                return False
            if not isinstance(item.get("workspace_prefix"), str) or not item["workspace_prefix"]:
                return False
            seen.add(coordinate)
        return len(seen) == len(coordinates) == len(materializations)

    expected: dict[str, dict[str, Any]] = {}
    artifact_files: set[str] = set()
    def key_of(coordinate: str, version: str) -> str:
        return coordinate + "|" + version
    for package in packages:
        if not isinstance(package, Mapping):
            return False
        coordinate, version = package.get("coordinate"), package.get("version")
        if not isinstance(coordinate, str) or not isinstance(version, str) or not version:
            return False
        entry = expected.setdefault(key_of(coordinate, version), {"variants": set(), "files": 0, "bytes": 0, "check_files": False, "opaque": False})
        artifacts = package.get("gradle_artifacts") or []
        if artifacts:
            if not isinstance(artifacts, list):
                return False
            entry["check_files"] = True
            for artifact in artifacts:
                if not isinstance(artifact, Mapping):
                    return False
                variant = artifact.get("variant") or package.get("gradle_variant", "")
                filename, size_bytes = artifact.get("filename"), artifact.get("size_bytes")
                if not isinstance(variant, str) or not variant or not isinstance(filename, str) or not filename or not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 1:
                    return False
                file_key = key_of(coordinate, version) + "|" + variant + "|" + filename
                if file_key not in artifact_files:
                    artifact_files.add(file_key)
                    entry["files"] += 1
                    entry["bytes"] += size_bytes
            if package.get("gradle_variant"):
                entry["variants"].add(package["gradle_variant"])
        else:
            entry["opaque"] = True
    for artifact in resolved_artifacts:
        if not isinstance(artifact, Mapping):
            return False
        coordinate, version, variant, filename = (artifact.get("coordinate"), artifact.get("version"), artifact.get("variant"), artifact.get("filename"))
        if not all(isinstance(value, str) and value for value in (coordinate, version, variant, filename)):
            return False
        entry = expected.setdefault(key_of(coordinate, version), {"variants": set(), "files": 0, "bytes": 0, "check_files": True, "opaque": False})
        size_bytes = artifact.get("size_bytes")
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 1:
            return False
        entry["variants"].add(variant)
        file_key = key_of(coordinate, version) + "|" + variant + "|" + filename
        if file_key not in artifact_files:
            artifact_files.add(file_key)
            entry["files"] += 1
            entry["bytes"] += size_bytes
    for entry in expected.values():
        if entry["opaque"]:
            entry["check_files"] = False
    if len(materializations) != len(expected):
        return False
    seen: set[str] = set()
    for item in materializations:
        if not isinstance(item, Mapping):
            return False
        coordinate, version = item.get("coordinate"), item.get("version")
        if not isinstance(coordinate, str) or not isinstance(version, str) or not version:
            return False
        key = key_of(coordinate, version)
        entry = expected.get(key)
        if entry is None or key in seen:
            return False
        seen.add(key)
        variants = item.get("gradle_variants") or []
        if not isinstance(variants, list) or any(not isinstance(value, str) or not value for value in variants) or len(set(variants)) != len(variants) or sorted(variants) != sorted(entry["variants"]):
            return False
        if not isinstance(item.get("files"), int) or item["files"] < 1 or not isinstance(item.get("bytes"), int) or item["bytes"] < 1:
            return False
        if not isinstance(item.get("workspace_prefix"), str) or not item["workspace_prefix"]:
            return False
        if entry["check_files"] and (item["files"] != entry["files"] or item["bytes"] != entry["bytes"]):
            return False
    return len(seen) == len(expected)


def _validate_native_evidence(lock: Mapping[str, Any]) -> None:
    packages = lock.get("packages")
    decisions = lock.get("target_decisions")
    if not isinstance(packages, list) or not isinstance(decisions, list):
        raise TypeError("Lockfile target decisions must cover every resolved package.")
    by_coordinate: dict[str, Mapping[str, Any]] = {}
    for package in packages:
        if not isinstance(package, Mapping) or not isinstance(package.get("coordinate"), str) or package["coordinate"] in by_coordinate:
            raise TypeError("Lockfile package coordinates are invalid or duplicated.")
        by_coordinate[package["coordinate"]] = package
    if len(decisions) != len(by_coordinate):
        raise TypeError("Lockfile target decisions must cover every resolved package.")
    seen_decisions: set[str] = set()
    for decision in decisions:
        if not isinstance(decision, Mapping):
            raise TypeError("Lockfile target compatibility evidence is invalid.")
        coordinate = decision.get("coordinate")
        if (not isinstance(coordinate, str) or coordinate in seen_decisions or coordinate not in by_coordinate
                or decision.get("compatible") is not True or not isinstance(decision.get("checks"), list)
                or not decision["checks"] or not isinstance(decision.get("reasons"), list) or decision["reasons"]):
            raise TypeError("Lockfile target compatibility evidence is invalid.")
        seen_decisions.add(coordinate)
        files = decision.get("selected_native_files", [])
        binaries = decision.get("selected_native_binaries", [])
        if (not isinstance(files, list) or not isinstance(binaries, list) or len(files) != len(binaries)
                or len(set(files)) != len(files)):
            raise TypeError("Selected native paths and binary evidence must have one-to-one cardinality.")
        selected: set[str] = set()
        for binary in binaries:
            if not isinstance(binary, Mapping):
                raise TypeError("Selected native binary evidence is malformed.")
            path = binary.get("path")
            registration = binary.get("registration")
            package_digest = by_coordinate[coordinate].get("sha256")
            if (not isinstance(path, str) or not path or len(path) > 1024 or path.startswith("/")
                    or "\\" in path or "\x00" in path or not path.lower().endswith(".node")
                    or any(part in {"", ".", ".."} for part in path.split("/")) or path in selected
                    or not isinstance(binary.get("sha256"), str) or not _DIGEST.fullmatch(binary["sha256"])
                    or not isinstance(binary.get("artifact_sha256"), str) or not _DIGEST.fullmatch(binary["artifact_sha256"])
                    or binary["artifact_sha256"] != package_digest
                    or registration not in {"node-api", "node-module"}
                    or (registration == "node-module" and not binary.get("node_abi"))):
                raise TypeError("Selected native binary evidence is malformed or not bound to the package artifact digest.")
            selected.add(path)
        if any(not isinstance(path, str) or path not in selected for path in files):
            raise TypeError("Selected native file path has no matching integrity evidence.")


def _validate(value: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(value)
    lock = request.get("lockfile")
    target = request.get("target")
    if hasattr(target, "to_payload"):
        target = target.to_payload()
        request["target"] = target
    if not isinstance(lock, Mapping) or lock.get("schema_version") != "gvpr.lock/v1" or not isinstance(lock.get("lockfile_sha256"), str) or not _DIGEST.fullmatch(lock["lockfile_sha256"]):
        raise TypeError("A complete gvpr.lock/v1 lockfile is required.")
    if not isinstance(lock.get("roots"), list) or not isinstance(lock.get("packages"), list) or not isinstance(lock.get("install_order"), list):
        raise TypeError("Lockfile roots, packages and install_order must be arrays.")
    _validate_native_evidence(lock)
    build_order = lock.get("build_install_order")
    if build_order is not None:
        packages = lock["packages"]
        coordinates = {package.get("coordinate") for package in packages if isinstance(package, Mapping)}
        if not isinstance(build_order, list) or len(build_order) != len(set(build_order)) or any(not isinstance(item, str) or item not in coordinates for item in build_order):
            raise TypeError("Lockfile build_install_order must contain unique resolved package coordinates.")

    if not isinstance(target, Mapping) or target.get("operating_system") not in {"linux", "windows", "darwin"} or target.get("architecture") not in {"amd64", "arm64", "arm", "386"}:
        raise TypeError("Build target OS and architecture are invalid.")
    if target.get("libc") is not None and target["libc"] not in {"none", "glibc", "musl", "msvc", "mingw", "libSystem"}:
        raise TypeError("Build target libc is invalid.")
    if target.get("execution_mode") is not None and target["execution_mode"] not in {"local-process", "cloud-container", "cloud-wasm", "cloud-microvm"}:
        raise TypeError("Build target execution mode is invalid.")
    attributes = target.get("gradle_attributes")
    if attributes is not None and (not isinstance(attributes, Mapping) or len(attributes)>64 or any(
        not isinstance(k,str) or not k or len(k)>256
        or any(ord(ch)<32 or ord(ch)==127 for ch in k)
        or not isinstance(v,str) or not v or len(v)>256
        or any(ord(ch)<32 or ord(ch)==127 for ch in v)
        for k,v in attributes.items()
    )):
        raise TypeError("Gradle target attributes are invalid.")
    capabilities = target.get("gradle_capabilities", [])
    if capabilities is None:
        capabilities = []
    if not isinstance(capabilities, (list, tuple)) or len(capabilities)>128 or any(
        not isinstance(v,str) or not v or len(v)>512
        or any(ord(ch)<32 or ord(ch)==127 for ch in v)
        for v in capabilities
    ) or len(set(capabilities))!=len(capabilities):
        raise TypeError("Gradle target capabilities are invalid.")
    for field,limit,label in (("rust_features",300,"Cargo target feature"),("python_extras",128,"Python extra")):
        values=target.get(field, [])
        if values is None:
            values = []
        if not isinstance(values,(list,tuple)) or len(values)>limit or any(
            not isinstance(v,str) or not v or len(v)>128 or any(ord(ch)<32 or ord(ch)==127 for ch in v)
            for v in values
        ) or len(set(values))!=len(values):
            raise TypeError(f"{label} list is invalid.")
    pep_environment=target.get("pep508_environment", {})
    if pep_environment is None:
        pep_environment = {}
    if not isinstance(pep_environment, Mapping) or len(pep_environment)>32 or any(
        not isinstance(k,str) or not re.fullmatch(r"[a-z_][a-z0-9_]*",k)
        or not isinstance(v,str) or len(v)>256 or any(ord(ch)<32 or ord(ch)==127 for ch in v)
        for k,v in pep_environment.items()
    ):
        raise TypeError("PEP 508 target environment is invalid.")
    for key in ("abi", "runtime", "runtime_version"):
        item = target.get(key)
        if item is not None and (not isinstance(item, str) or len(item) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in item)):
            raise TypeError("Build target metadata is invalid.")
    return request


class BuildClient:
    """Validates a resolved lock against tenant-scoped immutable artifact metadata."""

    def __init__(self, *, build_url: str, token_provider: BuildTokenProvider,
                 timeout: float = 45.0, transport: httpx.BaseTransport | None = None,
                 client: httpx.Client | None = None) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(build_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                              trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> BuildClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def validate_lock(self, request: Mapping[str, Any]) -> dict[str, Any]:
        body = _validate(request)
        token = self._token_provider(_AUDIENCE, ("build:execute", "artifact:inspect", "packages:read"))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Build Service token.")
        try:
            response = self._client.post(self._origin + "/v1/builds/validate-lock", json=body,
                                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                                  "Cache-Control": "no-store"}, timeout=httpx.Timeout(300.0), follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("build", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if len(response.content) > 2 * 1024 * 1024:
            raise GvprApiError("build", 502, "response_too_large", "Build Service response exceeded 2 MiB.")
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Build Service request failed."
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    code = payload.get("error", code) if isinstance(payload.get("error"), str) else code
                    message = payload.get("message", message) if isinstance(payload.get("message"), str) else message
            except ValueError:
                pass
            raise GvprApiError("build", response.status_code, code, message)
        try:
            result = response.json()
        except ValueError as exc:
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned malformed JSON.") from exc
        expected_registry, _ = _expected_registry_verification(body["lockfile"])
        expected_gradle: set[tuple[str, ...]] = set()
        for package in body["lockfile"]["packages"]:
            for artifact in package.get("gradle_artifacts", []) or []:
                if not isinstance(artifact, Mapping):
                    raise TypeError("Gradle lock artifact metadata is invalid.")
                expected_gradle.add((
                    str(package.get("coordinate", "")), str(package.get("version", "")),
                    str(package.get("gradle_variant", "")), str(artifact.get("variant") or package.get("gradle_variant", "")),
                    str(artifact.get("filename", "")), str(artifact.get("artifact_id", "")),
                    str(artifact.get("sha256", "")), str(artifact.get("size_bytes", "")),
                ))
        verified_gradle = result.get("verified_gradle_artifacts") if isinstance(result, dict) else None
        actual_gradle: set[tuple[str, ...]] = set()
        if isinstance(verified_gradle, list):
            for artifact in verified_gradle:
                if not isinstance(artifact, Mapping):
                    raise GvprApiError("build", 502, "invalid_response", "Build Service returned malformed Gradle artifact evidence.")
                actual_gradle.add((
                    str(artifact.get("coordinate", "")), str(artifact.get("version", "")),
                    str(artifact.get("variant", "")), str(artifact.get("variant", "")),
                    str(artifact.get("filename", "")), str(artifact.get("artifact_id", "")),
                    str(artifact.get("sha256", "")), str(artifact.get("size_bytes", "")),
                ))
        if not isinstance(result, dict) or result.get("status") != "lock_and_artifacts_verified" or result.get("registry_verified") is not expected_registry or result.get("target_compatibility") != "compatible" or result.get("lockfile_sha256") != body["lockfile"]["lockfile_sha256"] or not isinstance(result.get("verified_artifacts"), list) or len(result["verified_artifacts"]) != len(body["lockfile"]["packages"]) or not isinstance(verified_gradle, list) or len(verified_gradle) != len(expected_gradle) or actual_gradle != expected_gradle or not isinstance(result.get("install_order"), list) or result["install_order"] != body["lockfile"].get("install_order", []) or result.get("build_install_order", []) != body["lockfile"].get("build_install_order", []):
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned an invalid validation result.")
        return result

    def materialize_lock(self, request: Mapping[str, Any]) -> dict[str, Any]:
        body = _validate(request)
        for key in ("organization_id", "project_id", "workspace_id"):
            try:
                if str(uuid.UUID(body.get(key, ""))) != body.get(key, "").lower():
                    raise ValueError
            except (ValueError, AttributeError, TypeError) as exc:
                raise TypeError("Organization, project and workspace UUIDs are required.") from exc
        token = self._token_provider(_AUDIENCE, ("build:execute", "artifact:inspect", "artifact:read", "packages:read", "vfs:file:read", "vfs:file:write"))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Build Service token.")
        try:
            response = self._client.post(self._origin + "/v1/builds/materialize-lock", json=body,
                                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                                  "Cache-Control": "no-store"}, timeout=httpx.Timeout(900.0), follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("build", 503, "transport_unavailable", str(exc)) from exc
        try:
            result = response.json()
        except ValueError as exc:
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned malformed JSON.") from exc
        if response.status_code < 200 or response.status_code >= 300:
            record = result.get("error", {}) if isinstance(result, dict) else {}
            raise GvprApiError("build", response.status_code, record.get("code", "request_failed") if isinstance(record, dict) else "request_failed",
                               record.get("message", "Build Service request failed.") if isinstance(record, dict) else "Build Service request failed.")
        expected_registry, has_local = _expected_registry_verification(body["lockfile"])
        go_resolution = body["lockfile"].get("go_resolution")
        has_workspace = isinstance(go_resolution, Mapping) and isinstance(go_resolution.get("workspace"), Mapping)
        if not isinstance(result, dict) or result.get("status") != "lock_and_artifacts_verified_and_materialized" or result.get("registry_verified") is not expected_registry or result.get("target_compatibility") != "compatible" or result.get("lockfile_sha256") != body["lockfile"]["lockfile_sha256"] or any(result.get(key) != body[key] for key in ("organization_id", "project_id", "workspace_id")) or not isinstance(result.get("materializations"), list) or not _gradle_materializations_match(body["lockfile"], result["materializations"]) or not isinstance(result.get("lockfile_path"), str) or not isinstance(result.get("manifest_path"), str) or not isinstance(result.get("install_order"), list) or len(result["install_order"]) != len(body["lockfile"]["packages"]) or result.get("build_install_order", []) != body["lockfile"].get("build_install_order", []) or ((has_workspace and (not isinstance(result.get("go_work_file_path"), str) or not isinstance(result.get("go_overlay_path"), str))) or (has_local and not has_workspace and not isinstance(result.get("go_mod_overlay_path"), str))):
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned an incomplete materialization result.")
        return result

    def execute(self, request: Mapping[str, Any]) -> dict[str, Any]:
        body = _validate(request)
        for key in ("organization_id", "project_id", "workspace_id"):
            try:
                if str(uuid.UUID(body.get(key, ""))) != body.get(key, "").lower():
                    raise ValueError
            except (ValueError, AttributeError, TypeError) as exc:
                raise TypeError("Organization, project and workspace UUIDs are required.") from exc
        target = body["target"]
        if target.get("operating_system") != "linux" or target.get("architecture") != "amd64" or target.get("execution_mode") != "cloud-container":
            raise TypeError("Build execution currently supports only linux/amd64 cloud-container targets.")
        argv = body.get("argv")
        expected_registry, has_local = _expected_registry_verification(body["lockfile"])
        go_resolution = body["lockfile"].get("go_resolution")
        has_workspace = isinstance(go_resolution, Mapping) and isinstance(go_resolution.get("workspace"), Mapping)
        max_argv = 125 if has_local or has_workspace else 128
        if (not isinstance(body.get("environment_name"), str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,30}[a-z0-9]", body["environment_name"]) or
            not isinstance(body.get("environment_version"), str) or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", body["environment_version"]) or
            not isinstance(body.get("idempotency_key"), str) or not re.fullmatch(r"[A-Za-z0-9._:-]{16,128}", body["idempotency_key"]) or
            not isinstance(argv, list) or not 1 <= len(argv) <= max_argv or any(not isinstance(arg, str) or not arg or len(arg) > 4096 or "\\x00" in arg for arg in argv) or sum(map(len, argv)) > (64000 if has_local or has_workspace else 65536)):
            raise TypeError("Build execution command or environment metadata is invalid.")
        token = self._token_provider(_AUDIENCE, ("build:execute", "artifact:inspect", "artifact:read", "packages:read", "vfs:file:read", "vfs:file:write", "execution:create", "execution:cancel"))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Build Service token.")
        try:
            response = self._client.post(self._origin + "/v1/builds/execute", json=body,
                                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                                  "Cache-Control": "no-store"}, timeout=httpx.Timeout(900.0), follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("build", 503, "transport_unavailable", str(exc)) from exc
        try:
            result = response.json()
        except ValueError as exc:
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned malformed JSON.") from exc
        if response.status_code < 200 or response.status_code >= 300:
            record = result.get("error", {}) if isinstance(result, dict) else {}
            raise GvprApiError("build", response.status_code, record.get("code", "request_failed") if isinstance(record, dict) else "request_failed",
                               record.get("message", "Build Service request failed.") if isinstance(record, dict) else "Build Service request failed.")
        execution = result.get("execution") if isinstance(result, dict) else None
        try:
            uuid.UUID(execution.get("id", ""))
        except (ValueError, AttributeError, TypeError) as exc:
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned an invalid execution identity.") from exc
        if result.get("status") != "build_execution_queued" or result.get("registry_verified") is not expected_registry or result.get("target_compatibility") != "compatible" or result.get("lockfile_sha256") != body["lockfile"]["lockfile_sha256"] or not isinstance(result.get("lockfile_path"), str) or not isinstance(result.get("manifest_path"), str) or ((has_workspace and (not isinstance(result.get("go_work_file_path"), str) or not isinstance(result.get("go_overlay_path"), str))) or (has_local and not has_workspace and not isinstance(result.get("go_mod_overlay_path"), str))):
            raise GvprApiError("build", 502, "invalid_response", "Build Service returned an incomplete execution result.")
        return result

    def get_execution(self, scope: Mapping[str, str]) -> dict[str, Any]:
        return self._execution_request(scope, "GET", "", ("build:execute", "execution:read"))

    def attach_execution(self, scope: Mapping[str, str]) -> dict[str, Any]:
        return self._execution_request(scope, "POST", "/attach", ("build:execute", "execution:read"))

    def cancel_execution(self, scope: Mapping[str, str]) -> dict[str, Any]:
        return self._execution_request(scope, "DELETE", "", ("build:execute", "execution:cancel"))

    def _execution_request(self, scope: Mapping[str, str], method: str, suffix: str, scopes: tuple[str, ...]) -> dict[str, Any]:
        values = [scope.get(key, "") for key in ("organization_id", "project_id", "workspace_id", "execution_id")]
        try:
            for value in values:
                if str(uuid.UUID(value)) != value.lower():
                    raise ValueError
        except (ValueError, AttributeError, TypeError) as exc:
            raise TypeError("Organization, project, workspace and execution UUIDs are required.") from exc
        token = self._token_provider(_AUDIENCE, scopes)
        path = "/v1/builds/executions/" + "/".join(values) + suffix
        try:
            response = bounded_request(self._client, method, self._origin + path, service="build", max_response_bytes=2 * 1024 * 1024, content=bounded_json_body({}, "build") if method == "POST" else None,
                                            headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                                     "Cache-Control": "no-store", **({"Content-Type": "application/json"} if method == "POST" else {})}, timeout=httpx.Timeout(30.0),
                                            follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("build", 503, "transport_unavailable", str(exc)) from exc
        try:
            result = response.json()
        except ValueError as exc:
            raise GvprApiError("build", 502, "invalid_response", "Execution API returned malformed JSON.") from exc
        if response.status_code < 200 or response.status_code >= 300:
            record = result.get("error", {}) if isinstance(result, dict) else {}
            raise GvprApiError("build", response.status_code, record.get("code", "execution_failed") if isinstance(record, dict) else "execution_failed",
                               record.get("message", "Execution request failed.") if isinstance(record, dict) else "Execution request failed.")
        if not isinstance(result, dict):
            raise GvprApiError("build", 502, "invalid_response", "Execution API returned an invalid response.")
        return result
