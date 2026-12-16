# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Plugin contributions for classifying persisted Jobs for lifecycle telemetry."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


@dataclass(frozen=True)
class JobRunnerClassifier:
    """Classify a Job from its stored source and read-only attempt spec.

    Register an instance under `nemo.job_runner_classifiers` using the plugin's
    name as the entry-point key. The classifier runs in the Jobs API and returns
    a member of a fixed runner enum. Classification is for telemetry only.
    """

    sources: frozenset[str]
    classify: Callable[[str, Mapping[str, Any]], StrEnum]
