# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Attempt-scoped workflow controls used by the interactive watcher."""

from enum import Enum
from uuid import uuid4

from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.types import HelixJobStatusUpdateRequest, JobStatusDetailsUpdate
from nemo_helix_plugin.jobs.workflows import WorkflowInvalidation


class WatchAction(str, Enum):
    INVALIDATE_NODE = "invalidate_node"
    CANCEL_NODE = "cancel_node"
    PAUSE_ATTEMPT = "pause_attempt"
    RESUME_ATTEMPT = "resume_attempt"
    CANCEL_ATTEMPT = "cancel_attempt"


class DagWatchActions:
    def __init__(self, client: AsyncJobsClient, *, workspace: str, job: str, attempt: str) -> None:
        self.client = client
        self.workspace = workspace
        self.job = job
        self.attempt = attempt

    async def perform(self, action: WatchAction, node: str) -> str:
        attempt = (
            await self.client.get_job_attempt(workspace=self.workspace, job=self.job, attempt=self.attempt)
        ).data()
        if attempt.status.is_terminal():
            raise ValueError("This Attempt is terminal; open a new watch after starting another Attempt")
        workflow = attempt.platform_spec.workflow
        if workflow is None:
            raise ValueError("Workflow controls require a DAG Attempt")
        if action in {WatchAction.INVALIDATE_NODE, WatchAction.CANCEL_NODE}:
            if node not in {step.name for step in attempt.platform_spec.steps}:
                raise ValueError("Select a workflow node first")
            if action == WatchAction.INVALIDATE_NODE:
                if workflow.mode != "continuous":
                    raise ValueError("Node invalidation requires a continuous workflow")
                signal = WorkflowInvalidation(request_id=str(uuid4()), steps=[node])
                response = await self.client.update_job_attempt_status_details(
                    workspace=self.workspace,
                    job=self.job,
                    attempt=self.attempt,
                    body=JobStatusDetailsUpdate(root={"workflow_invalidation": signal.model_dump()}),
                )
                response.data()
                return f"Rerun requested for {node}; admitted through DAG ordering after this pass drains"
            status = (
                await self.client.get_job_status(workspace=self.workspace, name=self.job, attempt_id=self.attempt)
            ).data()
            view = (
                next((item for item in status.workflow.nodes if item.name == node), None) if status.workflow else None
            )
            if view is None or view.active_execution_id is None:
                raise ValueError(f"{node} has no active execution to cancel; use invalidate to request a run")
            step = (
                await self.client.get_attempt_step(
                    workspace=self.workspace, job=self.job, attempt=self.attempt, name=view.active_execution_id
                )
            ).data()
            if step.status.is_terminal():
                raise ValueError(f"{node}'s execution already finished; refresh and try again")
            if step.status != HelixJobStatus.CANCELLING:
                cancelled = await self.client.update_attempt_step_status(
                    workspace=self.workspace,
                    job=self.job,
                    attempt=self.attempt,
                    name=step.id,
                    body=HelixJobStatusUpdateRequest(status=HelixJobStatus.CANCELLING, expected_step_id=step.id),
                )
                cancelled.data()
            return f"Cancellation requested for {node}'s current execution"
        current = (await self.client.get_job(workspace=self.workspace, name=self.job)).data()
        if current.attempt_id != self.attempt:
            raise ValueError("The current Attempt changed; reopen watch before using workflow controls")
        if action == WatchAction.PAUSE_ATTEMPT:
            (await self.client.pause_job(workspace=self.workspace, name=self.job)).data()
            return "Workflow pause requested; stop new admission and drain admitted executions"
        if action == WatchAction.RESUME_ATTEMPT:
            (await self.client.resume_job(workspace=self.workspace, name=self.job)).data()
            return "Workflow resume requested"
        (await self.client.cancel_job(workspace=self.workspace, name=self.job)).data()
        return "Workflow cancellation requested"
