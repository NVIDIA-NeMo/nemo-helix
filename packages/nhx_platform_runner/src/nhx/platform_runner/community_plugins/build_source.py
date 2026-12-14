# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve one installation's API build. Never run publisher Dockerfiles in the gateway."""

import hashlib
from collections.abc import Awaitable, Callable
from uuid import UUID

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.community_plugins.deployable import BuildSource, FilesetContext, ImageSource
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest


async def resolve_build(
    client: AsyncNemoClient, source: BuildSource, installation: UUID, download: Callable[[str, int], Awaitable[bytes]]
) -> ImageSource | None:
    try:
        from nemo_builder_plugin.client import AsyncBuilderClient
        from nemo_builder_plugin.schema import BuildSet, BuildSpec, FileSetSource
    except ModuleNotFoundError as exc:
        raise ValueError("Build sources require nemo-builder") from exc
    name = f"plugin-{installation.hex}"
    workspace = SYSTEM_WORKSPACE
    builder = AsyncBuilderClient.from_client(client)
    try:
        image = (await builder.get_container_image(workspace=workspace, name=name + "-1")).data()
    except NotFoundError:
        ctx = source.build
        if isinstance(ctx, FilesetContext):
            ref = FileSetSource(fileset=ctx.fileset)
        else:
            data = await download(ctx.url, 64 * 1024 * 1024)
            if hashlib.sha256(data).hexdigest() != ctx.sha256:
                raise ValueError("Plugin build archive failed SHA-256 verification")
            files = AsyncFilesClient.from_client(client)
            await files.create_fileset(workspace=workspace, body=CreateFilesetRequest(name=name), exist_ok=True)
            await files.upload_file(workspace=workspace, name=name, path="context.tar", content=data)
            ref = FileSetSource(fileset=name, archive="context.tar")
        build = BuildSet(name=name, revision=1, build_specs=[BuildSpec(source=ref, dockerfile=ctx.dockerfile)])
        submission = (await builder.submit_build(workspace=workspace, body=build)).data()
        if len(submission.images) != 1:
            raise ValueError("Unexpected number of plugin build outputs")
        image = submission.images[0]
    if (image.workspace, image.name, image.provenance.build_set, image.provenance.revision) != (
        workspace,
        name + "-1",
        name,
        1,
    ):
        raise ValueError("Unexpected plugin build provenance")
    if image.status == "failed":
        raise ValueError("Plugin build failed; inspect its Builder image and job")
    if image.status != "ready":
        return None
    if not image.image_ref:
        raise ValueError("Ready plugin build has no output digest")
    return ImageSource(image=image.image_ref)
