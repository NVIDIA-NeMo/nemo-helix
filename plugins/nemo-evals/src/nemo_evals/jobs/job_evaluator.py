# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SDK evaluator a job scores with, apart from ``jobs.utils`` because its backend loads pyarrow."""

from collections.abc import Iterable

from nemo_evals.jobs.secret_env import JobSecretResolver
from nhx_evals_sdk import Evaluator
from nhx_evals_sdk.execution.backends.local.backend import LocalBackend


def job_evaluator(secret_refs: Iterable[tuple[str, str]]) -> Evaluator:
    """An SDK ``Evaluator`` for code running inside a job.

    Args:
        secret_refs: The ``(env_name, secret_name)`` pairs the job's compiler injected.
    """
    backend = LocalBackend()
    backend.secret_resolver = JobSecretResolver(secret_refs)
    return Evaluator(backend)
