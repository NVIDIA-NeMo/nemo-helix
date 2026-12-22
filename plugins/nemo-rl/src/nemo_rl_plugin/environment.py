# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit-time validation of the environment a GRPO job points at.

The job also validates a FileSet package after downloading it, but that happens inside the
training container: a malformed manifest surfaces minutes in, after the model download
and Ray startup. Everything decidable from the FileSet listing plus the manifest is
checked here instead, so the submitter gets it back from the API call. An environment
image the platform's builder built is resolved here to the digest the builder recorded.
"""

from __future__ import annotations

from nemo_builder_plugin.client import AsyncBuilderClient
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.client.errors import PermissionDeniedError as ClientPermissionDeniedError
from nhx.customization_common.schemas.file_io import FileSetRef
from nhx.customization_common.service.platform_client import AsyncCustomizationHelixClients
from nhx.rl.schemas import GymEnvironmentImage
from nhx.rl.tasks.environment.validate import (
    MANIFEST_FILENAME,
    EnvironmentPackageValidationError,
    parse_manifest,
    validate_manifest_against_listing,
)


async def check_environment_package(
    platform: AsyncCustomizationHelixClients,
    environment_uri: str,
    default_workspace: str,
) -> None:
    """Validate the environment FileSet's manifest and layout.

    Raises:
        ValueError: When the fileset is missing, has no manifest, or the manifest does not
            describe the package that was uploaded.
        PermissionError: When access to the fileset is denied.
    """
    ref = FileSetRef.model_validate(environment_uri)
    workspace = ref.workspace or default_workspace

    try:
        listing = (await platform.files.list_files(workspace=workspace, name=ref.name)).data()
    except ClientPermissionDeniedError:
        raise PermissionError(f"Access denied to environment fileset '{workspace}/{ref.name}'") from None
    except ClientNotFoundError:
        raise ValueError(
            f"Environment fileset '{ref.name}' not found in workspace '{workspace}'. Verify the environment exists."
        ) from None

    paths = {item.path for item in listing.data}
    if MANIFEST_FILENAME not in paths:
        raise ValueError(
            f"Environment fileset '{workspace}/{ref.name}' has no {MANIFEST_FILENAME} at its root. "
            "An environment package declares its format, config_paths and metadata there."
        )

    try:
        raw = await (
            await platform.files.download_file(workspace=workspace, name=ref.name, path=MANIFEST_FILENAME)
        ).read()
    except ClientPermissionDeniedError:
        raise PermissionError(f"Access denied to environment fileset '{workspace}/{ref.name}'") from None

    try:
        manifest = parse_manifest(raw)
        validate_manifest_against_listing(manifest, paths)
    except EnvironmentPackageValidationError as exc:
        raise ValueError(f"Environment fileset '{workspace}/{ref.name}' is not a valid package: {exc}") from exc


async def resolve_environment_image(
    builder: AsyncBuilderClient,
    environment_image: GymEnvironmentImage,
    default_workspace: str,
) -> GymEnvironmentImage:
    """Pin a ``container_image`` to the image the builder recorded for it.

    The digest comes from the builder's ContainerImage record, which only the builder writes, so the
    compiler runs it without operator approval. An ``image`` alone is returned unchanged.

    Raises:
        ValueError: When both are set, or the record is missing or not ``ready``.
        PermissionError: When access to the record is denied.
    """
    if environment_image.container_image is None:
        return environment_image
    if environment_image.image is not None:
        raise ValueError("environment_image takes image or container_image, not both.")

    workspace, _, name = environment_image.container_image.rpartition("/")
    workspace = workspace or default_workspace
    try:
        record = (await builder.get_container_image(workspace=workspace, name=name)).data()
    except ClientPermissionDeniedError:
        raise PermissionError(f"Access denied to container image '{workspace}/{name}'") from None
    except ClientNotFoundError:
        raise ValueError(
            f"Container image '{name}' not found in workspace '{workspace}'. Build it with the platform's image "
            "builder, which must be enabled on this platform."
        ) from None

    if record.status != "ready" or record.image_ref is None:
        detail = f": {record.status_detail}" if record.status_detail else ""
        raise ValueError(f"Container image '{workspace}/{name}' is {record.status}, not ready{detail}.")
    return GymEnvironmentImage.model_validate(
        {
            **environment_image.model_dump(),
            "image": record.image_ref,
            "container_image": f"{workspace}/{name}",
        }
    )
