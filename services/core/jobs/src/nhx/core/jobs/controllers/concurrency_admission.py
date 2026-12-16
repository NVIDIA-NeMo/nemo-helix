# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from typing import cast

from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext, ListStepsQueryParams
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nhx.common.entities import SYSTEM_WORKSPACE, SyncEntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.controllers.admission import AdmissionDecision
from nhx.core.jobs.controllers.backends import extract_provider_profile
from nhx.core.jobs.entities import JobsUserConcurrencyLimit

logger = logging.getLogger(__name__)

# A step in one of these statuses holds a concurrency slot. QUEUED/CREATED/RESUMING are waiting
# for admission and PAUSED holds no running work, so none of those count.
IN_FLIGHT_STATUSES = (
    HelixJobStatus.PENDING,
    HelixJobStatus.ACTIVE,
    HelixJobStatus.CANCELLING,
    HelixJobStatus.PAUSING,
)

ExecutorKey = tuple[str, str]

OVERRIDE_PAGE_SIZE = 1000


def quota_key(step: HelixJobStepWithContext) -> str | None:
    """The per-user quota, round-robin and metric key: the user a service acts for when the Job carries a grant.

    A Job with ``service_attributes`` was created by a platform service for a user, so it counts against
    that user, not the service's shared identity; its child Jobs (submitted under the worker's identity)
    then never share its bucket. Every other step keeps ``principal_id``. Computed from the Job's current
    auth context on every pass: replacing the spec drops the grant and moves the Job to the new
    author's bucket. Editing the description keeps the original bucket.
    """
    context = step.auth_context
    if context is None:
        return None
    if context.service_attributes:
        return context.principal_on_behalf_of or context.principal_id
    return context.principal_id


def round_robin_by_user(steps: Iterable[HelixJobStepWithContext]) -> list[HelixJobStepWithContext]:
    """Interleave steps one per user per round so no user's backlog starves the others.

    Order within a user is preserved (so FIFO ``created_at`` order holds per user), and users are
    ordered by where their first step appeared in the input. Steps without a principal share one bucket.
    """
    buckets: dict[str | None, deque[HelixJobStepWithContext]] = {}
    for step in steps:
        buckets.setdefault(quota_key(step), deque()).append(step)

    ordered: list[HelixJobStepWithContext] = []
    while buckets:
        for principal in list(buckets):
            bucket = buckets[principal]
            ordered.append(bucket.popleft())
            if not bucket:
                del buckets[principal]
    return ordered


class ConcurrencyAdmission:
    """Admits a step only if it fits under the executor, workspace and per-user limits.

    The check is point-in-time: ``begin_pass`` counts the work currently in flight once per scheduling
    pass, and ``check`` adds each step it admits to those counts so later steps in the same pass see it.
    A step that does not fit is deferred (never failed) and reconsidered on the next pass.
    """

    def __init__(
        self,
        jobs_client: JobsClient,
        workspaces_client: WorkspacesClient,
        *,
        executor_limits: Mapping[ExecutorKey, int],
        max_active_jobs_per_workspace: int,
        max_active_jobs_per_user: int,
        system_entities: SyncEntityClient | None = None,
    ) -> None:
        self._jobs = jobs_client
        self._workspaces = workspaces_client
        self._executor_limits = dict(executor_limits)
        self._workspace_default = max_active_jobs_per_workspace
        self._user_limit = max_active_jobs_per_user
        self._system_entities = system_entities
        # Per-user overrides, bulk-loaded once per pass. ``check`` only reads this dict, so a queue of
        # thousands of steps costs no per-step lookup. On a read failure the last good copy is kept.
        self._user_overrides: dict[str, int] = {}
        self._overrides_loaded = system_entities is None
        self._by_executor: Counter[ExecutorKey] = Counter()
        self._by_workspace: Counter[str] = Counter()
        self._by_user: Counter[str] = Counter()
        self._workspace_limits: dict[str, int] = {}
        self._unreadable_workspaces: set[str] = set()
        self._snapshot_ok = False

    def workspace_limit(self, workspace: str) -> int:
        """Limit for a workspace: its configured ``max_concurrent_jobs``, else the Jobs default.

        Looked up once per scheduling pass. Raises ``NemoClientError`` if the workspace cannot be read,
        so the caller can defer rather than admit past a cap it could not see.
        """
        if workspace not in self._workspace_limits:
            limits = self._workspaces.get_workspace(name=workspace).data().limits
            configured = limits.max_concurrent_jobs if limits is not None else None
            self._workspace_limits[workspace] = configured if configured is not None else self._workspace_default
        return self._workspace_limits[workspace]

    def user_limit(self, principal: str) -> int:
        """Limit for a user: their override when one exists, else the Jobs default."""
        return self._user_overrides.get(principal, self._user_limit)

    def _refresh_user_overrides(self) -> None:
        """Reload every per-user override with a paginated list. Keeps the previous copy on failure;
        until one load succeeds, ``check`` defers admission."""
        if self._system_entities is None:
            return
        overrides: dict[str, int] = {}
        page = 1
        try:
            while True:
                result = self._system_entities.list(
                    JobsUserConcurrencyLimit,
                    workspace=SYSTEM_WORKSPACE,
                    sort="name",  # unique, so paging stays stable if rows change mid-load
                    page=page,
                    page_size=OVERRIDE_PAGE_SIZE,
                )
                for entity in result.data:
                    overrides[entity.user_id] = entity.max_concurrent_jobs
                if page >= result.pagination.total_pages:
                    break
                page += 1
        except Exception:
            logger.exception("Could not read per-user concurrency overrides; using the last known values")
            return
        self._user_overrides = overrides
        self._overrides_loaded = True

    def executor_limit(self, executor: ExecutorKey) -> int | None:
        """Limit for an executor, or ``None`` when the executor is not a configured profile."""
        return self._executor_limits.get(executor)

    def begin_pass(self) -> None:
        """Snapshot current in-flight work. On failure, ``check`` defers until the next pass."""
        self._workspace_limits = {}
        self._unreadable_workspaces = set()
        self._refresh_user_overrides()
        by_executor: Counter[ExecutorKey] = Counter()
        by_workspace: Counter[str] = Counter()
        by_user: Counter[str] = Counter()
        query = cast(
            ListStepsQueryParams,
            {"filter[status]": ",".join(s.value for s in IN_FLIGHT_STATUSES)},
        )
        try:
            for step in self._jobs.list_steps(name="-", workspace="-", query_params=query).items():
                if step.step_spec is not None:
                    by_executor[extract_provider_profile(step)] += 1
                by_workspace[step.workspace] += 1
                principal = quota_key(step)
                if principal is not None:
                    by_user[principal] += 1
        except NemoClientError:
            logger.exception("Could not count in-flight job steps; deferring admission this pass")
            self._snapshot_ok = False
            return
        self._by_executor, self._by_workspace, self._by_user = by_executor, by_workspace, by_user
        self._snapshot_ok = True

    def check(self, step: HelixJobStepWithContext) -> AdmissionDecision:
        if not self._snapshot_ok:
            return AdmissionDecision.defer("Waiting for capacity: could not determine current load")
        if not self._overrides_loaded:
            # No good copy of the overrides yet (e.g. entities was down at controller start). The default could
            # admit a user past a lower override, so wait rather than guess.
            return AdmissionDecision.defer("Waiting for capacity: could not determine per-user limits")

        executor = extract_provider_profile(step)
        principal = quota_key(step)

        # A step must clear every limit; the first saturated one (executor, workspace, user) is reported.
        executor_limit = self.executor_limit(executor)
        if executor_limit is not None and self._by_executor[executor] >= executor_limit:
            return AdmissionDecision.defer(
                f"Waiting for capacity: executor {executor[0]}/{executor[1]} is at its limit "
                f"({self._by_executor[executor]}/{executor_limit} active jobs)"
            )
        unreadable = AdmissionDecision.defer(
            f"Waiting for capacity: could not determine limits for workspace '{step.workspace}'"
        )
        if step.workspace in self._unreadable_workspaces:
            return unreadable
        try:
            workspace_limit = self.workspace_limit(step.workspace)
        except NemoClientError:
            logger.exception("Could not read limits for workspace '%s'; deferring admission", step.workspace)
            self._unreadable_workspaces.add(step.workspace)
            return unreadable
        if self._by_workspace[step.workspace] >= workspace_limit:
            return AdmissionDecision.defer(
                f"Waiting for capacity: workspace '{step.workspace}' is at its limit "
                f"({self._by_workspace[step.workspace]}/{workspace_limit} active jobs)"
            )
        if principal is not None:
            user_limit = self.user_limit(principal)
            if self._by_user[principal] >= user_limit:
                kind = "their custom limit" if principal in self._user_overrides else "their limit"
                return AdmissionDecision.defer(
                    f"Waiting for capacity: user is at {kind} ({self._by_user[principal]}/{user_limit} active jobs)"
                )

        self._by_executor[executor] += 1
        self._by_workspace[step.workspace] += 1
        if principal is not None:
            self._by_user[principal] += 1
        return AdmissionDecision.admit()

    def release(self, step: HelixJobStepWithContext) -> None:
        """Undo an admission recorded in this pass before dispatch."""
        self._by_executor[extract_provider_profile(step)] -= 1
        self._by_workspace[step.workspace] -= 1
        principal = quota_key(step)
        if principal is not None:
            self._by_user[principal] -= 1
