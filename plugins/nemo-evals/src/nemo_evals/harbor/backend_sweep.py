# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Delete a task Job's sandboxes on a sandbox backend by their labels, whichever process created them.

A trial deletes its own sandbox when it stops, but a task Job whose pod is killed, or whose delete fails, leaves its
sandboxes running until the backend's lifetime for them runs out. The task Job therefore sweeps its task's labels
itself, as the sandboxed Gym job does:

- Before Harbor starts, every sandbox of the task: what an earlier attempt left when its pod was killed. This
  attempt hasn't created any yet.
- When Harbor is done, only this attempt's sandboxes: what a failed delete left. A rerun of the task may already be
  running its own. This sweep also runs when the Job is told to stop, since the task runner turns SIGTERM into
  ``SystemExit`` and the process unwinds through it.

A sandbox the sweeps miss is still bounded: every one has the run's deadline as its lifetime.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Mapping
from typing import Any

from nhx_sandbox.backends.registry import create_backend

logger = logging.getLogger(__name__)

#: How long one sweep may take. The sweep after Harbor also runs when the pod is told to stop, so it aims to fit in
#: Kubernetes' default 30 s grace period after Harbor stops its trials. What it misses ends with the run's deadline.
SWEEP_TIMEOUT_S = 20.0


async def _delete_labelled(
    backend_name: str, options: Mapping[str, Any], labels: Mapping[str, str], abandoned: threading.Event
) -> list[str]:
    """Delete every sandbox carrying ``labels``, all at once, and return the names of those deleted.

    Two things keep it from deleting a sandbox that isn't one of these leftovers:

    - Only a sandbox whose own labels show all of ``labels`` is deleted. A backend may match more loosely, such as
      on labels encoded in a name, and a near match can be another task's or another attempt's sandbox.
    - Nothing is deleted once the caller has stopped waiting (``abandoned``), since it has moved on and the next
      attempt may have created a sandbox with these labels. A list that finished before then can't include it.

    A delete that fails is logged and skipped, so one stuck sandbox doesn't keep the rest alive.
    """
    backend = await create_backend(backend_name, options)
    try:
        listed = await backend.list_sandboxes(labels)
        if abandoned.is_set():
            logger.warning(
                "Deleting none of the %s sandboxes labelled %s: the sweep ran out of time", backend_name, dict(labels)
            )
            return []

        found = []
        for info in listed:
            if labels.items() <= info.labels.items():
                found.append(info)
            else:
                logger.warning(
                    "Not deleting sandbox %s: its labels %s lack some of %s", info.ref.name, info.labels, dict(labels)
                )
        outcomes = await asyncio.gather(*(backend.delete(info.ref) for info in found), return_exceptions=True)
    finally:
        await backend.aclose()

    deleted: list[str] = []
    for info, outcome in zip(found, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            logger.warning("Could not delete sandbox %s: %s", info.ref.name, outcome)
        else:
            deleted.append(info.ref.name)
    return deleted


def delete_labelled_sandboxes(
    backend_name: str, options: Mapping[str, Any], labels: Mapping[str, str], *, timeout_s: float = SWEEP_TIMEOUT_S
) -> list[str]:
    """Delete every sandbox on the backend carrying all of ``labels``, and return the names of those deleted.

    It runs from cleanup paths, where an error would hide the one that matters, so once it starts it never raises:
    a failure is logged, and the sandboxes are left to end with their lifetime.

    It runs on its own event loop in a daemon thread, for two reasons: it works from code that's already inside an
    event loop, and a sweep that hangs past ``timeout_s`` is abandoned instead of holding up the process's exit.

    Raises:
        ValueError: ``labels`` is empty, which would match every sandbox the backend can see.
    """
    if not labels:
        raise ValueError("a sandbox sweep needs labels, or it would delete every sandbox")
    # The worker may still be running after the caller has moved on, so it gets its own copy to list and filter by.
    labels = dict(labels)

    # The worker thread leaves its result, or its error, here, and deletes nothing once the caller stops waiting.
    outcome: list[list[str] | Exception] = []
    abandoned = threading.Event()

    def sweep() -> None:
        """Run the deletes on this thread's own event loop, keeping any error for the caller to log."""
        try:
            outcome.append(asyncio.run(_delete_labelled(backend_name, options, labels, abandoned)))
        except Exception as exc:
            outcome.append(exc)

    worker = threading.Thread(target=sweep, name="sandbox-sweep", daemon=True)
    worker.start()
    worker.join(timeout_s)
    abandoned.set()

    if not outcome:
        logger.warning(
            "Could not sweep the %s sandboxes labelled %s: no answer in %ss", backend_name, dict(labels), timeout_s
        )
        return []

    result = outcome[0]
    if isinstance(result, Exception):
        logger.warning("Could not sweep the %s sandboxes labelled %s: %s", backend_name, dict(labels), result)
        return []

    if result:
        logger.info("Deleted %d leftover %s sandbox(es) labelled %s", len(result), backend_name, dict(labels))
    return result
