# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for endpoint helper functions."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.api.common import SecretRef
from nhx.common.auth import AuthClient, Principal
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.auth.token_claims import TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind
from nhx.common.auth.workload_tokens import resolve_workload_access_token
from nhx.common.config import AuthConfig
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.common.observability import MARK_INTERNAL_REQUEST_HEADERS
from nhx.common.secrets.exceptions import SecretAccessDeniedError, SecretNotFoundError
from nhx.core.files.api.endpoint_helpers import (
    CacheContext,
    get_cache_status_for_files,
    get_download_file_info,
    get_file_info,
    list_storage_files,
    resolve_storage_secrets,
    resolve_storage_secrets_for_user,
    stream_file_download,
)
from nhx.core.files.app.backends.base import FileInfo
from nhx.core.files.app.backends.huggingface import HuggingfaceStorageConfig
from nhx.core.files.app.backends.local import LocalStorageConfig
from nhx.core.files.app.backends.ngc import NGCStorageConfig
from nhx.core.files.app.cache import CacheStatus
from nhx.core.files.exceptions import NotFoundError, StorageAccessError, StorageServerFault


async def test_cache_status_lookups_have_bounded_concurrency():
    """Cold listings bound requests without losing each file's status association."""
    source = AsyncMock()
    active = maximum = 0

    async def key(path=None):
        """Yield to other workers and record peak lookup concurrency."""
        nonlocal active, maximum
        if path is None:
            return "cache/test"
        active += 1
        maximum = max(maximum, active)
        await anyio.sleep(0)
        active -= 1
        if path == "gone":
            raise NotFoundError("Deleted during listing")
        return f"cache/test/{path}"

    source.get_cache_path_key.side_effect = key
    cache = AsyncMock()
    cache.list_files.return_value = [FileInfo(path="cache/test/0", size=1)]
    locks = AsyncMock()
    locks.get_active_locks.return_value = {"cache/test/1"}
    files = [FileInfo(path=str(i), size=1) for i in range(25)] + [FileInfo(path="gone", size=1)]
    result = await get_cache_status_for_files(files, source, cache, locks)
    assert 1 < maximum <= 8
    assert result == {
        str(i): CacheStatus.CACHED if i == 0 else CacheStatus.CACHING if i == 1 else CacheStatus.NOT_CACHED
        for i in range(25)
    }


@pytest.mark.parametrize("file_count", [1, 9])
async def test_cache_status_lookup_error_preserves_identity_and_cancels_siblings(file_count):
    """Propagate the original error after cancelling and joining in-flight workers."""
    error = StorageAccessError("Denied")
    started, cancelled = [], []
    ready = anyio.Event()

    async def key(path=None):
        if path is None:
            return "cache/test"
        started.append(path)
        if len(started) == min(file_count, 8):
            ready.set()
        if path == str(min(2, file_count - 1)):
            await ready.wait()
            raise error
        try:
            await anyio.sleep_forever()
        finally:
            cancelled.append(path)

    source = AsyncMock()
    source.get_cache_path_key.side_effect = key
    files = [FileInfo(path=str(i), size=1) for i in range(file_count)]
    with anyio.fail_after(5), pytest.raises(StorageAccessError) as raised:
        await get_cache_status_for_files(files, source, AsyncMock(), AsyncMock())
    assert raised.value is error
    assert len(cancelled) == min(file_count, 8) - 1


@pytest.fixture
def mock_secrets():
    """Mock Secrets client; tests drive ``access_secret`` and its ``.data()`` result."""
    secrets = MagicMock()
    secrets.access_secret = AsyncMock()
    return secrets


def _access_result(value: str) -> MagicMock:
    """Build an object mimicking ``NemoResponse`` — ``.data().value``."""
    resp = MagicMock()
    resp.data.return_value = MagicMock(value=value)
    return resp


async def test_resolve_hf_storage_with_token(mock_secrets):
    """Test resolving secrets for HuggingFace storage with token_secret."""
    mock_secrets.access_secret.return_value = _access_result("hf_token_value")

    config = HuggingfaceStorageConfig(
        repo_id="org/repo",
        token_secret=SecretRef(root="my-hf-token"),
    )

    secrets = await resolve_storage_secrets(config, "my-workspace", mock_secrets)

    assert secrets == {"token": "hf_token_value"}
    mock_secrets.access_secret.assert_called_once_with(name="my-hf-token", workspace="my-workspace")


async def test_resolve_hf_storage_without_token(mock_secrets):
    """Test resolving secrets for HuggingFace storage without token (public repo)."""
    config = HuggingfaceStorageConfig(repo_id="public-org/public-repo")

    secrets = await resolve_storage_secrets(config, "default", mock_secrets)

    assert secrets == {}
    mock_secrets.access_secret.assert_not_called()


async def test_resolve_local_storage(mock_secrets):
    """Test resolving secrets for local storage (no secrets needed)."""
    config = LocalStorageConfig(path="/data/filesets/my-fileset")

    secrets = await resolve_storage_secrets(config, "default", mock_secrets)

    assert secrets == {}
    mock_secrets.access_secret.assert_not_called()


async def test_resolve_ngc_storage(mock_secrets):
    """Test resolving secrets for NGC storage with qualified secret ref (workspace/name)."""
    mock_secrets.access_secret.return_value = _access_result("ngc_api_key_value")

    # Use qualified format: shared-workspace/shared-ngc-key
    config = NGCStorageConfig(
        org="nvidia",
        team="my-team",
        target="my-model",
        api_key_secret=SecretRef(root="shared-workspace/shared-ngc-key"),
    )

    secrets = await resolve_storage_secrets(config, "prod-workspace", mock_secrets)

    assert secrets == {"api_key": "ngc_api_key_value"}
    # Should use workspace from the qualified ref, not the default
    mock_secrets.access_secret.assert_called_once_with(name="shared-ngc-key", workspace="shared-workspace")


async def test_resolve_storage_secrets_propagates_not_found(mock_secrets):
    """A 404 from the secrets service is mapped to SecretNotFoundError."""
    mock_secrets.access_secret.side_effect = ClientNotFoundError(MagicMock(status_code=404))

    config = HuggingfaceStorageConfig(
        repo_id="org/repo",
        token_secret=SecretRef(root="nonexistent-secret"),
    )

    with pytest.raises(SecretNotFoundError):
        await resolve_storage_secrets(config, "default", mock_secrets)


async def test_resolve_storage_secrets_for_user_delegates_effective_principal_claims():
    config = HuggingfaceStorageConfig(
        repo_id="org/repo",
        token_secret=SecretRef(root="my-hf-token"),
    )
    auth_client = AuthClient(
        config=AuthConfig(),
        principal=Principal(
            id="service:jobs",
            groups=["system:serviceaccounts"],
            on_behalf_of="creator@example.com",
            on_behalf_of_account_id="account-creator",
            on_behalf_of_email="creator@example.com",
            on_behalf_of_groups=["workspace-editors", "ml-team"],
            on_behalf_of_authz_aliases=["legacy-creator", "creator@example.com"],
        ),
    )
    captured_headers: dict[str, str] = {}
    access_secret = AsyncMock(return_value=_access_result("hf_token_value"))

    def capture_delegated_client(delegated: AsyncNemoClient) -> MagicMock:
        captured_headers.update(delegated.default_headers)
        secrets = MagicMock()
        secrets.access_secret = access_secret
        return secrets

    async with AsyncNemoClient(
        base_url="http://testserver",
        default_headers={
            "X-NHX-Principal-Id": "service:jobs",
            "X-NHX-Principal-Groups": "system:serviceaccounts",
            "X-NHX-Principal-Email": "jobs@example.com",
        },
    ) as client:
        with patch.object(AsyncSecretsClient, "from_client", side_effect=capture_delegated_client):
            secrets = await resolve_storage_secrets_for_user(config, "my-workspace", client, auth_client)

    assert secrets == {"token": "hf_token_value"}
    for header, value in MARK_INTERNAL_REQUEST_HEADERS.items():
        assert captured_headers[header] == value
    assert captured_headers["X-NHX-Principal-Id"] == "service:files"
    assert captured_headers["X-NHX-Actor-Aliases"] == "service:files"
    assert captured_headers["X-NHX-Principal-On-Behalf-Of"] == "creator@example.com"
    assert captured_headers["X-NHX-Subject-Account-Id"] == "account-creator"
    assert captured_headers["X-NHX-Subject-Aliases"] == "legacy-creator,creator@example.com"
    assert captured_headers["X-NHX-Principal-On-Behalf-Of-Email"] == "creator@example.com"
    assert captured_headers["X-NHX-Principal-On-Behalf-Of-Groups"] == "workspace-editors,ml-team"
    # Caller-only claims inherited from the request-scoped client are cleared, not forwarded.
    assert captured_headers["X-NHX-Principal-Groups"] == ""
    assert captured_headers["X-NHX-Principal-Email"] == ""


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("status", [200, 403, 404])
async def test_storage_secret_lookup_uses_signed_creator_delegation(
    tmp_path: Path, delegated: bool, status: int
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "signing.pem"
    key_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    auth_config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="https://platform.test/apis/auth", key_id="test-files", private_key_file=str(key_path)
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="interactive-client",
            workload=OIDCWorkloadConfig(
                client_id="test-workload", audience="helix", scope="platform:read platform:write"
            ),
        ),
    )
    creator = Principal(
        id="creator@example.com",
        email="creator@example.com",
        groups=["workspace-editors"],
        authz_aliases=["legacy-creator"],
    )
    principal = (
        Principal(
            id="service:models",
            groups=["system:serviceaccounts"],
            on_behalf_of=creator.id,
            on_behalf_of_email=creator.email,
            on_behalf_of_groups=creator.groups,
            on_behalf_of_authz_aliases=creator.authz_aliases,
        )
        if delegated
        else creator
    )
    requests: list[httpx.Request] = []

    async def access_secret(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/apis/secrets/v2/workspaces/shared/secrets/hf-token/access"
        # The receiving middleware rejects even empty trusted identity headers.
        assert not TRUSTED_IDENTITY_HEADERS.intersection(request.headers)
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(
            token,
            private_key.public_key(),
            algorithms=["RS256"],
            audience="helix",
            issuer="https://platform.test/apis/auth",
        )
        assert claims["sub"] == creator.id
        assert claims["email"] == creator.email
        assert claims["groups"] == "workspace-editors"
        assert claims["act"] == {"sub": "service:files"}
        assert claims["scope"] == "platform:read platform:write"
        resolved = await resolve_workload_access_token(auth_config, token)
        assert resolved is not None
        subject_aliases = resolved.principal.on_behalf_of_authz_aliases
        assert set(creator.authz_aliases).issubset(subject_aliases)
        # Only the legacy alias has a grant to this secret, not the subject or email.
        secret_grants = {"legacy-creator": {"shared/hf-token"}}
        permitted = any("shared/hf-token" in secret_grants.get(alias, set()) for alias in subject_aliases)
        assert request.headers["traceparent"] == "preserved-trace"
        for header, value in MARK_INTERNAL_REQUEST_HEADERS.items():
            assert request.headers[header] == value
        return httpx.Response(
            status if permitted else 403,
            json={"name": "hf-token", "workspace": "shared", "value": "hf-token"}
            if status == 200
            else {"detail": "denied"},
        )

    storage = HuggingfaceStorageConfig(repo_id="org/repo", token_secret=SecretRef(root="shared/hf-token"))
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(access_secret)) as transport,
        AsyncNemoClient(
            base_url="https://platform.test",
            auth=StaticToken("caller-token"),
            default_headers={
                "x-NHX-principal-ID": "service:models",
                "X-NHX-Scopes": "admin",
                "authorization": "Bearer stale-token",
                "traceparent": "preserved-trace",
            },
            http_client=transport,
        ) as client,
    ):
        auth_client = AuthClient(config=auth_config, principal=principal)
        if status == 200:
            assert await resolve_storage_secrets_for_user(storage, "default", client, auth_client) == {
                "token": "hf-token"
            }
        else:
            error = SecretAccessDeniedError if status == 403 else SecretNotFoundError
            with pytest.raises(error, match="shared/hf-token"):
                await resolve_storage_secrets_for_user(storage, "default", client, auth_client)
        assert not transport.is_closed
        assert client.default_headers["authorization"] == "Bearer stale-token"
    assert len(requests) == 1


# Tests for get_cache_status_for_files


@pytest.fixture
def mock_source_storage():
    """Mock source storage backend (external storage like HuggingFace)."""
    storage = MagicMock()
    # By default, simulate HuggingFace-like cache path keys
    storage.get_cache_path_key = AsyncMock(
        side_effect=lambda path=None: "cache/hf/org/repo/main" if path is None else f"cache/hf/org/repo/main/{path}"
    )
    return storage


@pytest.fixture
def mock_cache_storage():
    """Mock cache storage backend (local storage)."""
    storage = AsyncMock()
    storage.list_files.return_value = []
    return storage


@pytest.fixture
def mock_lock_manager():
    """Mock FileLockManager."""
    lock_manager = AsyncMock()
    lock_manager.get_active_locks.return_value = set()
    return lock_manager


async def test_get_cache_status_for_files_uncacheable_storage(mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files returns empty dict for uncacheable storage."""
    # Local storage returns None for cache path key (both with and without args)
    mock_source = MagicMock()
    mock_source.get_cache_path_key = AsyncMock(return_value=None)

    files = [FileInfo(path="file1.txt", size=100)]
    result = await get_cache_status_for_files(files, mock_source, mock_cache_storage, mock_lock_manager)

    assert result == {}
    mock_cache_storage.list_files.assert_not_called()
    mock_lock_manager.get_active_locks.assert_not_called()


async def test_get_cache_status_for_files_all_cached(mock_source_storage, mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files when all files are cached."""
    files = [
        FileInfo(path="file1.txt", size=100),
        FileInfo(path="file2.txt", size=200),
    ]

    # Cache storage has both files
    mock_cache_storage.list_files.return_value = [
        FileInfo(path="cache/hf/org/repo/main/file1.txt", size=100),
        FileInfo(path="cache/hf/org/repo/main/file2.txt", size=200),
    ]

    result = await get_cache_status_for_files(files, mock_source_storage, mock_cache_storage, mock_lock_manager)

    assert result == {
        "file1.txt": CacheStatus.CACHED,
        "file2.txt": CacheStatus.CACHED,
    }
    # Should not query locks when all files are cached
    mock_lock_manager.get_active_locks.assert_not_called()


async def test_get_cache_status_for_files_none_cached(mock_source_storage, mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files when no files are cached."""
    files = [
        FileInfo(path="file1.txt", size=100),
        FileInfo(path="file2.txt", size=200),
    ]

    # Cache storage is empty
    mock_cache_storage.list_files.return_value = []
    mock_lock_manager.get_active_locks.return_value = set()

    result = await get_cache_status_for_files(files, mock_source_storage, mock_cache_storage, mock_lock_manager)

    assert result == {
        "file1.txt": CacheStatus.NOT_CACHED,
        "file2.txt": CacheStatus.NOT_CACHED,
    }


async def test_get_cache_status_for_files_mixed_status(mock_source_storage, mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files with mix of cached, caching, and not_cached."""
    files = [
        FileInfo(path="cached.txt", size=100),
        FileInfo(path="caching.txt", size=200),
        FileInfo(path="not_cached.txt", size=300),
    ]

    # Only cached.txt is in cache
    mock_cache_storage.list_files.return_value = [
        FileInfo(path="cache/hf/org/repo/main/cached.txt", size=100),
    ]

    # caching.txt has an active lock
    mock_lock_manager.get_active_locks.return_value = {"cache/hf/org/repo/main/caching.txt"}

    result = await get_cache_status_for_files(files, mock_source_storage, mock_cache_storage, mock_lock_manager)

    assert result == {
        "cached.txt": CacheStatus.CACHED,
        "caching.txt": CacheStatus.CACHING,
        "not_cached.txt": CacheStatus.NOT_CACHED,
    }


async def test_get_cache_status_for_files_empty_list(mock_source_storage, mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files with empty file list."""
    result = await get_cache_status_for_files([], mock_source_storage, mock_cache_storage, mock_lock_manager)

    assert result == {}


async def test_get_cache_status_for_files_uses_cache_prefix(mock_source_storage, mock_cache_storage, mock_lock_manager):
    """Test get_cache_status_for_files uses cache prefix for listing."""
    files = [FileInfo(path="file.txt", size=100)]
    mock_cache_storage.list_files.return_value = []

    await get_cache_status_for_files(files, mock_source_storage, mock_cache_storage, mock_lock_manager)

    # Should list files using the cache prefix
    mock_cache_storage.list_files.assert_called_once_with("cache/hf/org/repo/main")


# Tests for stream_file_download preflight handling


@pytest.fixture
def mock_storage():
    """Mock storage backend for download tests."""
    storage = AsyncMock()
    return storage


@pytest.fixture
def mock_request():
    """Mock FastAPI request."""
    request = MagicMock()
    request.headers = {}
    return request


@pytest.fixture
def mock_background_tasks():
    """Mock FastAPI BackgroundTasks."""
    return MagicMock()


async def test_stream_file_download_preflight_not_found_error(mock_storage, mock_request, mock_background_tasks):
    """Test that NotFoundError during preflight is converted to HTTP 404."""
    from fastapi import HTTPException
    from nhx.core.files.api.endpoint_helpers import stream_file_download
    from nhx.core.files.exceptions import NotFoundError
    from starlette.status import HTTP_404_NOT_FOUND

    async def error_on_first_chunk():
        raise NotFoundError("File not found in storage")
        yield  # pragma: no cover

    mock_storage.download.return_value = error_on_first_chunk()

    with pytest.raises(HTTPException) as exc_info:
        await stream_file_download(
            storage=mock_storage,
            path="missing.txt",
            request=mock_request,
            file_size=100,
            background_tasks=mock_background_tasks,
        )

    assert exc_info.value.status_code == HTTP_404_NOT_FOUND
    assert "missing.txt" in exc_info.value.detail


async def test_stream_file_download_preflight_connection_error(mock_storage, mock_request, mock_background_tasks):
    """Test that connection errors during preflight are converted to HTTP 502."""
    from fastapi import HTTPException
    from nhx.core.files.api.endpoint_helpers import stream_file_download
    from starlette.status import HTTP_502_BAD_GATEWAY

    async def error_on_first_chunk():
        raise ConnectionError("Network failure")
        yield  # pragma: no cover

    mock_storage.download.return_value = error_on_first_chunk()

    with pytest.raises(HTTPException) as exc_info:
        await stream_file_download(
            storage=mock_storage,
            path="file.txt",
            request=mock_request,
            file_size=100,
            background_tasks=mock_background_tasks,
        )

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    assert "storage backend" in exc_info.value.detail.lower()


async def test_get_file_info_storage_access_error_returns_generic_502():
    """Test that runtime storage auth failures are normalized to a stable 502."""
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    storage = AsyncMock()
    storage.get_file.side_effect = StorageAccessError("Access denied to gated repository")

    with patch("nhx.core.files.api.endpoint_helpers.logger.exception") as mock_log:
        with pytest.raises(HTTPException) as exc_info:
            await get_file_info(storage, "config.json", "default/my-fileset")

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    assert "referenced credentials are valid" in exc_info.value.detail
    mock_log.assert_called_once_with("Runtime storage access error")


async def test_get_download_file_info_prefers_cached_file_size():
    """Test that cached downloads use the cache storage for file size."""
    source_storage = AsyncMock()
    source_storage.get_cache_path_key.return_value = "cache/ngc/path/file.bin"

    cache_storage = AsyncMock()
    cache_storage.get_file.return_value = FileInfo(path="cache/ngc/path/file.bin", size=1234)

    cache_ctx = CacheContext(storage=cache_storage, lock_manager=AsyncMock())

    result = await get_download_file_info(
        source_storage,
        "file.bin",
        "default/my-fileset",
        cache_ctx=cache_ctx,
    )

    assert result == FileInfo(path="file.bin", size=1234)
    cache_storage.get_file.assert_called_once_with("cache/ngc/path/file.bin")
    source_storage.get_file.assert_not_called()


async def test_get_download_file_info_falls_back_to_source_on_cache_miss():
    """Test that cache misses still fetch metadata from the source backend."""
    source_storage = AsyncMock()
    source_storage.get_cache_path_key.return_value = "cache/ngc/path/file.bin"
    source_storage.get_file.return_value = FileInfo(path="file.bin", size=4321)

    cache_storage = AsyncMock()
    cache_storage.get_file.side_effect = NotFoundError("not cached")

    cache_ctx = CacheContext(storage=cache_storage, lock_manager=AsyncMock())

    result = await get_download_file_info(
        source_storage,
        "file.bin",
        "default/my-fileset",
        cache_ctx=cache_ctx,
    )

    assert result == FileInfo(path="file.bin", size=4321)
    cache_storage.get_file.assert_called_once_with("cache/ngc/path/file.bin")
    source_storage.get_file.assert_called_once_with("file.bin")


async def test_get_download_file_info_non_404_cache_error_is_raised():
    """Test that non-404 cache metadata errors are surfaced instead of falling back."""
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    source_storage = AsyncMock()
    source_storage.get_cache_path_key.return_value = "cache/ngc/path/file.bin"

    cache_storage = AsyncMock()
    cache_storage.get_file.side_effect = StorageAccessError("cache unavailable")

    cache_ctx = CacheContext(storage=cache_storage, lock_manager=AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await get_download_file_info(
            source_storage,
            "file.bin",
            "default/my-fileset",
            cache_ctx=cache_ctx,
        )

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    source_storage.get_file.assert_not_called()


async def test_list_storage_files_storage_access_error_returns_generic_502():
    """Test that list operations use the same runtime storage error mapping."""
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    storage = AsyncMock()
    storage.list_files.side_effect = StorageAccessError("Unauthorized")

    with pytest.raises(HTTPException) as exc_info:
        await list_storage_files(storage, "subdir")

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    assert "referenced credentials are valid" in exc_info.value.detail


async def test_stream_file_download_preflight_storage_access_error_returns_generic_502(
    mock_storage, mock_request, mock_background_tasks
):
    """Test that auth failures during preflight return the normalized upstream auth message."""
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    async def error_on_first_chunk():
        raise StorageAccessError("Unauthorized")
        yield  # pragma: no cover

    mock_storage.download.return_value = error_on_first_chunk()

    with pytest.raises(HTTPException) as exc_info:
        await stream_file_download(
            storage=mock_storage,
            path="file.txt",
            request=mock_request,
            file_size=100,
            background_tasks=mock_background_tasks,
        )

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    assert "referenced credentials are valid" in exc_info.value.detail


async def test_stream_file_download_setup_storage_access_error_returns_generic_502(
    mock_storage, mock_request, mock_background_tasks
):
    """Test that auth failures creating the download stream are normalized too."""
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    mock_storage.download.side_effect = StorageAccessError("Unauthorized")

    with pytest.raises(HTTPException) as exc_info:
        await stream_file_download(
            storage=mock_storage,
            path="file.txt",
            request=mock_request,
            file_size=100,
            background_tasks=mock_background_tasks,
        )

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY
    assert "referenced credentials are valid" in exc_info.value.detail


async def test_get_download_file_info_maps_storage_errors_from_the_cache_key_lookup(mock_storage):
    from fastapi import HTTPException
    from starlette.status import HTTP_502_BAD_GATEWAY

    mock_storage.get_cache_path_key = AsyncMock(side_effect=StorageAccessError("The SSH key was rejected"))
    cache_ctx = CacheContext(storage=AsyncMock(), lock_manager=AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await get_download_file_info(mock_storage, "file.txt", cache_ctx=cache_ctx)

    assert exc_info.value.status_code == HTTP_502_BAD_GATEWAY


async def test_stream_file_download_leaves_a_server_fault_to_the_server_error_handler(
    mock_storage, mock_request, mock_background_tasks
):
    async def fault_on_first_chunk():
        raise StorageServerFault("git is not installed in the files service")
        yield  # pragma: no cover

    mock_storage.download.return_value = fault_on_first_chunk()

    with pytest.raises(StorageServerFault):
        await stream_file_download(
            storage=mock_storage,
            path="file.txt",
            request=mock_request,
            file_size=100,
            background_tasks=mock_background_tasks,
        )


async def test_stream_file_download_preflight_success_returns_streaming_response(
    mock_storage, mock_request, mock_background_tasks
):
    """Test that successful preflight returns StreamingResponse with all chunks."""
    from fastapi.responses import StreamingResponse
    from nhx.core.files.api.endpoint_helpers import stream_file_download

    async def mock_download():
        yield b"chunk1"
        yield b"chunk2"

    mock_storage.download.return_value = mock_download()

    response = await stream_file_download(
        storage=mock_storage,
        path="file.txt",
        request=mock_request,
        file_size=12,
        background_tasks=mock_background_tasks,
    )

    assert isinstance(response, StreamingResponse)

    # Consume the response body to verify all chunks are yielded
    chunks = []
    async for chunk in response.body_iterator:
        if isinstance(chunk, bytes):
            chunks.append(chunk)
        elif isinstance(chunk, str):
            chunks.append(chunk.encode())
        else:
            chunks.append(bytes(chunk))
    assert b"".join(chunks) == b"chunk1chunk2"


async def test_workspace_limited_bearer_cannot_delegate_cross_workspace_storage_secret():
    storage = HuggingfaceStorageConfig(repo_id="org/repo", token_secret=SecretRef(root="other/hf-token"))
    token = ResolvedBearerToken(
        token_kind=ResolvedTokenKind.ACCESS_KEY,
        claims=TokenClaims(
            subject="reader",
            email=None,
            groups=[],
            scopes=[],
            raw_claims={"nhx_access_key": {"resources": {"workspace": ["workspace-123"]}}},
        ),
    )
    auth_client = AuthClient(
        principal=token.principal,
        config=AuthConfig(enabled=True),
        resolved_bearer_token=token,
        access_key_workspace_id="workspace-123",
    )
    client = MagicMock(spec=AsyncNemoClient)

    with patch("nhx.core.files.api.endpoint_helpers.delegated_secrets_client") as delegated:
        with pytest.raises(HTTPException) as error:
            await resolve_storage_secrets_for_user(storage, "team", client, auth_client)

    assert error.value.status_code == 403
    delegated.assert_not_called()
