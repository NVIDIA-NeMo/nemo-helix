# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, call

import pytest
from nemo_deployments_plugin.backends.base import ImageInUseError, ManagedImage
from nemo_deployments_plugin.backends.docker.backend import DockerDeploymentBackend
from nemo_deployments_plugin.backends.k8s.backend import K8sDeploymentBackend
from nemo_deployments_plugin.backends.labels import MANAGED_BY_KEY, RESOURCE_SCOPE_LABEL

from docker import errors as docker_errors

_MANAGED = {MANAGED_BY_KEY: "nemo-deployments", RESOURCE_SCOPE_LABEL: "default"}
_CREATED = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _tags_resolve_to_listed_image(mock_docker_client: MagicMock) -> None:
    mock_docker_client.images.get.return_value = MagicMock(id="sha256:a", tags=[])


def _image(image_id: str, tags: list[str], labels: dict[str, str] | None) -> MagicMock:
    image = MagicMock(id=image_id, tags=tags, labels=labels)
    image.attrs = {"Created": "2026-11-01T00:00:00.123456789Z", "Size": 1024}
    return image


def _managed(tags: list[str]) -> ManagedImage:
    return ManagedImage(id="sha256:a", tags=tags, labels=_MANAGED, created=_CREATED)


def _api_error(status: int) -> docker_errors.APIError:
    return docker_errors.APIError("refused", response=MagicMock(status_code=status))


async def test_list_managed_images_filters_on_label_and_scope(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.list.return_value = [
        _image("sha256:a", ["nemo-agents/ws/a:1"], _MANAGED),
        _image("sha256:b", ["nemo-agents/ws/b:1"], {**_MANAGED, RESOURCE_SCOPE_LABEL: "other"}),
        _image("sha256:c", ["alpine:latest"], None),
    ]

    images = await docker_backend.list_managed_images()

    assert [i.id for i in images] == ["sha256:a"]
    assert images[0].tags == ["nemo-agents/ws/a:1"]
    assert images[0].created.date() == _CREATED.date()
    assert images[0].size_bytes == 1024
    mock_docker_client.images.list.assert_called_once_with(
        filters={"label": ["managed-by=nemo-deployments", f"{RESOURCE_SCOPE_LABEL}=default"]}
    )


async def test_delete_image_untags_each_tag_without_forcing(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    await docker_backend.delete_image(_managed(["nemo-agents/ws/a:1", "reg.io/nemo-agents/ws/a:1"]))

    assert mock_docker_client.images.remove.call_args_list == [
        call("nemo-agents/ws/a:1", force=False),
        call("reg.io/nemo-agents/ws/a:1", force=False),
    ]


async def test_delete_image_without_tags_removes_by_id(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    await docker_backend.delete_image(_managed([]))

    mock_docker_client.images.remove.assert_called_once_with("sha256:a", force=False)


async def test_delete_image_skips_untagged_image_tagged_since_listing(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.get.return_value = MagicMock(id="sha256:a", tags=["user/keep:1"])

    await docker_backend.delete_image(_managed([]))

    mock_docker_client.images.remove.assert_not_called()


async def test_delete_image_skips_missing_tags(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.remove.side_effect = [docker_errors.ImageNotFound("gone"), None]

    await docker_backend.delete_image(_managed(["a:1", "b:1"]))

    assert mock_docker_client.images.remove.call_count == 2


async def test_delete_image_skips_tags_moved_to_another_image(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.get.side_effect = [MagicMock(id="sha256:b"), MagicMock(id="sha256:a")]

    await docker_backend.delete_image(_managed(["a:1", "b:1"]))

    mock_docker_client.images.remove.assert_called_once_with("b:1", force=False)


async def test_delete_image_in_use_raises(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.remove.side_effect = _api_error(409)

    with pytest.raises(ImageInUseError):
        await docker_backend.delete_image(_managed(["a:1"]))


async def test_delete_image_propagates_other_errors(
    docker_backend: DockerDeploymentBackend, mock_docker_client: MagicMock
) -> None:
    mock_docker_client.images.remove.side_effect = _api_error(500)

    with pytest.raises(docker_errors.APIError):
        await docker_backend.delete_image(_managed(["a:1"]))


async def test_backends_without_a_local_image_store_are_no_ops() -> None:
    backend = K8sDeploymentBackend.__new__(K8sDeploymentBackend)

    assert await backend.list_managed_images() == []
    assert await backend.delete_image(_managed(["a:1"])) is None
