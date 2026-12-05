# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from nemo_helix_plugin.files.types import FilesetPurpose
from nhx.common.api.common import SecretRef
from nhx.common.files.storage_config import GitStorageConfig, LocalStorageConfig
from nhx.core.files.app.backends.git import commit_key, url_digest
from nhx.core.files.app.git_cache_cleanup import git_cache_references
from nhx.core.files.entities import Fileset
from nhx.testing import ClientContext

URL = "git@gitlab.example.com:org/repo.git"
SHA = "a" * 40


async def test_a_stored_git_fileset_is_found_by_the_cache_cleanup(client_context: ClientContext):
    git = GitStorageConfig(
        url=URL, revision=SHA, path="agents", ssh_key_secret=SecretRef("key"), known_hosts="host ssh-ed25519 AAAA"
    )
    await client_context.entity_client.create(
        Fileset(name="git-fileset", workspace="default", storage=git, purpose=FilesetPurpose.GENERIC)
    )
    await client_context.entity_client.create(
        Fileset(
            name="local-fileset",
            workspace="default",
            storage=LocalStorageConfig(path="/tmp/unused"),
            purpose=FilesetPurpose.GENERIC,
        )
    )

    references = await git_cache_references(client_context.entity_client.as_service("files"))

    assert references.commit_keys == {commit_key(URL, SHA, "agents")}
    assert references.url_digests == {url_digest(URL)}
