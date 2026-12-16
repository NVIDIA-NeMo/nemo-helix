# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export lifecycle events for Jobs with a plugin runner classifier."""

import json
import logging
from copy import deepcopy
from enum import StrEnum
from time import time_ns

from nemo_helix_plugin.discovery import discover_job_runner_classifiers
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability.structured_logging import get_otel_event_logger
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from opentelemetry._logs import SeverityNumber

logger = logging.getLogger(__name__)


def emit_job_lifecycle_event(job: HelixJob, attempt: HelixJobAttempt) -> None:
    """Report a persisted Job transition for distinct-Job analysis over event history."""
    status = job.status
    if status is None or not (
        status.is_terminal()
        or status == HelixJobStatus.ACTIVE
        or (status == HelixJobStatus.CREATED and attempt.seq > 0)
    ):
        return

    try:
        otel_logger = get_otel_event_logger(__name__)
        if otel_logger is None:
            return
        contribution = discover_job_runner_classifiers().get(job.source)
        if contribution is None:
            return
        plugin, classifier = contribution
        # Keep plugin code from modifying the spec that Jobs persists.
        runner = classifier.classify(job.source, deepcopy(attempt.spec))
        if not isinstance(runner, StrEnum):
            raise TypeError("A Job runner classifier must return a StrEnum")
        event_name = f"nhx.{plugin}.job.lifecycle"
        otel_logger.emit(
            timestamp=time_ns(),
            severity_number=SeverityNumber.INFO,
            severity_text="INFO",
            event_name=event_name,
            body=json.dumps(
                {
                    "event": event_name,
                    "job_id": job.id,
                    "attempt_seq": attempt.seq,
                    "runner": runner.value,
                    "status": status.value,
                },
                separators=(",", ":"),
            ),
        )
    except Exception:
        logger.debug("Could not emit Job lifecycle event")
