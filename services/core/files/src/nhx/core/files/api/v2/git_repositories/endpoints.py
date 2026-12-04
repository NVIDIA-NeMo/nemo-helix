# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lookups that help a caller set up a git fileset before creating it."""

from fastapi import APIRouter, Depends
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.files.types import (
    FIND_FILES_MAX_READ_BYTES,
    FindGitRepositoryFilesRequest,
    FindGitRepositoryFilesResponse,
)
from nhx.common.auth import AuthClient, get_auth_client
from nhx.common.files.storage_config import GithubStorageConfig, GitStorageConfig
from nhx.common.service.dependencies import get_nemo_client, get_service_config_factory
from nhx.core.files.api.endpoint_helpers import (
    HTTP_EXCEPTION_DETAIL,
    resolve_storage_secrets_for_user,
    storage_errors_as_http,
)
from nhx.core.files.app.backends.base import StorageImpl
from nhx.core.files.app.external_hosts import validate_external_host
from nhx.core.files.app.repository_files import FileQuery, files_to_read, find_files, read_files
from nhx.core.files.config import FilesConfig
from starlette.status import HTTP_200_OK, HTTP_400_BAD_REQUEST, HTTP_502_BAD_GATEWAY

router = APIRouter()


async def _open_pinned(
    storage: GitStorageConfig | GithubStorageConfig, secrets: dict[str, str]
) -> tuple[StorageImpl, str]:
    """Validate *storage* as creating a fileset would, and return it pinned to the commit it resolves to."""
    from nhx.core.files.app.backends.git import GitStorageImpl
    from nhx.core.files.app.backends.github import GithubStorageImpl

    if isinstance(storage, GitStorageConfig):
        # The git backend memoizes the commit it resolved, so this instance stays pinned to it.
        impl = GitStorageImpl(storage, secrets)
        await impl.validate_storage()
        resolved = await impl.resolve_config()
        return impl, resolved.revision

    github = GithubStorageImpl(storage, secrets)
    await github.validate_storage()
    resolved = await github.resolve_config()
    return GithubStorageImpl(resolved, secrets), resolved.revision


@router.post(
    "/v2/workspaces/{workspace}/git-repositories/find-files",
    summary="Find Files in a Git Repository",
    response_model=FindGitRepositoryFilesResponse,
    status_code=HTTP_200_OK,
    responses={
        HTTP_400_BAD_REQUEST: {
            "description": "The storage, its secret, or its host was rejected",
            **HTTP_EXCEPTION_DETAIL,
        },
        HTTP_502_BAD_GATEWAY: {
            "description": "The host or repository could not be reached",
            **HTTP_EXCEPTION_DETAIL,
        },
    },
)
async def find_git_repository_files(
    workspace: str,
    request: FindGitRepositoryFilesRequest,
    client: AsyncNemoClient = Depends(get_nemo_client),
    auth_client: AuthClient = Depends(get_auth_client),
    config: FilesConfig = Depends(get_service_config_factory(FilesConfig)),
) -> FindGitRepositoryFilesResponse:
    """
    Find files by name or name pattern in the commit a git or GitHub storage config resolves to, and read a few.

    For git storage without `known_hosts`, returns the host's public keys instead and reads nothing, as ssh prompts
    on a first connection: confirm one key's fingerprint, then repeat the request with only that key's
    `known_hosts_line`. This needs only the storage `url`.

    Otherwise `file_name` or `file_patterns` is required, and git storage also needs `ssh_key_secret`. It runs the
    same checks as creating a fileset with this storage, without creating one. A fileset created afterwards from the
    same branch or tag resolves it again, so if the branch has moved since, its files may differ.
    """
    from nhx.core.files.app.backends.git import scan_host_keys

    lookup = request.storage
    allowed_hosts = config.get_allowed_external_hosts()
    if isinstance(lookup, GithubStorageConfig):
        storage: GitStorageConfig | GithubStorageConfig = lookup
        host_url = lookup.api_base_url
    elif not lookup.known_hosts.strip():
        with storage_errors_as_http("Error scanning the host's keys"):
            validate_external_host(lookup.remote.host_url, allowed_hosts)
            host_keys = await scan_host_keys(lookup.remote)
        return FindGitRepositoryFilesResponse(host_keys=host_keys)
    else:
        storage = GitStorageConfig.model_validate(lookup.model_dump())
        host_url = storage.remote.host_url

    query = FileQuery(
        file_name=request.file_name,
        file_patterns=tuple(request.file_patterns),
        exclude=tuple(request.exclude),
    )
    with storage_errors_as_http("Error reading the repository"):
        validate_external_host(host_url, allowed_hosts)
        secrets = await resolve_storage_secrets_for_user(storage, workspace, client, auth_client)
        impl, revision = await _open_pinned(storage, secrets)
        matches = find_files(await impl.list_files(), query)
        to_read = files_to_read(matches, request.file_name, request.read_limit, FIND_FILES_MAX_READ_BYTES)
        contents = await read_files(impl, to_read, FIND_FILES_MAX_READ_BYTES)

    return FindGitRepositoryFilesResponse(
        revision=revision,
        paths=[file.path for file in matches],
        contents=contents,
    )
