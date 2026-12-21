# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pick a task step's executor from the execution profiles the platform registered."""

from __future__ import annotations

from nemo_helix_plugin.client.adapter import client_from_platform
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import InternalServerError, NemoResponseValidationError, NemoTransportError
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    ExecutorSpec,
    SubprocessExecutionProviderSpec,
)
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError, HelixJobDependencyUnavailableError
from nemo_helix_plugin.jobs.execution_profiles import SubprocessJobExecutionProfile
from nemo_helix_plugin.jobs.image import get_qualified_image


async def resolve_task_executor(
    *,
    profile: str,
    async_sdk: AsyncNemoClient,
    image: str | None,
    entrypoint: list[str],
    command: list[str],
    step: str,
) -> ExecutorSpec:
    """Prefer a ``subprocess`` profile named *profile*, with a ``cpu`` fallback.

    A subprocess step runs in the platform host's Python environment. A CPU step runs on
    the container backend registered as ``cpu/<profile>``. When *image* is ``None``, the
    Docker and Kubernetes Jobs backends use the profile's ``default_task_image`` and fall
    back to the platform's ``nhx-tasks`` image.
    """
    try:
        profiles = (await client_from_platform(async_sdk, AsyncJobsClient).get_execution_profiles()).data()
    except (NemoTransportError, NemoResponseValidationError, InternalServerError) as exc:
        raise HelixJobDependencyUnavailableError(
            f"Unable to resolve execution profile '{profile}': the Jobs service is temporarily "
            "unavailable.  Retry the submission."
        ) from exc

    if any(
        isinstance(candidate, SubprocessJobExecutionProfile) and candidate.profile == profile for candidate in profiles
    ):
        return SubprocessExecutionProviderSpec(provider="subprocess", profile=profile, command=[*entrypoint, *command])

    if any(candidate.provider == "cpu" and candidate.profile == profile for candidate in profiles):
        return CPUExecutionProviderSpec(
            provider="cpu",
            profile=profile,
            container=ContainerSpec(
                image=get_qualified_image(image) if image is not None else None,
                entrypoint=entrypoint,
                command=command,
            ),
        )

    available = sorted({f"{candidate.provider}/{candidate.profile}" for candidate in profiles})
    raise HelixJobCompilationError(
        f"No 'subprocess' or 'cpu' execution profile named {profile!r} is registered, so the "
        f"{step} step has nowhere to run.  Available profiles: {available or ['<none>']}."
    )
