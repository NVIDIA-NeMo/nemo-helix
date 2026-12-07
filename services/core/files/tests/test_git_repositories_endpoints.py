# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the git repository lookup endpoint."""

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_helix_plugin.files.types import FindGitRepositoryFilesRequest, SshHostKey
from nhx.common.api.common import SecretRef
from nhx.common.auth import get_auth_client
from nhx.common.service.dependencies import get_nemo_client
from nhx.core.files.api.v2.git_repositories.endpoints import find_git_repository_files, router
from nhx.core.files.app.backends.base import ByteRange, FileInfo
from nhx.core.files.app.backends.git import (
    GitAccessError,
    GitConfigError,
    GitServerFault,
    GitStorageConfig,
    GitUnavailableError,
)
from nhx.core.files.app.backends.github import GithubStorageConfig
from nhx.core.files.config import FilesConfig
from pydantic import ValidationError

KEY = SshHostKey(key_type="ssh-ed25519", fingerprint="SHA256:abc", known_hosts_line="[h]:2222 ssh-ed25519 AAAA")
SCAN = "nhx.core.files.app.backends.git.scan_host_keys"
MODULE = "nhx.core.files.api.v2.git_repositories.endpoints"
STORAGE = GitStorageConfig(
    url="ssh://git@gitlab.example.com:2222/org/repo.git",
    ssh_key_secret=SecretRef("key"),
    known_hosts="[gitlab.example.com]:2222 ssh-ed25519 AAAA",
)
UNTRUSTED = STORAGE.model_copy(update={"known_hosts": ""})


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> FilesConfig:
    monkeypatch.delenv("NHX_FILES_ALLOWED_EXTERNAL_HOSTS", raising=False)
    return FilesConfig(allowed_external_hosts="ssh://gitlab.example.com:2222")


class _FakeGit:
    files: list[FileInfo] = []
    contents: dict[str, bytes] = {}
    error: Exception | None = None

    def __init__(self, config: GitStorageConfig, secrets: dict[str, str]):
        self.config = config

    async def validate_storage(self) -> None:
        if self.error:
            raise self.error

    async def resolve_config(self) -> GitStorageConfig:
        return self.config.model_copy(update={"revision": "a" * 40, "original_revision": self.config.revision})

    async def list_files(self) -> list[FileInfo]:
        return self.files

    async def download(self, path: str, byte_range: ByteRange | None) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            yield self.contents[path]

        return chunks()


async def _find(
    config: FilesConfig,
    storage: GitStorageConfig = STORAGE,
    files: list[FileInfo] | None = None,
    error: Exception | None = None,
    contents: dict[str, bytes] | None = None,
    **query: Any,
):
    fake = type("Fake", (_FakeGit,), {"files": files or [], "error": error, "contents": contents or {}})
    with (
        patch(f"{MODULE}.resolve_storage_secrets_for_user", AsyncMock(return_value={"ssh_key": "k"})),
        patch("nhx.core.files.app.backends.git.GitStorageImpl", fake),
    ):
        return await find_git_repository_files(
            "default",
            FindGitRepositoryFilesRequest(storage=storage, **(query or {"file_name": "agent.yaml"})),
            client=AsyncMock(),
            auth_client=AsyncMock(),
            config=config,
        )


async def test_find_files_returns_the_resolved_commit_and_matching_paths(config):
    response = await _find(
        config,
        files=[
            FileInfo(path="agents/b/agent.yaml", size=1),
            FileInfo(path="README.md", size=1),
            FileInfo(path="agent.yaml", size=1),
            FileInfo(path="agents/a/agent.yaml", size=1),
            FileInfo(path="agents/c/not-agent.yaml", size=1),
        ],
    )
    assert response.revision == "a" * 40
    assert response.paths == ["agent.yaml", "agents/a/agent.yaml", "agents/b/agent.yaml"]
    assert response.contents == {}
    assert response.host_keys == []


async def test_find_files_matches_patterns_and_reads_up_to_the_limit(config):
    response = await _find(
        config,
        files=[
            FileInfo(path="agents/a/agent.yaml", size=1),
            FileInfo(path="agents/a/eval.yaml", size=1),
            FileInfo(path="agents/b/config.yml", size=1),
            FileInfo(path="deep/er/c/config.yaml", size=1),
            FileInfo(path=".github/workflows/ci.yml", size=1),
        ],
        contents={
            "agents/a/agent.yaml": b"name: a",
            "agents/b/config.yml": b"name: b",
            "deep/er/c/config.yaml": b"name: c",
        },
        file_name="agent.yaml",
        file_patterns=["*.yaml", "*.yml"],
        exclude=[".*"],
        read_limit=2,
    )
    assert response.paths == ["agents/a/agent.yaml", "agents/b/config.yml", "deep/er/c/config.yaml"]
    assert response.contents == {"agents/a/agent.yaml": "name: a", "agents/b/config.yml": "name: b"}


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (GitAccessError("key rejected"), 400),
        (GitConfigError("no such branch"), 400),
        (GitUnavailableError("unreachable"), 502),
    ],
)
async def test_find_files_reports_failures_like_create(config, error, status):
    with pytest.raises(HTTPException) as raised:
        await _find(config, error=error)
    assert raised.value.status_code == status


@pytest.mark.parametrize("file_name", ["", "agents/agent.yaml"])
def test_find_files_takes_a_bare_file_name(file_name):
    with pytest.raises(ValidationError):
        FindGitRepositoryFilesRequest(storage=STORAGE, file_name=file_name)


async def test_find_files_leaves_a_server_fault_to_the_server_error_handler(config):
    with pytest.raises(GitServerFault):
        await _find(config, error=GitServerFault("git is not installed in the files service"))


async def test_without_known_hosts_returns_the_host_keys_and_reads_nothing(config):
    with patch(SCAN, AsyncMock(return_value=[KEY])) as scan:
        response = await _find(config, storage=UNTRUSTED, error=AssertionError("the repository was read"))
    assert response.host_keys == [KEY]
    assert response.revision is None
    assert response.paths == []
    assert scan.await_args is not None
    assert scan.await_args.args[0].port == 2222


@pytest.mark.parametrize(
    "url",
    ["git@other.example.com:org/repo.git", "git@gitlab.example.com:org/repo.git"],
)
async def test_refuses_to_scan_a_host_not_allowlisted(config, url):
    with patch(SCAN, AsyncMock()) as scan, pytest.raises(HTTPException) as raised:
        await _find(config, storage=UNTRUSTED.model_copy(update={"url": url}))
    assert raised.value.status_code == 400
    scan.assert_not_awaited()


async def test_refuses_to_read_a_host_not_allowlisted_before_resolving_its_secret(config):
    storage = STORAGE.model_copy(update={"url": "git@other.example.com:org/repo.git"})
    resolve_secrets = AsyncMock()
    with (
        patch(f"{MODULE}.resolve_storage_secrets_for_user", resolve_secrets),
        pytest.raises(HTTPException) as raised,
    ):
        await find_git_repository_files(
            "default",
            FindGitRepositoryFilesRequest(storage=storage, file_name="agent.yaml"),
            client=AsyncMock(),
            auth_client=AsyncMock(),
            config=config,
        )
    assert raised.value.status_code == 400
    assert "not in allowed list" in raised.value.detail
    resolve_secrets.assert_not_awaited()


async def test_a_host_that_cannot_be_scanned_is_a_bad_gateway(config):
    with (
        patch(SCAN, AsyncMock(side_effect=GitUnavailableError("no keys"))),
        pytest.raises(HTTPException) as raised,
    ):
        await _find(config, storage=UNTRUSTED)
    assert raised.value.status_code == 502


async def test_scan_leaves_a_server_fault_to_the_server_error_handler(config):
    with (
        patch(SCAN, AsyncMock(side_effect=GitServerFault("ssh-keyscan is not installed in the files service"))),
        pytest.raises(GitServerFault),
    ):
        await _find(config, storage=UNTRUSTED)


@pytest.fixture
def http(config: FilesConfig) -> Iterator[TestClient]:
    app = FastAPI()
    app.state.service_configs = {FilesConfig: config}
    app.dependency_overrides[get_nemo_client] = lambda: AsyncMock()
    app.dependency_overrides[get_auth_client] = lambda: AsyncMock()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def _post_find(http: TestClient, known_hosts: str | None):
    storage = {"type": "git", "url": STORAGE.url, "ssh_key_secret": "key"}
    if known_hosts is not None:
        storage["known_hosts"] = known_hosts
    return http.post(
        "/v2/workspaces/default/git-repositories/find-files",
        json={"storage": storage, "file_name": "agent.yaml"},
    )


def test_find_files_without_known_hosts_is_routed_to_the_scan(http):
    with patch(SCAN, AsyncMock(return_value=[KEY])):
        response = _post_find(http, known_hosts=None)
    assert response.status_code == 200
    assert response.json()["host_keys"][0]["fingerprint"] == KEY.fingerprint


@pytest.mark.parametrize("storage_type", [{"type": "git"}, {}])
def test_scanning_the_host_needs_only_the_url(http, storage_type):
    with patch(SCAN, AsyncMock(return_value=[KEY])):
        response = http.post(
            "/v2/workspaces/default/git-repositories/find-files",
            json={"storage": {**storage_type, "url": STORAGE.url}},
        )
    assert response.status_code == 200
    assert response.json()["host_keys"][0]["fingerprint"] == KEY.fingerprint


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        ({"storage": {"ssh_key_secret": "key"}}, "file_name (or file_patterns) must be set"),
        ({"storage": {}, "file_name": "agent.yaml"}, "storage.ssh_key_secret must be set"),
        ({"storage": {}}, "storage.ssh_key_secret and file_name (or file_patterns) must be set"),
    ],
)
def test_reading_the_repository_needs_the_key_and_the_file_name(http, body, missing):
    storage = {"type": "git", "url": STORAGE.url, "known_hosts": STORAGE.known_hosts, **body["storage"]}
    with patch(SCAN, AsyncMock()) as scan:
        response = http.post(
            "/v2/workspaces/default/git-repositories/find-files",
            json={**body, "storage": storage},
        )
    assert response.status_code == 422
    assert missing in response.text
    scan.assert_not_awaited()


def test_find_files_is_routed_under_the_workspace(http):
    fake = type("Fake", (_FakeGit,), {"files": [FileInfo(path="a/agent.yaml", size=1)]})
    with (
        patch(f"{MODULE}.resolve_storage_secrets_for_user", AsyncMock(return_value={"ssh_key": "k"})),
        patch("nhx.core.files.app.backends.git.GitStorageImpl", fake),
    ):
        response = _post_find(http, known_hosts=STORAGE.known_hosts)
    assert response.status_code == 200
    assert response.json()["paths"] == ["a/agent.yaml"]


SHA = "b" * 40
GITHUB = GithubStorageConfig(owner="org", repo="agents", revision="main")


class _GithubResponse:
    def __init__(self, status: int = 200, body: Any = None, data: bytes = b""):
        self.status = status
        self.headers: dict[str, str] = {}
        self._body = body
        self._data = data
        self.content = self

    async def json(self) -> Any:
        return self._body

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self._data

    async def __aenter__(self) -> "_GithubResponse":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _GithubSession:
    def __init__(self, tree: list[dict], contents: dict[str, bytes]):
        self.tree = tree
        self.contents = contents
        self.urls: list[str] = []

    def get(self, url: str, headers: dict[str, str] | None = None) -> _GithubResponse:
        self.urls.append(url)
        path = url.removeprefix("https://api.github.com/repos/org/agents")
        if path == "":
            return _GithubResponse(body={"full_name": "org/agents"})
        if path == "/commits/main":
            return _GithubResponse(body={"sha": SHA})
        if path == f"/git/trees/{SHA}?recursive=1":
            return _GithubResponse(body={"truncated": False, "tree": self.tree})
        prefix = "/contents/"
        suffix = f"?ref={SHA}"
        if path.startswith(prefix) and path.endswith(suffix):
            return _GithubResponse(data=self.contents[path[len(prefix) : -len(suffix)]])
        return _GithubResponse(status=404)


def _blob(path: str) -> dict:
    return {"path": path, "type": "blob", "size": 10, "mode": "100644"}


async def _find_on_github(config: FilesConfig, session: _GithubSession, **query: Any):
    with (
        patch(f"{MODULE}.resolve_storage_secrets_for_user", AsyncMock(return_value={})),
        patch("nhx.core.files.app.backends.github.get_http_session", return_value=session),
    ):
        return await find_git_repository_files(
            "default",
            FindGitRepositoryFilesRequest(storage=GITHUB, **query),
            client=AsyncMock(),
            auth_client=AsyncMock(),
            config=config,
        )


async def test_github_lookup_lists_once_and_reads_each_file_at_the_resolved_commit():
    session = _GithubSession(
        tree=[_blob("README.md"), _blob("support/agent.yaml"), _blob("triage/triage.yaml"), _blob(".github/ci.yml")],
        contents={"support/agent.yaml": b"name: support", "triage/triage.yaml": b"name: triage"},
    )
    response = await _find_on_github(
        FilesConfig(allowed_external_hosts="https://api.github.com"),
        session,
        file_name="agent.yaml",
        file_patterns=["*.yaml", "*.yml"],
        exclude=[".*"],
        read_limit=8,
    )
    assert response.revision == SHA
    assert response.paths == ["support/agent.yaml", "triage/triage.yaml"]
    assert response.contents == {"support/agent.yaml": "name: support", "triage/triage.yaml": "name: triage"}
    assert sum("/git/trees/" in url for url in session.urls) == 1
    assert len(session.urls) == 3 + len(response.contents)


async def test_github_lookup_refuses_a_host_not_allowlisted(config):
    session = _GithubSession(tree=[], contents={})
    with pytest.raises(HTTPException) as raised:
        await _find_on_github(config, session, file_name="agent.yaml")
    assert raised.value.status_code == 400
    assert session.urls == []


def test_reading_github_needs_a_file_name_or_pattern(http):
    response = http.post(
        "/v2/workspaces/default/git-repositories/find-files",
        json={"storage": {"type": "github", "owner": "org", "repo": "agents"}},
    )
    assert response.status_code == 422
    assert "file_name (or file_patterns) must be set to read" in response.text
