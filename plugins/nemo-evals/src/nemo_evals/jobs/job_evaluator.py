# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SDK evaluator a job scores with, apart from ``jobs.utils`` because its backend loads pyarrow."""

from collections.abc import Iterable

from nemo_evals.jobs.secret_env import JobSecretResolver
from nhx_evals_sdk import Evaluator
from nhx_evals_sdk.execution.backends.local.backend import LocalBackend, RowHeaders


def job_evaluator(secret_refs: Iterable[tuple[str, str]], *, row_headers: RowHeaders | None = None) -> Evaluator:
    """An SDK ``Evaluator`` for code running inside a job.

    Args:
        secret_refs: The ``(env_name, secret_name)`` pairs the job's compiler injected.
        row_headers: Builds extra request headers for each dataset row sent to an agent.
    """
    backend = LocalBackend()
    backend.secret_resolver = JobSecretResolver(secret_refs)
    backend.row_headers = row_headers
    return Evaluator(backend)
