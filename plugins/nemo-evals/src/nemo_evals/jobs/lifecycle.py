# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Classify Evals Job runner types from their stored attempt specs."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from nemo_evals.job_sources import (
    AGENT_EVAL_JOB_SOURCE,
    EVALUATE_JOB_SOURCE,
    RETRIEVE_EVAL_JOB_SOURCE,
    TASK_JOB_SOURCE,
)
from nemo_helix_plugin.jobs.lifecycle import JobRunnerClassifier


class EvalRunner(StrEnum):
    GYM = "gym"
    HARBOR = "harbor"
    OTHER = "other"
    UNKNOWN = "unknown"


_FIXED_RUNNERS = {
    EVALUATE_JOB_SOURCE: EvalRunner.OTHER,
    RETRIEVE_EVAL_JOB_SOURCE: EvalRunner.OTHER,
    TASK_JOB_SOURCE: EvalRunner.HARBOR,
}


def _classify_runner(source: str, spec: Mapping[str, Any]) -> EvalRunner:
    if source != AGENT_EVAL_JOB_SOURCE:
        return _FIXED_RUNNERS[source]

    target = spec.get("target")
    kind = target.get("kind") if isinstance(target, dict) else None
    match kind:
        case "gym":
            return EvalRunner.GYM
        case "harbor":
            return EvalRunner.HARBOR
        case "model" | "agent" | "fabric":
            return EvalRunner.OTHER

    if target is None and (isinstance(spec.get("trials"), list) or isinstance(spec.get("frozen_tasks"), dict)):
        return EvalRunner.OTHER
    return EvalRunner.UNKNOWN


JOB_RUNNER_CLASSIFIER = JobRunnerClassifier(
    sources=frozenset({AGENT_EVAL_JOB_SOURCE, *_FIXED_RUNNERS}),
    classify=_classify_runner,
)
