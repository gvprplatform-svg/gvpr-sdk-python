# GVPR Python SDK

Typed synchronous Python clients for the GVPR Project Context API, Execution API and Virtual Filesystem API. Supports Python 3.11+ and uses HTTPX.

## Install

```sh
pip install gvpr-sdk
```

For development:

```sh
pip install -e '.[test]'
pytest
```

## Authentication and security

The application supplies a synchronous token provider. The SDK never stores credentials, refresh tokens, client secrets or signing keys.

The token provider receives the exact service audience and requested scopes. Execution API operations require their execution scope and the delegated session scope used by the stateless façade. VFS operations require workspace read, authorization check and operation-specific VFS/project permissions. Snapshot restore uses the dedicated vfs:snapshot:restore scope.

The SDK validates HTTPS origins (HTTP is allowed only for loopback development), tenant UUIDs, workspace-relative paths, execution argv bounds and ETags. Redirects are not followed, ambient cookies are cleared, and file bytes are checked against the advertised SHA-256 digest. Writes require If-Match or create-only If-None-Match; deletes require an expected version. Mutations are never retried automatically.

## Example

```python
from gvpr_sdk import GvprClient, TenantScope

def token_provider(audience: str, scopes: tuple[str, ...]) -> str:
    return auth_provider.get_delegated_access_token(audience, scopes)

scope = TenantScope(
    organization_id="00000000-0000-4000-8000-000000000001",
    project_id="00000000-0000-4000-8000-000000000002",
    workspace_id="00000000-0000-4000-8000-000000000003",
)

with GvprClient(
    execution_api_url="https://execution-api.example.com",
    virtual_filesystem_url="https://virtual-filesystem.example.com",
    token_provider=token_provider,
) as client:
    files = client.list_files(scope, prefix="src/", limit=200)
    current = client.read_file(scope, "src/main.py")
    client.write_file(scope, "src/main.py", b"print('GVPR')
", expected_version=current.version)
    snapshot = client.create_snapshot(scope)
    client.restore_snapshot(scope, snapshot.id)
```

## Project Context

`ProjectContextClient` uses the dedicated `gavlix-project-context-service` audience with `project:read` for reads and `project:write` for appends. Writes require a non-negative expected revision and caller-provided idempotency request ID. The client validates manifest bounds, URI schemes and sensitive metadata and never retries mutations.

```python
from uuid import uuid4
from gvpr_sdk import ProjectContextClient

with ProjectContextClient(
    project_context_url="https://project-context.example.com",
    token_provider=token_provider,
) as context:
    current = context.get_snapshot(organization_id, project_id)
    next_snapshot = context.put_snapshot(
        organization_id, project_id,
        expected_revision=current["revision"],
        request_id=str(uuid4()),
        manifest={"schema_version": 1, "entries": []},
    )
```

## API coverage

- Execution create, get, attach and cancel through Execution API.
- VFS list/read/write/delete with strong ETag compare-and-swap.
- Snapshot create/list/get/restore.
- Project Context current/historical reads and immutable revision appends.
- Tenant and workspace scoping is mandatory for every operation.

HTTP failures raise GvprApiError with service, status, code and retryability metadata. Transport failures become retryable 503 errors. The SDK uses HTTPX timeouts; applications needing cancellation should bound the calling task or run the synchronous client in a worker thread.

The SDK does not claim that target services are deployed or configured. Applications must configure Authentication Service token exchange, allowed audiences/scopes and production HTTPS service origins.


## Project Context and File Sync

`ProjectContextClient` reads immutable revisioned manifests and appends with optimistic concurrency. `FileSyncClient` creates durable synchronization sessions, inspects ordered operations and conflicts, resumes or cancels sessions, and applies actor-attributed conflict resolutions. Both clients receive the exact service audience and least-privilege scope through the application's `TokenProvider`; neither stores user credentials or retries mutations implicitly.

File Sync upsert content is base64-encoded bytes (including the empty string for a zero-byte file). Deletes require a concrete base remote ETag. Supply a stable request ID for idempotent creation and the current Project Context revision as `base_revision`. Use `GvprApiError` to distinguish authorization, conflict, and retryable dependency failures.


## Source Control Integration

`SourceControlClient` exposes tenant-scoped GitHub, GitLab and Bitbucket connection management, branch/commit listing, branch creation and conditional file commits. Supply a token provider that returns a user-delegated token for audience `gavlix-source-control-integration-service` and the requested `source-control:read` or `source-control:write` scope. Provider credentials are submitted to Source Control Integration for encrypted storage and are never persisted by this SDK. Mutating operations require caller-supplied stable request IDs; the SDK does not automatically retry writes.

```python
from gvpr_sdk import SourceControlClient

with SourceControlClient(
    source_control_url="https://source-control.example.com",
    token_provider=token_provider,
) as source_control:
    connection = source_control.create_connection(
        organization_id, project_id,
        provider="github", owner="acme", repository="app",
        access_token=provider_token, webhook_secret=webhook_secret,
    )
    branches = source_control.list_branches(organization_id, project_id, connection["id"])
```


## Environment Discovery

`EnvironmentDiscoveryClient` submits bounded, client-selected manifest and lockfile bytes for static parsing. The SDK computes SHA-256 digests and base64 encodes file bytes; it never runs package managers or project scripts. Supply a token provider for audience `gavlix-environment-discovery-service` with `environment:discover`, `workspace:read` and `authorization:check` scopes. The client rejects absolute/traversal paths, duplicate paths, credential-bearing files, more than 10 MiB per file, more than 4,096 files, and more than 40 MiB total content.


## Environment Resolution

\`EnvironmentResolutionClient\` creates and retrieves immutable tenant-scoped resolution results from \`gavlix-environment-resolution-service\`. Configure \`resolution_url\` and a token provider for audience \`gavlix-environment-resolution-service\` with \`environment:resolve\`. The SDK validates request IDs, discovery UUIDs, target OS/architecture/execution mode, supported runtimes, npm/GVPR package coordinates and bounded SemVer constraint strings. The service remains authoritative for solving and returns explicit unresolved diagnostics for unsupported ecosystems or incompatible artifacts. A 409 in-progress response preserves its \`Retry-After\` value on \`GvprApiError\`.

\`\`\`python
from uuid import uuid4
from gvpr_sdk import EnvironmentResolutionClient

with EnvironmentResolutionClient(
    resolution_url="https://environment-resolution.example.com",
    token_provider=token_provider,
) as resolver:
    result = resolver.create(
        organization_id, project_id, workspace_id,
        request={
            "request_id": str(uuid4()),
            "discovery_id": discovery_id,
            "target": {"os": "linux", "arch": "amd64"},  # defaults to local-process
        },
    )
\`\`\`

A resolved result is a candidate, not an approved environment. The SDK does not publish Environment Registry revisions or bypass Environment Governance; publication requires a policy-complete manifest submitted through the Registry workflow.


### Environment Registry

Use `EnvironmentRegistryClient.publish_from_resolution` with a workspace-bound `resolution_id` and a policy-complete OCI image/resource/network manifest. The SDK requests both `environment:publish` and `environment:resolve`; the Registry fetches the immutable resolution, derives runtime/package artifact IDs, SHA-256 digests and sizes, then requires Environment Governance approval before activation. The client cannot override source provenance or the resolved dependency graph. `EnvironmentRegistryClient.get` reads an active immutable version with `environment:read`.

## Environment Sync

`EnvironmentSyncClient` creates and inspects durable environment publication sessions using the `gavlix-environment-sync-service` audience. Mutations request `environment:sync`; reads request `environment:sync:read`. The request contains an immutable resolution ID and Registry policy metadata only. Do not send source code, package graphs, credentials or secret values. Registry fetches the immutable resolution and Governance controls activation.

```python
from uuid import uuid4
from gvpr_sdk import EnvironmentSyncClient

with EnvironmentSyncClient(
    environment_sync_url="https://environment-sync.example.com",
    token_provider=token_provider,
) as sync:
    session = sync.create(
        organization_id, project_id, workspace_id,
        {
            "request_id": str(uuid4()),
            "resolution_id": resolution_id,
            "name": "development",
            "version": "1.0.0",
            "policy": {
                "image": "ghcr.io/acme/runtime",
                "image_digest": "sha256:" + "a" * 64,
                "network": {"mode": "disabled"},
                "resources": {"cpu_millis": 1000, "memory_mib": 512, "pids_limit": 128, "timeout_seconds": 300},
                "secret_refs": {},
            },
        },
    )
```

Sessions support read, resume and cooperative cancellation. Cancellation cannot roll back an already activated immutable Registry version. Mutations are never retried automatically.


### File Sync request limits and recovery safety

The Python File Sync client matches the File Sync Service admission contract: 1–4,096 unique NFC-normalized relative paths, concrete bounded delete ETags, lowercase SHA-256 base digests, a 10 MiB per-file and aggregate decoded-payload budget, and a 10 MiB manual conflict replacement ceiling. Request IDs are bounded to 128 UTF-8 bytes and reject control characters. Responses are streamed and capped at 8 MiB before JSON parsing; the configured HTTPX timeout applies while streaming. Mutations are never automatically retried.


## Bounded service request transport

All Python SDK service clients enforce a 16 MiB maximum serialized request body before dispatch. JSON is measured after UTF-8 encoding, binary/text bodies are measured by their actual encoded byte length, and File Sync retains its stricter 10 MiB aggregate decoded payload contract. The new transport regression tests are included in the normal pytest suite. All service-facing adapters use the shared streaming transport: response bytes are counted during iteration, declared Content-Length is checked before reading, and bodies exceeding their per-service ceilings are rejected before JSON decoding. File Sync retains its dedicated 8 MiB streaming path and stricter payload contract.

File Sync upsert operations may include Git `mode` (`100644`, `100755`, or `120000`). Omit it to preserve the existing remote mode on updates and use `100644` for new files. Delete operations cannot specify a mode; Git submodule mode `160000` is not supported.
