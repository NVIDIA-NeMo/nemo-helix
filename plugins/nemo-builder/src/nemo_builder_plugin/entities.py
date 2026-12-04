# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``ContainerImage``: one row per image a build publishes.

The builder writes a row ``pending`` when the build is submitted. It becomes ``ready`` when the image's push step
has pushed and signed the image and completes it, or ``failed`` when the submit is refused, or once its job is found
to have ended without completing it (see ``settle``). The builder never changes a row after that, but it isn't the
only way to write one: see the README's Security limitations.

``queued`` is deprecated: 0.10's builder wrote it when it queued a build itself (see :class:`QueuedBuild`). Rows it
left ``queued`` are settled as ``pending`` ones are; nothing writes it any more.
"""

from __future__ import annotations

from typing import Literal

from nemo_builder_plugin.identity import DIGEST_PATTERN
from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.refs import ENTITY_REF_PATTERN
from pydantic import BaseModel, Field, computed_field

#: The entity store filters JSON integers as int64, so a larger revision would be stored but never found.
MAX_REVISION = 2**63 - 1


class UpstreamImage(BaseModel):
    """The published image a copy came from, resolved when the build was submitted."""

    image: str = Field(
        description="The image as the request named it, fully qualified: `docker.io/library/ubuntu:24.04`."
    )
    manifest_digest: str = Field(
        pattern=DIGEST_PATTERN,
        description="The manifest for the spec's platform that `image` named at submit. The copy's digest equals it.",
    )


class Provenance(BaseModel):
    """The build that produces the image, written at submit."""

    build_set: str = Field(description="The `BuildSet.name` this row came from.")
    revision: int = Field(ge=1, le=MAX_REVISION, description="The `BuildSet.revision` this row came from.")
    spec: str | None = Field(
        default=None, description="The `BuildSpec.name` this row came from, or None for the set's unnamed spec."
    )
    job: str = Field(pattern=ENTITY_REF_PATTERN, description="`<workspace>/<name>` of the build job.")
    request_digest: str = Field(
        pattern=DIGEST_PATTERN,
        description=(
            "sha256 of the canonical JSON of the `BuildSet`. Tells a retry of the same request from a "
            "different request that reuses its revision. Every signature carries it."
        ),
    )
    upstream: UpstreamImage | None = Field(default=None, description="For a copy, the image it copies.")


class ImageRuntimeConfig(BaseModel):
    """How the image starts by default, from its image config, including what it inherits from its base image.

    A runtime that replaces the container's entrypoint, such as OpenSandbox, reads this to start the image's own.
    """

    entrypoint: list[str] | None = Field(
        default=None, max_length=256, description="The image's `ENTRYPOINT`, or None when it has none."
    )
    cmd: list[str] | None = Field(
        default=None,
        max_length=256,
        description="The image's `CMD`: the default arguments to its `ENTRYPOINT`, or None when it has none.",
    )
    working_dir: str | None = Field(
        default=None, max_length=4096, description="The image's `WORKDIR`, or None when it sets none."
    )
    user: str | None = Field(
        default=None,
        max_length=256,
        description=(
            "The image's `USER`, as `name`, `uid` or either with `:group`; an empty string when it sets none, so it "
            "runs as root. None when Builder didn't record it, as for an image it built before it started to."
        ),
    )


class ContainerImage(NemoEntity, entity_type="container_image"):
    """One image. ``name`` is ``<set>-<revision>.<spec>``, or ``<set>-<revision>`` for the set's unnamed spec."""

    # `queued`: deprecated, only on rows 0.10's builder wrote.
    status: Literal["queued", "pending", "ready", "failed"] = "pending"
    status_detail: str | None = None

    registry: str = Field(description="Registry host the image is published to.")
    repository: str = Field(description="Repository path within the registry.")
    provenance: Provenance
    labels: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The `labels` of the `BuildSpec` this row came from, written at submit: what the image was built as. "
            "Empty when the spec set none, and on a row written before Builder recorded them."
        ),
    )

    # Written once, when the row becomes `ready`.
    digest: str | None = Field(
        default=None,
        pattern=DIGEST_PATTERN,
        description="The manifest digest the push step pushed under the system tag, and signed.",
    )
    runtime_config: ImageRuntimeConfig | None = Field(
        default=None,
        description=(
            "How the image starts by default, read from its config when it became `ready`. None for an image "
            "completed before Builder recorded it, or whose config couldn't be read."
        ),
    )

    # In every response, but never stored: the entity store writes a row without its computed fields.
    @computed_field(
        description="`<registry>/<repository>@<digest>`, the reference to pin, once the row is `ready`.",
        json_schema_extra={"nullable": True},
    )
    @property
    def image_ref(self) -> str | None:
        if self.digest is None:
            return None
        return f"{self.registry}/{self.repository}@{self.digest}"


class QueuedBuild(NemoEntity, entity_type="builder_queued_build"):
    """Deprecated: a build 0.10's builder queued itself, until its queue controller created the job.

    Nothing writes one any more. ``builder-settle`` deletes the ones 0.10 left, since each holds its submitter's
    principal; their images settle as any others do. Its fields are left out: nothing reads them.
    """
