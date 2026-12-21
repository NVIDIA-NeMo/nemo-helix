# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The small cluster surface the controller needs. Tests supply a fake."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from config import PodSize, Step
from pydantic import JsonValue


class ClusterWriteError(RuntimeError):
    """A fileset write failed. Local records stay the source of truth."""


@dataclass(frozen=True)
class JobView:
    name: str
    status: str


class Cluster(Protocol):
    def create_job(
        self,
        name: str,
        environment: dict[str, str],
        pod: PodSize,
        profile_name: str,
        provider: str = "cpu",
        image: str | None = None,
    ) -> bool:
        """Submit one job. Return False when the platform refuses it."""

    def jobs(self, prefix: str) -> list[JobView]:
        """Jobs whose names start with ``prefix``."""

    def cancel(self, name: str) -> None:
        """Ask the platform to stop a non-terminal job."""

    def delete(self, name: str) -> None:
        """Delete one terminal job."""

    def read_result(self, name: str) -> bytes | None:
        """Return the ``service-stress`` artifact, or None when it is absent."""

    def diagnose(self, name: str) -> dict[str, object]:
        """Platform error messages and a log tail for a job that produced no result."""

    def write_file(self, path: str, data: bytes) -> None:
        """Copy one object into the run fileset."""

    def read_file(self, path: str) -> bytes | None:
        """Return one fileset object, or None when it is absent."""

    def remove_prefix(self, prefix: str) -> None:
        """Delete fileset objects under ``prefix`` and keep the fileset."""


class GymCluster(Cluster, Protocol):
    def prepare_gym_model(self, step: Step, *, mock_prefix: str) -> tuple[str, str]:
        """Ensure the step's Gym model is ready and return ``(model_workspace, model_name)``."""

    def create_gym_job(
        self,
        name: str,
        spec: dict[str, object],
        profile_name: str,
        custom_fields: dict[str, JsonValue],
    ) -> bool:
        """Submit one agent-evaluate Gym job. Return False on explicit 4xx refusal."""

    def gym_jobs(self, prefix: str) -> list[JobView]:
        """Agent-evaluate jobs for this run whose names start with ``prefix``."""

    def cancel_gym_job(self, name: str) -> None:
        """Ask the platform to stop a non-terminal agent-evaluate job."""

    def delete_gym_job(self, name: str) -> None:
        """Delete one terminal agent-evaluate job."""

    def read_gym_result(self, name: str) -> bytes | None:
        """Return ``agent-eval-results`` archive bytes, or None when absent."""

    def diagnose_gym_job(self, name: str) -> dict[str, object]:
        """Platform error messages and a log tail for a Gym job."""
