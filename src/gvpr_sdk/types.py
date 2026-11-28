from __future__ import annotations
from dataclasses import dataclass
from typing import Any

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
