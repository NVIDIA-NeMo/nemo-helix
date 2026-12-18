# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit-time environment FileSet validation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_rl_plugin.environment import check_environment_package, resolve_environment_image
from nhx.customization_common.service.platform_client import AsyncCustomizationHelixClients
from nhx.rl.schemas import GymEnvironmentImage

ADAPTER_MANIFEST = b"""
format: adapter-wheels-v1
adapter:
  agent: verifiers_agent
config_paths:
  - configs/verifiers_agent.yaml
metadata:
  name: ascii-tree
"""

ADAPTER_FILES = [
    "nemo-environment.yaml",
    "configs/verifiers_agent.yaml",
    "wheels/ascii_tree-1.0-py3-none-any.whl",
]


def _platform(paths: list[str], manifest: bytes = ADAPTER_MANIFEST) -> AsyncCustomizationHelixClients:
    """Stub the Files client down to the two calls the check makes."""
    listing = SimpleNamespace(data=[SimpleNamespace(path=p) for p in paths])
    client = Mock()
    client.list_files = AsyncMock(return_value=SimpleNamespace(data=lambda: listing))
    client.download_file = AsyncMock(return_value=SimpleNamespace(read=AsyncMock(return_value=manifest)))
    return AsyncCustomizationHelixClients(files=client, models=Mock(), jobs=MagicMock())


@pytest.mark.asyncio
async def test_valid_adapter_wheels_package_passes() -> None:
    await check_environment_package(_platform(ADAPTER_FILES), "default/env", "default")


@pytest.mark.asyncio
async def test_missing_manifest_is_rejected() -> None:
    with pytest.raises(ValueError, match="nemo-environment.yaml"):
        await check_environment_package(_platform(["configs/verifiers_agent.yaml"]), "default/env", "default")


@pytest.mark.asyncio
async def test_config_path_not_in_package_is_rejected() -> None:
    """The manifest naming a file nobody uploaded is the common packaging slip.

    Left to the job, Gym starts, finds no config, and starts no servers -- which surfaces
    as rollouts timing out rather than as a missing file.
    """
    with pytest.raises(ValueError, match="config_paths reference files that are not in the package"):
        await check_environment_package(
            _platform(["nemo-environment.yaml", "wheels/x-1.0-py3-none-any.whl"]),
            "default/env",
            "default",
        )


@pytest.mark.asyncio
async def test_wheels_format_without_wheels_is_rejected() -> None:
    with pytest.raises(ValueError, match="wheels/"):
        await check_environment_package(
            _platform(["nemo-environment.yaml", "configs/verifiers_agent.yaml"]),
            "default/env",
            "default",
        )


@pytest.mark.asyncio
async def test_unlisted_adapter_agent_is_rejected() -> None:
    """adapter.agent selects code baked into the training image, so it is closed-set."""
    manifest = ADAPTER_MANIFEST.replace(b"agent: verifiers_agent", b"agent: some_other_agent")
    with pytest.raises(ValueError, match="not built into the training image"):
        await check_environment_package(_platform(ADAPTER_FILES, manifest=manifest), "default/env", "default")


@pytest.mark.asyncio
async def test_prompt_jsonl_in_environment_is_rejected() -> None:
    """Rows belong to the dataset FileSet; one environment is meant to serve many datasets."""
    with pytest.raises(ValueError, match="Prompt JSONL must not live in the environment package"):
        await check_environment_package(_platform([*ADAPTER_FILES, "training.jsonl"]), "default/env", "default")


@pytest.mark.asyncio
async def test_malformed_manifest_is_rejected() -> None:
    with pytest.raises(ValueError, match="not a valid package"):
        await check_environment_package(
            _platform(ADAPTER_FILES, manifest=b"format: no-such-format\nmetadata:\n  name: x\n"),
            "default/env",
            "default",
        )


@pytest.mark.asyncio
async def test_native_v1_needs_no_wheels() -> None:
    manifest = b"""
format: native-v1
config_paths:
  - resources_servers/ascii_tree/configs/ascii_tree.yaml
metadata:
  name: ascii-tree
"""
    await check_environment_package(
        _platform(["nemo-environment.yaml", "resources_servers/ascii_tree/configs/ascii_tree.yaml"], manifest),
        "default/env",
        "default",
    )


IMAGE_ENV = {
    "image": "registry.example.com/envs/math@sha256:" + "a" * 64,
    "config_paths": ["resources_servers/math_with_judge/configs/math_with_judge.yaml"],
}


@pytest.mark.parametrize(
    ("training", "environment", "environment_image", "error"),
    [
        ("grpo", "default/env", None, None),
        ("grpo", None, IMAGE_ENV, None),
        ("grpo", None, None, "exactly one of environment"),
        ("grpo", "default/env", IMAGE_ENV, "exactly one of environment"),
        ("dpo", None, IMAGE_ENV, "applies only to GRPO"),
        (
            "grpo",
            None,
            {"container_image": "math-env-1", "config_paths": IMAGE_ENV["config_paths"]},
            "needs the platform's image builder",
        ),
    ],
    ids=["fileset", "image", "neither", "both", "dpo-image", "builder-image-without-builder"],
)
async def test_transform_takes_one_grpo_environment(
    monkeypatch: pytest.MonkeyPatch,
    training: str,
    environment: str | None,
    environment_image: dict | None,
    error: str | None,
) -> None:
    """An image environment skips the FileSet checks; a GRPO job names exactly one environment."""
    from nemo_rl_plugin import transform
    from nemo_rl_plugin.schema import RlJobInput

    environment_checks = AsyncMock()
    monkeypatch.setattr(transform, "fetch_model_entity", AsyncMock(return_value=SimpleNamespace(spec=None)))
    monkeypatch.setattr(transform, "check_dataset_access", AsyncMock())
    monkeypatch.setattr(transform, "check_gym_dataset_layout", AsyncMock())
    monkeypatch.setattr(transform, "check_environment_access", environment_checks)
    monkeypatch.setattr(transform, "check_environment_package", environment_checks)
    spec = RlJobInput.model_validate(
        {
            "model": "default/base",
            "dataset": "default/data",
            "environment": environment,
            "environment_image": environment_image,
            "training": {"type": training},
        }
    )

    if error is not None:
        with pytest.raises(ValueError, match=error):
            await transform.transform_input_to_output(spec, "default", MagicMock())
        return
    output = await transform.transform_input_to_output(spec, "default", MagicMock())
    assert output.environment == environment
    assert output.environment_image == spec.environment_image
    assert environment_checks.await_count == (2 if environment else 0)


BUILT_REF = "registry.example.com/default/math-env@sha256:" + "c" * 64


def _builder(record: object) -> Mock:
    builder = Mock()
    if isinstance(record, Exception):
        builder.get_container_image = AsyncMock(side_effect=record)
    else:
        builder.get_container_image = AsyncMock(return_value=Mock(data=Mock(return_value=record)))
    return builder


@pytest.mark.parametrize(
    ("environment_image", "record", "pinned", "error"),
    [
        (
            {"container_image": "math-env-1"},
            SimpleNamespace(status="ready", image_ref=BUILT_REF, status_detail=None),
            BUILT_REF,
            None,
        ),
        (
            {"container_image": "team/math-env-1"},
            SimpleNamespace(status="ready", image_ref=BUILT_REF, status_detail=None),
            BUILT_REF,
            None,
        ),
        (
            {"container_image": "math-env-1"},
            SimpleNamespace(status="pending", image_ref=None, status_detail=None),
            None,
            "is pending, not ready",
        ),
        (
            {"container_image": "math-env-1"},
            NotFoundError(httpx.Response(404, json={"detail": "missing"})),
            None,
            "not found in workspace 'default'",
        ),
        ({"container_image": "math-env-1", "image": IMAGE_ENV["image"]}, None, None, "not both"),
    ],
    ids=["ready", "other-workspace", "pending", "missing", "both"],
)
async def test_a_container_image_is_pinned_to_the_builders_record(
    environment_image: dict, record: object, pinned: str | None, error: str | None
) -> None:
    """Submit takes the digest from the builder's own record, never from the job."""
    image = GymEnvironmentImage.model_validate({**environment_image, "config_paths": IMAGE_ENV["config_paths"]})
    builder = _builder(record)

    if error is not None:
        with pytest.raises(ValueError, match=error):
            await resolve_environment_image(builder, image, "default")
        return
    resolved = await resolve_environment_image(builder, image, "default")

    workspace, _, name = environment_image["container_image"].rpartition("/")
    builder.get_container_image.assert_awaited_once_with(workspace=workspace or "default", name=name)
    assert resolved.image == pinned
    assert resolved.container_image == f"{workspace or 'default'}/{name}"
    assert resolved.config_paths == IMAGE_ENV["config_paths"]
