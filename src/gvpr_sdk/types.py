from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Literal

@dataclass(frozen=True, slots=True)
class TenantScope:
    organization_id: str
    project_id: str
    workspace_id: str

@dataclass(frozen=True, slots=True)
class FileEntry:
    path: str
    size: int
    sha256: str
    version: int
    updated_at: str

@dataclass(frozen=True, slots=True)
class FileList:
    items: tuple[FileEntry, ...]
    limit: int

@dataclass(frozen=True, slots=True)
class ReadFileResult(FileEntry):
    content: bytes
    etag: str

@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    id: str
    created_at: str
    file_count: int
    total_bytes: int
    created_by: str

@dataclass(frozen=True, slots=True)
class SnapshotList:
    items: tuple[WorkspaceSnapshot, ...]
    limit: int

@dataclass(frozen=True, slots=True)
class SnapshotDetail:
    snapshot: WorkspaceSnapshot
    items: tuple[FileEntry, ...]

@dataclass(frozen=True, slots=True)
class SnapshotRestoreResult:
    restored: bool
    snapshot: WorkspaceSnapshot

@dataclass(frozen=True, slots=True)
class ExecutionAttachResponse:
    allowed: bool

@dataclass(frozen=True, slots=True)
class CancelResult:
    accepted: bool
    status: str | None = None

JSON = dict[str, Any]

@dataclass(frozen=True, slots=True)
class BuildTarget:
    """Typed execution target, including Gradle variant selectors."""
    operating_system: str
    architecture: str
    execution_mode: str
    libc: str | None = None
    abi: str | None = None
    runtimes: dict[str, str] | None = None
    runtime_abis: dict[str, str] | None = None
    python_supported_tags: tuple[str, ...] = ()
    rust_target: str | None = None
    rust_target_features: tuple[str, ...] = ()
    rust_features: tuple[str, ...] = ()
    python_extras: tuple[str, ...] = ()
    pep508_environment: dict[str, str] | None = None
    gradle_attributes: dict[str, str] | None = None
    gradle_capabilities: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        value: dict[str, Any] = {"operating_system": self.operating_system, "architecture": self.architecture, "execution_mode": self.execution_mode}
        for key in ("libc", "abi", "runtimes", "runtime_abis", "rust_target", "pep508_environment", "gradle_attributes"):
            item = getattr(self, key)
            if item is not None:
                value[key] = item
        for key in ("python_supported_tags", "rust_target_features", "rust_features", "python_extras", "gradle_capabilities"):
            item = getattr(self, key)
            if item:
                value[key] = list(item)
        return value

PackageVersionScheme = Literal["semver", "pep440", "gomod", "pub", "maven"]

@dataclass(frozen=True, slots=True)
class NativeBinarySelection:
    path: str
    sha256: str
    artifact_sha256: str
    registration: Literal["node-api", "node-module"]
    node_abi: str | None = None
    node_api: str | None = None

@dataclass(frozen=True, slots=True)
class BuildLockPackage:
    coordinate: str
    version: str
    version_scheme: PackageVersionScheme
    artifact_id: str
    sha256: str
    size_bytes: int
    dependencies: tuple[BuildLockDependency, ...] = ()
    build_dependencies: tuple[BuildLockDependency, ...] = ()
    source_coordinate: str | None = None
    source_version: str | None = None
    package_id: str | None = None
    version_id: str | None = None
    source_integrity: str | None = None
    source_go_mod_integrity: str | None = None
    local_source: BuildLockLocalSource | None = None

@dataclass(frozen=True, slots=True)
class BuildTargetDecision:
    coordinate: str
    compatible: bool
    checks: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    selected_native_files: tuple[str, ...] = ()
    selected_native_binaries: tuple[NativeBinarySelection, ...] = ()

@dataclass(frozen=True, slots=True)
class BuildLock:
    schema_version: Literal["gvpr.lock/v1"]
    lockfile_sha256: str
    roots: tuple[dict[str, Any], ...]
    packages: tuple[BuildLockPackage, ...]
    install_order: tuple[str, ...]
    target_decisions: tuple[BuildTargetDecision, ...] = ()
    build_install_order: tuple[str, ...] = ()
    target: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        from dataclasses import asdict
        return asdict(self)

@dataclass(frozen=True, slots=True)
class BuildLockDependency:
    coordinate: str
    constraint: str
    extras: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    kind: Literal["normal", "build"] | None = None
    default_features: bool | None = None
    scope: Literal["compile", "runtime", "provided"] | None = None
    classifier: str | None = None
    group_id: str | None = None
    artifact_id: str | None = None
    exclusions: tuple[dict[str, str], ...] = ()
    preferred_version: str | None = None
    rejected_versions: tuple[str, ...] = ()

@dataclass(frozen=True, slots=True)
class BuildLockLocalSource:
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
