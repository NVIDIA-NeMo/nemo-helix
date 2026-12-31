# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Named executor registry for deployment backends."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self

from nemo_deployments_plugin.backends.base import DeploymentBackend, MissingBackendDependencyError
from nemo_helix_plugin.client.client import AsyncNemoClient

logger = logging.getLogger(__name__)


def _docker_backend() -> type[DeploymentBackend]:
    from nemo_deployments_plugin.backends.docker.backend import DockerDeploymentBackend

    return DockerDeploymentBackend


def _k8s_backend() -> type[DeploymentBackend]:
    from nemo_deployments_plugin.backends.k8s.backend import K8sDeploymentBackend

    return K8sDeploymentBackend


def _runai_backend() -> type[DeploymentBackend]:
    from nemo_deployments_plugin.backends.runai.backend import RunaiDeploymentBackend

    return RunaiDeploymentBackend


def _openshell_backend() -> type[DeploymentBackend]:
    from nemo_deployments_plugin.backends.openshell.backend import OpenShellDeploymentBackend

    return OpenShellDeploymentBackend


def _opensandbox_backend() -> type[DeploymentBackend]:
    from nemo_deployments_plugin.backends.opensandbox.backend import OpenSandboxDeploymentBackend

    return OpenSandboxDeploymentBackend


# Imported on use: the k8s and openshell backends pull in kubernetes and grpc.
BACKEND_LOADERS: dict[str, Callable[[], type[DeploymentBackend]]] = {
    "docker": _docker_backend,
    "k8s": _k8s_backend,
    "runai": _runai_backend,
    "openshell": _openshell_backend,
    "opensandbox": _opensandbox_backend,
}


def load_backend_class(backend: str) -> type[DeploymentBackend]:
    return BACKEND_LOADERS[backend]()


@dataclass(frozen=True)
class ExecutorSpec:
    name: str
    backend: str
    config: dict[str, Any]


@dataclass(frozen=True)
class UnavailableExecutor:
    """A configured executor that was skipped because its backend is unavailable."""

    backend: str
    reason: str


class ExecutorNotFoundError(KeyError):
    """Raised when no executor matches the requested name."""


class UnknownBackendTypeError(KeyError):
    """Raised when an executor references an unknown backend type."""


class ExecutorRegistry:
    """Maps executor names to configured DeploymentBackend singletons."""

    def __init__(
        self,
        executors: dict[str, DeploymentBackend],
        *,
        default_executor: str | None,
        unavailable: dict[str, UnavailableExecutor] | None = None,
    ) -> None:
        self._executors = executors
        self._default_executor = default_executor
        self._unavailable = unavailable or {}

    @classmethod
    def from_config(
        cls,
        client: AsyncNemoClient,
        specs: list[ExecutorSpec],
        *,
        default_executor: str | None = None,
        backend_classes: dict[str, type[DeploymentBackend]] | None = None,
    ) -> Self:
        known_backends = backend_classes.keys() if backend_classes is not None else BACKEND_LOADERS.keys()
        if len({spec.name for spec in specs}) != len(specs):
            raise ValueError("Duplicate executor names are not allowed.")
        executors: dict[str, DeploymentBackend] = {}
        unavailable: dict[str, UnavailableExecutor] = {}
        try:
            for spec in specs:
                if spec.backend not in known_backends:
                    raise UnknownBackendTypeError(f"Unknown backend type '{spec.backend}' for executor '{spec.name}'.")
                try:
                    backend_class = (
                        backend_classes[spec.backend]
                        if backend_classes is not None
                        else load_backend_class(spec.backend)
                    )
                    executors[spec.name] = backend_class(client, spec.config)
                except (MissingBackendDependencyError, ImportError) as exc:
                    # Capability missing (optional packaging extra, unreachable Docker
                    # daemon, etc.): skip just that executor so the deployments service
                    # can still boot. Remember it so resolving the name later explains
                    # the missing backend instead of looking like a typo. A configured
                    # default_executor that failed to register still fails fast below;
                    # silent clearing hid config mistakes and made debugging harder.
                    unavailable[spec.name] = UnavailableExecutor(backend=spec.backend, reason=str(exc))
                    logger.warning(
                        "Skipping executor '%s': backend '%s' is unavailable (%s)",
                        spec.name,
                        spec.backend,
                        exc,
                    )
            if default_executor and default_executor not in executors:
                default_spec = next((spec for spec in specs if spec.name == default_executor), None)
                backend_hint = (
                    f"backend '{default_spec.backend}'"
                    if default_spec is not None
                    else "its required backend capability"
                )
                raise ExecutorNotFoundError(
                    f"default_executor '{default_executor}' is not registered "
                    "(the backend is unavailable or the executor is missing from configuration). "
                    f"Configure a registered default_executor, or restore {backend_hint}."
                )
        except Exception:
            for backend in executors.values():
                backend.shutdown()
            raise
        return cls(executors, default_executor=default_executor, unavailable=unavailable)

    @classmethod
    def empty(cls) -> Self:
        """Registry with zero executors — valid at scaffold startup."""
        return cls({}, default_executor=None)

    def resolve(self, name: str | None = None) -> DeploymentBackend:
        executor_name = name or self._default_executor
        if executor_name is None:
            raise ExecutorNotFoundError("No executor specified and no default_executor configured.")
        if executor_name not in self._executors:
            skipped = self._unavailable.get(executor_name)
            if skipped is not None:
                raise ExecutorNotFoundError(
                    f"Executor '{executor_name}' is configured but its backend "
                    f"'{skipped.backend}' is unavailable: {skipped.reason}"
                )
            raise ExecutorNotFoundError(f"Executor '{executor_name}' is not registered.")
        return self._executors[executor_name]

    def shutdown_all(self) -> None:
        for name, backend in self._executors.items():
            logger.debug("Shutting down executor '%s'", name)
            backend.shutdown()

    def all_backends(self) -> list[DeploymentBackend]:
        return list(self._executors.values())

    def registered_names(self) -> list[str]:
        return list(self._executors.keys())
