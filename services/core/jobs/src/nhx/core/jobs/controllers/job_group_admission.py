# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import threading
import weakref

from nemo_helix_plugin.client.errors import ConflictError, NemoClientError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext
from nhx.common.entities import EntityNotFoundError, SyncEntityClient
from nhx.core.jobs.controllers.backends.exceptions import AdmissionDeferred
from nhx.core.jobs.entities import HelixJob
from pydantic import ValidationError


class JobGroupAdmissionDeferred(AdmissionDeferred):
    """A Step did not pass the JobGroup admission check."""


class _GroupLock:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


class JobGroupAdmission:
    def __init__(self, store: SyncEntityClient, jobs: JobsClient) -> None:
        self._store = store
        self._jobs = jobs
        self._locks_guard = threading.Lock()
        self._group_locks: weakref.WeakValueDictionary[tuple[str, str], _GroupLock] = weakref.WeakValueDictionary()

    def _group_lock(self, workspace: str, group: str) -> _GroupLock:
        key = (workspace, group)
        with self._locks_guard:
            entry = self._group_locks.get(key)
            if entry is None:
                entry = _GroupLock()
                self._group_locks[key] = entry
            return entry

    def reserve(self, step: HelixJobStepWithContext, *, job_id: str, current_attempt_id: str | None) -> None:
        try:
            job = self._store.get_by_id(HelixJob, job_id)
            if job.parent is None:
                return
            if step.attempt_id is None or step.attempt_id != current_attempt_id:
                raise JobGroupAdmissionDeferred("The Attempt is no longer current")
            group_lock = self._group_lock(step.workspace, job.parent)
            with group_lock.lock:
                self._jobs.admit_job_group_attempt(group=job.parent, attempt=step.attempt_id, workspace=step.workspace)
        except ConflictError as exc:
            raise JobGroupAdmissionDeferred(str(exc)) from exc
        except (EntityNotFoundError, NemoClientError, ValidationError) as exc:
            raise JobGroupAdmissionDeferred("Could not confirm JobGroup admission; will retry") from exc
