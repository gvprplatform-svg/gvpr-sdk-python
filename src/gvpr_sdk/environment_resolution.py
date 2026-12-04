from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypedDict
from urllib.parse import quote

import httpx

from .errors import GvprApiError
from .transport import bounded_json_body, bounded_request

EnvironmentResolutionTokenProvider = Callable[[str, Sequence[str]], str]
_AUDIENCE = "gavlix-environment-resolution-service"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_RANGE = re.compile(r"^[0-9A-Za-z.*+<>=~^|,\s-]{1,128}$")
_PEP440_RANGE = re.compile(r"^(?:\*|(?:===|~=|==|!=|>=|<=|>|<)\s*[v0-9][A-Za-z0-9.!+_-]*(?:\s*,\s*(?:===|~=|==|!=|>=|<=|>|<)\s*[v0-9][A-Za-z0-9.!+_-]*)*)$")
_RUNTIMES = {"python", "node", "go", "rust", "java", "ruby", "php", "dotnet", "deno", "bun"}
_MODES = {"local-process", "cloud-container", "cloud-wasm", "cloud-microvm"}
_SCOPES = {"compile", "runtime", "provided", "test", "system", "build", "development", "optional", "peer"}
class GoReplacementDecision(TypedDict, total=False):
    old_path: str
    old_version: str
    new_path: str
    new_version: str
    source_file: str
    applied: bool
    selected_version: str
    resolved_coordinate: str
    resolved_version: str
    local_provenance_id: str


class GoExclusionDecision(TypedDict, total=False):
    path: str
    version: str
    source_file: str
    applied: bool
    selected_version: str


class GoWorkspaceMainModule(TypedDict, total=False):
    module_root: str
    module_path: str
    go_version: str
    go_mod_sha256: str
    requirements: list[dict[str, Any]]


class GoWorkspaceProvenance(TypedDict, total=False):
    organization_id: str
    project_id: str
    workspace_id: str
    snapshot_id: str
    workspace_file: str
    workspace_sha256: str
    go_version: str
    toolchain: str
    main_modules: list[GoWorkspaceMainModule]


class GoResolutionMetadata(TypedDict, total=False):
    replacements: list[GoReplacementDecision]
    exclusions: list[GoExclusionDecision]
    workspace: GoWorkspaceProvenance
    main_module_go_version: str


class LocalSourceProvenance(TypedDict):
    provenance_id: str
    organization_id: str
    project_id: str
    workspace_id: str
    snapshot_id: str
    module_path: str
    module_root: str
    source_file: str
    source_sha256: str
    go_mod_sha256: str
    tree_sha256: str
    archive_sha256: str


class NativeBinarySelection(TypedDict, total=False):
    path: str
    sha256: str
    artifact_sha256: str
    registration: str
    node_abi: str
    node_api: str
    os: str
    architecture: str
    libc: str


class PackageTargetDecision(TypedDict, total=False):
    coordinate: str
    compatible: bool
    checks: list[str]
    reasons: list[str]
    selected_native_files: list[str]
    selected_native_binaries: list[NativeBinarySelection]


class PackageSelection(TypedDict, total=False):
    ecosystem: str
    name: str
    source_name: str
    version: str
    source_version: str
    version_scheme: str
    gradle_variant: str
    gradle_artifacts: list[GradleLockArtifact]
    artifact_ref: str
    scope: str
    integrity: str
    source_integrity: str
    source_go_mod_integrity: str
    size_bytes: int
    dependencies: list[str]
    build_dependencies: list[str]
    dependency_edges: list[dict[str, Any]]
    build_dependency_edges: list[dict[str, Any]]
    group_id: str
    artifact_id: str
    classifier: str
    local_source: LocalSourceProvenance


class GradleLockArtifact(TypedDict, total=False):
    variant: str
    filename: str
    artifact_id: str
    sha256: str
    size_bytes: int


class PackageLockPackage(TypedDict, total=False):
    coordinate: str
    source_coordinate: str
    source_version: str
    package_id: str
    version_id: str
    version: str
    version_scheme: str
    gradle_variant: str
    gradle_artifacts: list[GradleLockArtifact]
    artifact_id: str
    sha256: str
    source_integrity: str
    source_go_mod_integrity: str
    size_bytes: int
    dependencies: list[dict[str, Any]]
    local_source: LocalSourceProvenance


class GradleVersionConstraint(TypedDict, total=False):
    required: str
    preferred: str
    strict: str
    rejected: list[str]
    reject_all: bool


class GradleDependencyConstraint(TypedDict, total=False):
    group: str
    name: str
    configuration: str
    version_constraint: GradleVersionConstraint


class GradleDependencySubstitution(TypedDict, total=False):
    configuration: str
    from_group: str
    from_name: str
    from_build_path: str
    from_project_path: str
    to_group: str
    to_name: str
    to_version: str
    to_build_path: str
    to_project_path: str


class GradleModelDependency(TypedDict, total=False):
    kind: str
    configuration: str
    group: str
    name: str
    version: str
    target_build_path: str
    target_project: str
    version_constraint: GradleVersionConstraint
    platform: bool
    enforced_platform: bool
    changing: bool
    transitive: bool


class GradleCapability(TypedDict, total=False):
    group: str
    name: str
    version: str


class GradleResolvedDependency(TypedDict, total=False):
    configuration: str
    requested: str
    selected_kind: str
    group: str
    name: str
    version: str
    build_path: str
    project_path: str
    selection_reason: str
    variant_name: str
    is_constraint: bool
    requested_attributes: dict[str, str]
    variant_attributes: dict[str, str]
    capabilities: list[GradleCapability]


class GradleModelArtifact(TypedDict, total=False):
    configuration: str
    group: str
    name: str
    version: str
    build_path: str
    project_path: str
    file_name: str
    size: int
    sha256: str
    provenance: str
    variant_name: str
    variant_attributes: dict[str, str]
    capabilities: list[GradleCapability]


class GradleModelProject(TypedDict, total=False):
    build_path: str
    path: str
    directory: str
    group: str
    name: str
    version: str
    dependencies: list[GradleModelDependency]
    resolved_dependencies: list[GradleResolvedDependency]
    artifacts: list[GradleModelArtifact]
    constraints: list[GradleDependencyConstraint]
    substitutions: list[GradleDependencySubstitution]


class GradleIncludedBuild(TypedDict, total=False):
    build_path: str
    root_dir: str


class GradleModelDiagnostic(TypedDict, total=False):
    code: str
    severity: str
    path: str
    message: str


class GradleAppliedPlugin(TypedDict, total=False):
    build_path: str
    project: str
    id: str
    version: str
    origin: str


class GradlePluginRequest(TypedDict, total=False):
    id: str
    requested_version: str
    target_version: str
    target_group: str
    target_name: str
    target_build_path: str
    target_project_path: str
    target_library_name: str
    target_variant: str


class GradlePluginManagement(TypedDict, total=False):
    build_path: str
    repositories: list[dict[str, str]]
    included_plugin_builds: list[str]
    resolution_strategy_configured: bool
    plugin_requests: list[GradlePluginRequest]


class GradleCatalogVersion(TypedDict, total=False):
    alias: str
    required: str
    preferred: str
    strict: str
    rejected: list[str]
    reject_all: bool


class GradleCatalogLibrary(GradleCatalogVersion, total=False):
    group: str
    name: str


class GradleCatalogBundle(TypedDict, total=False):
    alias: str
    libraries: list[str]


class GradleCatalogPlugin(TypedDict, total=False):
    alias: str
    id: str
    version: str
    version_constraint: GradleVersionConstraint


class GradleVersionCatalog(TypedDict, total=False):
    build_path: str
    name: str
    versions: list[GradleCatalogVersion]
    libraries: list[GradleCatalogLibrary]
    bundles: list[GradleCatalogBundle]
    plugins: list[GradleCatalogPlugin]


class GradleResolvedArtifact(TypedDict, total=False):
    build_path: str
    project_path: str
    configuration: str
    coordinate: str
    group: str
    name: str
    version: str
    variant: str
    filename: str
    package_id: str
    version_id: str
    artifact_id: str
    sha256: str
    size_bytes: int
    variant_attributes: dict[str, str]
    capabilities: list[GradleCapability]


class GradleModel(TypedDict, total=False):
    schema_version: str
    request_id: str
    evaluation_id: str
    organization_id: str
    project_id: str
    workspace_id: str
    snapshot_id: str
    gradle_version: str
    java_version: str
    status: str
    projects: list[GradleModelProject]
    included_builds: list[GradleIncludedBuild]
    plugins: list[GradleAppliedPlugin]
    version_catalogs: list[GradleVersionCatalog]
    plugin_management: list[GradlePluginManagement]
    diagnostics: list[GradleModelDiagnostic]


class PackageLockfile(TypedDict, total=False):
    schema_version: str
    lockfile_sha256: str
    roots: list[dict[str, Any]]
    packages: list[PackageLockPackage]
    install_order: list[str]
    build_install_order: list[str]
    go_resolution: GoResolutionMetadata
    target: dict[str, Any]
    target_decisions: list[PackageTargetDecision]
    gradle_model: GradleModel
    gradle_resolved_artifacts: list[GradleResolvedArtifact]


class EnvironmentResolutionResult(TypedDict, total=False):
    schema_version: str
    id: str
    status: str
    packages: list[PackageSelection]
    go_resolution: GoResolutionMetadata
    package_lock: PackageLockfile
    gradle_model: GradleModel
    target: dict[str, Any]
    runtime_selections: list[dict[str, Any]]
    build_install_order: list[str]
    target_decisions: list[PackageTargetDecision]



def _origin(value: str) -> str:
    try:
        url = httpx.URL(value)
    except Exception as exc:
        raise ValueError("Environment Resolution URL must be a valid origin.") from exc
    loopback = url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("Environment Resolution URL must use HTTPS outside loopback development.")
    if url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Environment Resolution URL must be an origin without credentials, path, query or fragment.")
    if url.host.endswith(".example.invalid") or url.host == "example.invalid":
        raise ValueError("Environment Resolution URL still points to a placeholder host.")
    return str(url).rstrip("/")


def _scope_path(org: str, project: str, workspace: str) -> str:
    if not all(_UUID.fullmatch(value) for value in (org, project, workspace)):
        raise TypeError("Organization, project and workspace IDs must be UUIDs.")
    return f"/v1/organizations/{org}/projects/{project}/workspaces/{workspace}/environment-resolutions"


def _valid_package(ecosystem: str, name: str) -> bool:
    if ecosystem == "gvpr":
        return bool(re.fullmatch(r"(?!npm(?:-|/))[a-z0-9][a-z0-9._-]{0,127}/[a-z0-9][a-z0-9._-]{0,127}", name))
    if ecosystem == "npm":
        return bool(re.fullmatch(r"(?:@[a-z0-9][a-z0-9._-]{0,127}/)?[a-z0-9][a-z0-9._-]{0,127}", name))
    if ecosystem == "pypi" or ecosystem in {"cargo", "pub", "swift"}:
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name))
    if ecosystem == "composer":
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name))
    if ecosystem == "go":
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~/-]{0,511}", name))
    if ecosystem == "maven":
        return bool(re.fullmatch(r"[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?", name))
    if ecosystem in {"rubygems", "nuget"}:
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name))
    return False


def _validate_request(value: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(value)
    if not isinstance(request.get("request_id"), str) or not _REQUEST_ID.fullmatch(request["request_id"]):
        raise TypeError("Resolution request ID is invalid.")
    if not isinstance(request.get("discovery_id"), str) or not _UUID.fullmatch(request["discovery_id"]):
        raise TypeError("Discovery ID must be a UUID.")
    target = request.get("target")
    if not isinstance(target, Mapping) or target.get("os") not in {"linux", "windows", "darwin"} or target.get("arch") not in {"amd64", "arm64", "arm", "386"}:
        raise TypeError("Resolution target OS or architecture is invalid.")
    if target.get("execution_mode") is not None and target["execution_mode"] not in _MODES:
        raise TypeError("Resolution execution mode is invalid.")
    if "libc" in target and target["libc"] not in {"none", "glibc", "musl", "msvc", "mingw", "libSystem"}:
        raise TypeError("Resolution target C runtime is invalid.")
    libc = target.get("libc")
    if (libc in {"glibc", "musl"} and target["os"] != "linux") or (libc in {"msvc", "mingw"} and target["os"] != "windows") or (libc == "libSystem" and target["os"] != "darwin"):
        raise TypeError("Resolution target C runtime does not match its operating system.")
    mode = target.get("execution_mode") or "local-process"
    if target.get("libc") == "none" and mode != "local-process":
        raise TypeError("A container target requires an explicit platform C runtime.")
    if mode in {"cloud-container", "cloud-microvm"}:
        valid_libcs = {"linux": {"glibc", "musl"}, "windows": {"msvc", "mingw"}, "darwin": {"libSystem"}}[target["os"]]
        if target.get("libc") not in valid_libcs:
            raise TypeError("Container target C runtime does not match its operating system.")
    if target.get("abi") is not None and (not isinstance(target["abi"], str) or len(target["abi"]) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in target["abi"])):
        raise TypeError("Resolution target ABI is invalid.")
    for field, limit in (("rust_target", 128),):
        item = target.get(field)
        if item is not None and (not isinstance(item, str) or len(item) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in item)):
            raise TypeError("Resolution target metadata is invalid.")
    for field, limit in (("rust_features", 300), ("rust_target_features", 128), ("python_extras", 128)):
        items = target.get(field, [])
        if not isinstance(items, list) or len(items) > limit or len(items) != len(set(items)) or any(not isinstance(item, str) or not item or len(item) > 128 for item in items):
            raise TypeError("Resolution target feature or extra list is invalid.")
    for field, limit in (("runtimes", 16), ("runtime_abis", 16), ("pep508_environment", 32)):
        values = target.get(field, {})
        if not isinstance(values, Mapping) or len(values) > limit or any(not isinstance(key, str) or not key or len(key) > 32 or not isinstance(value, str) or len(value) > 256 for key, value in values.items()):
            raise TypeError("Resolution target environment map is invalid.")
    gradle_attributes = target.get("gradle_attributes", {})
    if not isinstance(gradle_attributes, Mapping) or len(gradle_attributes) > 64 or any(
        not isinstance(key, str) or not key or len(key) > 256
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in key)
        or not isinstance(value, str) or not value or len(value) > 256
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        for key, value in gradle_attributes.items()
    ):
        raise TypeError("Resolution Gradle attribute map is invalid.")
    gradle_capabilities = target.get("gradle_capabilities", [])
    if not isinstance(gradle_capabilities, list) or len(gradle_capabilities) > 128 or any(
        not isinstance(item, str) or not item or len(item) > 512
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in item)
        for item in gradle_capabilities
    ) or len(set(gradle_capabilities)) != len(gradle_capabilities):
        raise TypeError("Resolution Gradle capability list is invalid.")
    tags = target.get("python_supported_tags", [])
    if not isinstance(tags, list) or len(tags) > 4096 or len(tags) != len(set(tags)) or any(not isinstance(tag, str) or len(tag) > 128 or not re.fullmatch(r"[A-Za-z0-9._]+-[A-Za-z0-9._]+-[A-Za-z0-9._]+", tag) for tag in tags):
        raise TypeError("Resolution Python wheel tag order is invalid.")
    runtimes = request.get("runtime_overrides", [])
    packages = request.get("package_overrides", [])
    if not isinstance(runtimes, list) or len(runtimes) > 16:
        raise TypeError("At most 16 runtime overrides are allowed.")
    if not isinstance(packages, list) or len(packages) > 512:
        raise TypeError("At most 512 package overrides are allowed.")
    for item in runtimes:
        if not isinstance(item, Mapping) or item.get("name") not in _RUNTIMES or not isinstance(item.get("constraint"), str) or not _RANGE.fullmatch(item["constraint"]):
            raise TypeError("Runtime override must use a supported runtime and SemVer constraint.")
    for item in packages:
        ecosystem = item.get("ecosystem") if isinstance(item, Mapping) else None
        constraint = item.get("constraint") if isinstance(item, Mapping) else None
        native = ecosystem in {"composer", "maven", "rubygems", "nuget"}
        valid_constraint = isinstance(constraint, str) and (bool(re.fullmatch(r"(?:=|>=)v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", constraint)) if ecosystem == "go" else bool(re.fullmatch(r"[^\x00-\x1f\x7f]{1,128}", constraint)) if native else bool(_PEP440_RANGE.fullmatch(constraint)) if ecosystem == "pypi" else bool(_RANGE.fullmatch(constraint)))
        if not isinstance(item, Mapping) or ecosystem not in {"gvpr", "npm", "pypi", "cargo", "pub", "swift", "composer", "go", "maven", "rubygems", "nuget"} or not isinstance(item.get("name"), str) or not _valid_package(ecosystem, item["name"]) or not valid_constraint or (item.get("scope") is not None and item["scope"] not in _SCOPES):
            raise TypeError("Package override must use a supported ecosystem coordinate and native version constraint syntax.")
    return request


class EnvironmentResolutionClient:
    """Tenant-scoped immutable environment solver client; never publishes or approves environments."""

    def __init__(self, *, resolution_url: str, token_provider: EnvironmentResolutionTokenProvider,
                 timeout: float = 900.0, transport: httpx.BaseTransport | None = None,
                 client: httpx.Client | None = None) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        self._origin = _origin(resolution_url)
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                              trust_env=False, transport=transport)
        self._client.cookies.clear()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EnvironmentResolutionClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        token = self._token_provider(_AUDIENCE, ("environment:resolve",))
        if not isinstance(token, str) or not token or token.strip() != token:
            raise TypeError("Token provider returned an invalid Environment Resolution token.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Cache-Control": "no-store"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = bounded_request(self._client, method, self._origin + path, service="environment-resolution", max_response_bytes=2 * 1024 * 1024, content=bounded_json_body(body, "environment-resolution") if body is not None else None, headers=headers,
                                            follow_redirects=False)
        except httpx.HTTPError as exc:
            raise GvprApiError("environment-resolution", 503, "transport_unavailable", str(exc)) from exc
        self._client.cookies.clear()
        if len(response.content) > 2 * 1024 * 1024:
            raise GvprApiError("environment-resolution", 502, "response_too_large", "Environment Resolution response exceeded 2 MiB.")
        if response.status_code < 200 or response.status_code >= 300:
            code, message = "request_failed", response.text[:2048] or "Environment Resolution request failed."
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    if isinstance(payload.get("error"), str):
                        code = payload["error"]
                    if isinstance(payload.get("message"), str):
                        message = payload["message"]
            except ValueError:
                pass
            retry_after = response.headers.get("Retry-After")
            retry_seconds = int(retry_after) if retry_after and retry_after.isdigit() else None
            raise GvprApiError("environment-resolution", response.status_code, code, message, retry_seconds)
        try:
            value = response.json()
        except ValueError as exc:
            raise GvprApiError("environment-resolution", 502, "invalid_response", "Malformed Environment Resolution response.") from exc
        if not isinstance(value, dict) or value.get("schema_version") != "gvpr.environment-resolution/v1":
            raise GvprApiError("environment-resolution", 502, "invalid_response", "Invalid Environment Resolution response.")
        return value

    def create(self, organization_id: str, project_id: str, workspace_id: str,
               request: Mapping[str, Any]) -> EnvironmentResolutionResult:
        body = _validate_request(request)
        return self._request("POST", _scope_path(organization_id, project_id, workspace_id), body)

    def get(self, organization_id: str, project_id: str, workspace_id: str, resolution_id: str) -> EnvironmentResolutionResult:
        if not isinstance(resolution_id, str) or not _UUID.fullmatch(resolution_id):
            raise TypeError("Resolution ID must be a UUID.")
        return self._request("GET", _scope_path(organization_id, project_id, workspace_id) + "/" + quote(resolution_id, safe=""))
