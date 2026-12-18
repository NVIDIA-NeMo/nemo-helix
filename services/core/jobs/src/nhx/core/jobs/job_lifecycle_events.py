# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export lifecycle events for Jobs with verified submission attribution."""

import json
import logging
from time import time_ns

from nemo_helix_plugin.jobs.lifecycle import JobAttribution
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability.structured_logging import get_otel_event_logger
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from opentelemetry._logs import SeverityNumber

logger = logging.getLogger(__name__)


def emit_job_lifecycle_event(
    job: HelixJob, attempt: HelixJobAttempt, *, previous_attribution: JobAttribution | None = None
) -> None:
    """Report a persisted Job transition for distinct-Job analysis over event history.

    Consumers can order transitions for a Job by its persisted version. Job
    updates that do not emit lifecycle events can leave gaps between versions.
    """
    status = job.status
    attribution = attempt.submission_attribution
    if attribution is None and status == HelixJobStatus.CREATED:
        # Reopen the prior outcome even if the replacement definition cannot be attributed.
        attribution = previous_attribution
    if (
        attribution is None
        or status is None
        or not (
            status.is_terminal()
            or status == HelixJobStatus.ACTIVE
            or (status == HelixJobStatus.CREATED and attempt.seq > 0)
        )
    ):
        return

    try:
        otel_logger = get_otel_event_logger(__name__)
        if otel_logger is None:
            return
        event_name = f"nhx.{attribution.plugin}.job.lifecycle"
        otel_logger.emit(
            timestamp=time_ns(),
            severity_number=SeverityNumber.INFO,
            severity_text="INFO",
            event_name=event_name,
            body=json.dumps(
                {
                    "event": event_name,
                    "job_id": job.id,
                    "job_version": job.db_version,
                    "workspace": attempt.workspace,
                    "attempt_id": attempt.id,
                    "attempt_seq": attempt.seq,
                    "status": status.value,
                    **attribution.model_dump(exclude_none=True),
                },
                separators=(",", ":"),
            ),
        )
    except Exception:
        logger.debug("Could not emit Job lifecycle event")
