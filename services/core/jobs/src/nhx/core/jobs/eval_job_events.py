# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator-facing events for executable NeMo Evals Jobs."""

import json
import logging
from time import time_ns
from typing import Literal

from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability.structured_logging import get_otel_event_logger
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from opentelemetry._logs import SeverityNumber

logger = logging.getLogger(__name__)

_EVENT_NAME = "nhx.evals.job.lifecycle"
_EvalRunner = Literal["gym", "harbor", "other", "unknown"]


def _runner(source: str, attempt: HelixJobAttempt) -> _EvalRunner | None:
    # These source values classify telemetry. They are user-settable Job fields.
    match source:
        case "evals.harbor-task":
            return "harbor"
        case "nemo-evals" | "nemo-evals.retrieve-eval":
            return "other"
        case "nemo-evals.agent-evaluate":
            target = attempt.spec.get("target")
            kind = target.get("kind") if isinstance(target, dict) else None
            match kind:
                case "gym":
                    return "gym"
                case "harbor":
                    return "harbor"
                case "model" | "agent" | "fabric":
                    return "other"
            if target is None and (
                isinstance(attempt.spec.get("trials"), list) or isinstance(attempt.spec.get("frozen_tasks"), dict)
            ):
                return "other"
            return "unknown"
        case _:
            return None


def emit_eval_job_lifecycle(job: HelixJob, attempt: HelixJobAttempt) -> None:
    """Report a persisted Job transition for distinct-Job analysis over event history."""
    status = job.status
    if status is None or not (
        status.is_terminal()
        or status == HelixJobStatus.ACTIVE
        or (status == HelixJobStatus.CREATED and attempt.seq > 0)
    ):
        return
    runner = _runner(job.source, attempt)
    if runner is None:
        return

    try:
        otel_logger = get_otel_event_logger(__name__)
        if otel_logger is None:
            return
        otel_logger.emit(
            timestamp=time_ns(),
            severity_number=SeverityNumber.INFO,
            severity_text="INFO",
            event_name=_EVENT_NAME,
            body=json.dumps(
                {
                    "event": _EVENT_NAME,
                    "job_id": job.id,
                    "attempt_seq": attempt.seq,
                    "runner": runner,
                    "status": status.value,
                },
                separators=(",", ":"),
            ),
        )
    except Exception:
        logger.debug("Could not emit Evals Job lifecycle event")
