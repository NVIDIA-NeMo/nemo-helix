# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Map a parsed :class:`ComposeTask` to the generic ``SandboxServices`` a sandbox backend takes.

This is the backend counterpart of :func:`~nemo_evals.harbor.compose.spec.to_compose_services`, which targets
OpenSandbox's pod spec. ``SandboxServices`` describes helpers in plain terms (roles, commands, environment, ports,
readiness, shared volumes, shared memory). What Compose asks for that it has no place for is refused here, before
anything is built, rather than dropped, since a task that depends on it would score differently. The exceptions are
what a backend decides for itself: a helper's CPU and memory, a healthcheck's timing, and where a tmpfs lives. Those
are accepted with a notice.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from nemo_evals.harbor.compose.models import (
    ComposeBuild,
    ComposeError,
    ComposeImage,
    ComposeService,
    ComposeTask,
    ComposeTmpfs,
    ComposeVolumeMount,
)
from nemo_evals.harbor.compose.spec import validation_detail
from nhx_sandbox.core.backend import SandboxServices, ServiceVolumeMount
from nhx_sandbox.harbor_opensandbox_services import MAIN_SERVICE, quantity_value
from pydantic import ValidationError

# The digest that stands in for a built service's image before the image exists.
_PLACEHOLDER_DIGEST = "sha256:" + "0" * 64
_MIB = Decimal(2**20)


def to_sandbox_services(task: ComposeTask, images: Mapping[str, str] | None = None) -> SandboxServices:
    """Translate a parsed compose file into the helpers of a sandbox backend's multi-container sandbox.

    Args:
        task: The compose file as :func:`~nemo_evals.harbor.compose.parser.parse_compose` reads it, with
            ``read_entrypoint=False``: only an ``entrypoint`` the compose file sets on ``main`` counts.
        images: A full image reference per service, such as a digest-pinned one. A published image without an
            entry runs by its normalized tag; a built service needs one.

    Raises:
        ComposeError: ``main`` or a service asks for something the spec can't carry, a service has no image, or
            the spec breaks a rule of ``SandboxServices``.
    """
    _check_main(task)
    _check_shared_ports(task)

    # Each tmpfs becomes a volume of its own, declared next to the compose file's named volumes.
    volumes = list(task.volumes)
    tmpfs_mounts = {
        container: [_tmpfs_volume(container, index, mount, volumes, task) for index, mount in enumerate(tmpfs)]
        for container, tmpfs in _tmpfs_by_container(task)
    }
    volumes += [mount.volume for mounts in tmpfs_mounts.values() for mount in mounts]

    main = task.main
    spec = {
        "volumes": volumes,
        "services": [
            _helper(name, service, images or {}, tmpfs_mounts[name], task.compose_path)
            for name, service in task.services.items()
        ],
        "main_env": dict(main.env),
        "main_volume_mounts": [*map(_mount, main.volume_mounts), *tmpfs_mounts[MAIN_SERVICE]],
        "main_readiness": list(main.readiness.exec_) if main.readiness is not None else None,
    }
    # Validated as a whole, so an error names the service by its compose name (see `validation_detail`).
    try:
        return SandboxServices.model_validate(spec)
    except ValidationError as error:
        raise ComposeError(
            "compose_unsupported", validation_detail(error, list(task.services)), compose_path=task.compose_path
        ) from error


def check_sandbox_services_task(task: ComposeTask) -> SandboxServices:
    """Map a parsed task with a placeholder for each image still to be built, to refuse it at submit.

    Raises:
        ComposeError: The task can't run on a sandbox backend.
    """
    images = {
        name: f"registry.invalid/{name}@{_PLACEHOLDER_DIGEST}"
        for name, service in task.services.items()
        if isinstance(service.source, ComposeBuild)
    }
    return to_sandbox_services(task, images)


def sandbox_services_notices(task: ComposeTask) -> list[str]:
    """What a sandbox backend does differently from Compose without refusing the task, for submit to show."""
    notices = []
    for name, service in task.services.items():
        if service.limits or service.requests:
            notices.append(
                f"compose service {name}'s CPU and memory settings are not applied: the sandbox backend sizes its "
                "helper containers itself"
            )
        # A `run_once` service's healthcheck is dropped anyway: its dependents wait for it to exit.
        if service.readiness is not None and service.role != "run_once":
            notices.append(
                f"compose service {name}'s healthcheck runs on the sandbox backend's own schedule: its start_period, "
                "interval and retries are not applied"
            )
    for name, tmpfs in _tmpfs_by_container(task):
        if tmpfs:
            paths = ", ".join(mount.mount_path for mount in tmpfs)
            notices.append(
                f"{name}'s tmpfs at {paths} becomes a volume of the sandbox backend, which may not be memory-backed "
                "and doesn't keep a size limit"
            )
    return notices


def _check_main(task: ComposeTask) -> None:
    """Raise for what the compose file sets on ``main`` that a backend's idle ``main`` can't carry.

    A backend starts ``main`` idle and runs Harbor's commands in it, so ``main``'s own start command, entrypoint and
    working directory never take effect. The interface has no field for ``main``'s restrictions or added
    capabilities, so those can't be applied either.
    """
    main = task.main
    unsupported = []
    if main.command:
        unsupported.append(f"services.{MAIN_SERVICE}.command")
    if main.entrypoint:
        unsupported.append(f"services.{MAIN_SERVICE}.entrypoint")
    if main.working_dir:
        unsupported.append(f"services.{MAIN_SERVICE}.working_dir")
    if main.add_capabilities:
        unsupported.append(f"services.{MAIN_SERVICE}.cap_add")
    if main.security is not None:
        unsupported.append(f"services.{MAIN_SERVICE}: user, read_only, cap_drop or security_opt")
    if unsupported:
        raise ComposeError(
            "compose_unsupported",
            "a sandbox backend starts main idle under its own settings, so main's start command, entrypoint, "
            "working directory, added capabilities and restrictions can't be applied",
            compose_path=task.compose_path,
            paths=tuple(unsupported),
        )


def _check_shared_ports(task: ComposeTask) -> None:
    """Raise if ``main`` and a service listen on the same port: the sandbox's containers share one network.

    ``SandboxServices`` refuses two services on one port itself, but it never sees ``main``'s ports.
    """
    service_ports = {port.port for service in task.services.values() for port in service.ports}
    if shared := [
        f"{MAIN_SERVICE}.{port.source} = {port.port}" for port in task.main.ports if port.port in service_ports
    ]:
        raise ComposeError(
            "compose_unsupported",
            "`main` and a service use the same port; every container in the sandbox shares one network",
            compose_path=task.compose_path,
            paths=tuple(shared),
        )


def _tmpfs_by_container(task: ComposeTask) -> list[tuple[str, list[ComposeTmpfs]]]:
    """Each container's ``tmpfs`` entries, ``main`` first, then the services in compose order."""
    return [(MAIN_SERVICE, task.main.tmpfs), *((name, service.tmpfs) for name, service in task.services.items())]


def _tmpfs_volume(
    container: str, index: int, mount: ComposeTmpfs, declared: list[str], task: ComposeTask
) -> ServiceVolumeMount:
    """A fresh volume for one ``tmpfs`` entry, mounted where the tmpfs would be; refused if its name is taken.

    A volume starts empty, as a tmpfs does, so what the task sees there is the same.
    """
    name = f"{container}-tmpfs-{index}"
    if name in declared:
        raise ComposeError(
            "compose_invalid",
            "this volume name is reserved for a tmpfs on a sandbox backend",
            compose_path=task.compose_path,
            paths=(f"volumes.{name}",),
        )
    return ServiceVolumeMount(volume=name, path=mount.mount_path)


def _mount(mount: ComposeVolumeMount) -> ServiceVolumeMount:
    """A compose volume mount as the generic spec's, by the volume's compose name."""
    return ServiceVolumeMount(volume=mount.name, path=mount.mount_path, read_only=mount.read_only)


def _helper(
    name: str,
    service: ComposeService,
    images: Mapping[str, str],
    tmpfs_mounts: list[ServiceVolumeMount],
    compose_path: str,
) -> dict[str, Any]:
    """One service as the plain data of a ``HelperService``, on the image ``images`` names for it.

    Values are passed as Compose has them: a backend runs them without the ``$`` expansion Kubernetes applies.

    Raises:
        ComposeError: The service sets restrictions, or is built from the archive and ``images`` has no image for it.
    """
    if service.security is not None:
        raise ComposeError(
            "compose_unsupported",
            "a sandbox backend runs helpers under its own settings, so a service's restrictions can't be applied",
            compose_path=compose_path,
            paths=(f"services.{name}: user, read_only, cap_drop or security_opt",),
        )

    # A `run_once` service's dependents wait for it to finish, not for a readiness check.
    readiness = service.readiness if service.role != "run_once" else None
    return {
        "name": name,
        "image": _helper_image(name, service, images, compose_path),
        "role": service.role,
        "command": service.command,
        "args": service.args,
        "env": dict(service.env),
        "ports": [port.port for port in service.ports],
        "readiness": list(readiness.exec_) if readiness is not None else None,
        "volume_mounts": [*map(_mount, service.volume_mounts), *tmpfs_mounts],
        # Rounded up, so the helper never gets less shared memory than Compose would give it.
        "shm_size_mib": math.ceil(quantity_value(service.shm_size) / _MIB) if service.shm_size is not None else None,
    }


def _helper_image(name: str, service: ComposeService, images: Mapping[str, str], compose_path: str) -> str:
    """The image a service runs on: the prepared one (pinned by digest) when there is one, else its published tag.

    Raises:
        ComposeError: The service is built from the archive and ``images`` has no image for it.
    """
    if name in images:
        return images[name]
    if isinstance(service.source, ComposeImage):
        return service.source.reference
    raise ComposeError(
        "compose_build_not_prepared",
        f"service {name} is built from {service.source.context_path}; its image hasn't been built",
        compose_path=compose_path,
    )
