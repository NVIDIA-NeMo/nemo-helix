# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


class FailedToScheduleError(Exception):
    """Exception raised when a job fails to be scheduled."""

    def __init__(self, message, error_details: dict | None = None) -> None:
        super().__init__(message)
        self.error_details = error_details


class ResourceAllocationError(Exception):
    """Exception raised when a resource allocation fails."""

    def __init__(self, message: str = "Failed to allocate resource"):
        super().__init__(message)
        self.message = message


class SchedulingDeferred(Exception):
    """Exception raised when a backend has no immediate capacity to accept a step."""

    def __init__(self, message: str = "Scheduling deferred"):
        super().__init__(message)
        self.message = message


class AdmissionDeferred(SchedulingDeferred):
    """Exception raised when admission control does not admit a step; the step is queued."""


class JobStorageError(Exception):
    """Exception raised when there's an issue with job storage."""


class ExecutionProfileConfigError(ValueError):
    """Raised when an execution profile's own configuration is invalid.

    This is operator data, not a bug in the backend: a malformed ``policy_path``
    file, an unknown enum value, or a config key the profile schema rejects. It is
    reported against the profile that carries it, and the registry skips that
    profile instead of taking the whole jobs controller down with it.

    Subclasses ``ValueError`` so callers that already catch ``ValueError`` keep
    working.
    """
