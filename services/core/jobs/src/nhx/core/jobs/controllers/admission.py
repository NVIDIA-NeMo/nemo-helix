# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from typing import Protocol

from nemo_helix_plugin.jobs.types import HelixJobStepWithContext


@dataclass(frozen=True)
class AdmissionDecision:
    """Outcome of an admission check for a ready job step.

    ``reason`` is a human-readable explanation recorded in the step's ``status_details``
    when the step is not admitted.
    """

    admitted: bool
    reason: str | None = None

    @classmethod
    def admit(cls) -> "AdmissionDecision":
        return cls(admitted=True)

    @classmethod
    def defer(cls, reason: str) -> "AdmissionDecision":
        return cls(admitted=False, reason=reason)


class AdmissionController(Protocol):
    """Decides whether a ready job step may be dispatched to a backend now.

    Called by the scheduler in round-robin user order; steps deferred by capacity may be checked again
    within the same pass if a JobGroup deferral frees a slot. A step that is not admitted is queued
    and reconsidered on a later scheduling pass.

    Implementations should return ``AdmissionDecision.defer(...)`` on transient errors rather than
    raising. If ``check`` does raise, the scheduler logs it and defers the step instead of failing it.
    """

    def check(self, step: HelixJobStepWithContext) -> AdmissionDecision: ...

    def release(self, step: HelixJobStepWithContext) -> None:
        """Undo an admitted check when group admission defers dispatch; may run on a worker thread."""
        ...


class AlwaysAdmit:
    """Admission controller that admits every step; preserves pre-queueing behavior."""

    def check(self, step: HelixJobStepWithContext) -> AdmissionDecision:
        return AdmissionDecision.admit()

    def release(self, step: HelixJobStepWithContext) -> None:
        pass
