# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One controller evaluation of a workflow's immutable attempt."""

import hashlib
from datetime import datetime, timezone
from uuid import uuid4

from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import FilesetOutput
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.workflows import (
    WorkflowNodeState,
    WorkflowNodeView,
    WorkflowSignals,
    WorkflowState,
    WorkflowStepSuccess,
    WorkflowView,
    workflow_order,
)
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.core.jobs.entities import STEP_SPEC_NAME_CONFIG_KEY, HelixJob, HelixJobAttempt, HelixJobStep

WORKFLOW_REQUESTS = "_workflow_requests"
WORKFLOW_CONTROL = "_workflow_control"
WORKFLOW_INTERNAL_CANCELLATION = "_workflow_internal_cancellation"


def _execution_key(attempt_id: str, name: str, revision: str) -> str:
    return "wf-" + hashlib.sha256(f"{attempt_id}/{name}/{revision}".encode()).hexdigest()[:24]


def _workflow_blockers(attempt: HelixJobAttempt, state: WorkflowState) -> dict[str, list[str]]:
    """Walk from roots so only satisfied nodes can release their children."""
    specs = {step.name: step for step in attempt.platform_spec.steps}
    dependencies = {step.name: step.workflow_parents for step in attempt.platform_spec.steps}
    satisfied: set[str] = set()
    blocked: dict[str, list[str]] = {}
    for name in workflow_order(dependencies):
        node = state.nodes[name]
        spec = specs[name]
        filesets = node.pass_dependencies if state.pass_open else node.observed_dependencies
        blocked[name] = []
        for condition in spec.depends_on or []:
            if isinstance(condition, str):
                if condition not in satisfied:
                    blocked[name].append(condition)
            elif isinstance(condition, WorkflowStepSuccess):
                if state.nodes[condition.step_success].successful_step_id is None:
                    blocked[name].append(condition.step_success)
            elif condition.fileset_commit not in filesets:
                blocked[name].append("fileset:" + condition.fileset_commit)
        if blocked[name] or node.active_run_revision is not None:
            continue
        if state.pass_open and node.decision_pass == state.pass_number:
            # A success in this pass remains usable while newer inputs wait for the next pass.
            successful = node.last_outcome == "completed"
        else:
            successful = (
                node.successful_revision == node.pass_run_revision and node.successful_inputs == node.pass_inputs
                if state.pass_open
                else node.freshness == "clean"
            )
        if successful:
            satisfied.add(name)
    return blocked


def _has_eligible_pending(attempt: HelixJobAttempt, state: WorkflowState) -> bool:
    specs = {step.name: step for step in attempt.platform_spec.steps}
    return any(
        not blocked
        and node.inputs_available
        and (specs[name].trigger is None or bool(node.observed_inputs) or node.last_invalidation is not None)
        and node.requested_run_revision != node.last_attempted_revision
        for name, blocked in _workflow_blockers(attempt, state).items()
        for node in [state.nodes[name]]
    )


def _pass_cancelled(state: WorkflowState) -> bool:
    return any(
        node.decision_pass == state.pass_number and node.last_outcome == "cancelled" for node in state.nodes.values()
    )


def workflow_view(attempt: HelixJobAttempt) -> WorkflowView | None:
    config = attempt.platform_spec.workflow
    state = attempt.workflow_state
    if config is None or state is None:
        return None
    return WorkflowView(
        mode=config.mode,
        pass_number=state.pass_number,
        control=state.control,
        waiting_for_changes=config.mode == "continuous"
        and not attempt.status.is_terminal()
        and not state.pass_open
        and state.control == "running"
        and not _has_eligible_pending(attempt, state),
        degraded=any(
            node.last_poll_error or node.last_outcome in ("error", "cancelled") for node in state.nodes.values()
        ),
        nodes=[
            WorkflowNodeView(
                name=step.name,
                depends_on=step.depends_on or [],
                trigger=step.trigger or [],
                freshness=node.freshness,
                scheduling_state=node.scheduling_state,
                reason=node.reason,
                blocked_by=node.blocked_by,
                requested_run_revision=node.requested_run_revision,
                active_execution_id=node.active_step_id,
                latest_execution_id=node.latest_step_id,
                successful_execution_id=node.successful_step_id,
                last_outcome=node.last_outcome,
                has_pending_run=node.requested_run_revision != node.last_attempted_revision,
                last_inputs_checked_at=node.last_inputs_checked_at,
                last_poll_attempt_at=node.last_poll_attempt_at,
                last_poll_error=node.last_poll_error,
            )
            for step in attempt.platform_spec.steps
            for node in [state.nodes[step.name]]
        ],
    )


def workflow_step_held(attempt: HelixJobAttempt, step: HelixJobStep) -> bool:
    if attempt.platform_spec.workflow is None:
        return False
    state = attempt.workflow_state
    if state is None:
        return True
    name = step.config[STEP_SPEC_NAME_CONFIG_KEY]
    node = state.nodes[name]
    running = state.control == "running" and attempt.status == HelixJobStatus.ACTIVE
    draining = node.scheduling_state == "admitted" and (
        (state.control in ("running", "pausing") and attempt.status == HelixJobStatus.PAUSING)
        or (state.control == "failing" and attempt.status == HelixJobStatus.ACTIVE)
    )
    return node.active_step_id != step.id or not (running or draining)


async def reconcile_workflow(
    store: EntityClient, files: AsyncFilesClient, job: HelixJob, attempt: HelixJobAttempt
) -> HelixJobAttempt:
    config = attempt.platform_spec.workflow
    if config is None or attempt.status.is_terminal():
        return attempt
    state = attempt.workflow_state or WorkflowState(
        nodes={step.name: WorkflowNodeState() for step in attempt.platform_spec.steps}
    )
    request = attempt.status_details.get(WORKFLOW_CONTROL)
    if request == "pause":
        state.control = "pausing"
    elif request == "resume":
        state.control = "running"
        state.paused_at = None
    elif request == "cancel":
        state.control = "cancelling"
    attempt.status_details.pop(WORKFLOW_CONTROL, None)
    if state.control == "paused":
        return attempt

    now = datetime.now(timezone.utc)
    active: dict[str, HelixJobStep] = {}
    for name, node in state.nodes.items():
        if node.active_step_id is None and node.active_run_revision is not None:
            key = _execution_key(attempt.id, name, node.active_run_revision)
            try:
                step = await store.get(HelixJobStep, key, workspace=job.workspace, parent=attempt.id)
            except EntityNotFoundError:
                node.active_run_revision = None
                node.active_inputs = None
                continue
            node.active_step_id = step.id
            node.latest_step_id = step.id
            node.last_attempted_revision = node.active_run_revision
        if node.active_step_id is None:
            continue
        step = await store.get_by_id(HelixJobStep, node.active_step_id)
        if not step.status.is_terminal():
            active[name] = step
            continue
        node.active_step_id = None
        node.latest_step_id = step.id
        internal_cancellation = (
            step.status == HelixJobStatus.CANCELLED and step.status_details.get(WORKFLOW_INTERNAL_CANCELLATION) is True
        )
        if not internal_cancellation:
            node.last_outcome = (
                "completed"
                if step.status == HelixJobStatus.COMPLETED
                else "error"
                if step.status == HelixJobStatus.ERROR
                else "cancelled"
            )
            node.decision_pass = state.pass_number
        node.scheduling_state = "idle"
        node.reason = None
        if step.status == HelixJobStatus.COMPLETED:
            node.successful_inputs = node.active_inputs
            node.successful_revision = node.active_run_revision
            node.successful_step_id = step.id
        elif (
            config.mode == "run_to_completion" and step.status == HelixJobStatus.ERROR and state.control != "cancelling"
        ):
            state.control = "failing"
        node.active_run_revision = None
        node.active_inputs = None

    if state.control in ("pausing", "cancelling", "failing"):
        running = False
        for name, step in active.items():
            node = state.nodes[name]
            if step.status in (HelixJobStatus.CREATED, HelixJobStatus.QUEUED):
                if state.control in ("pausing", "failing") and node.scheduling_state == "admitted":
                    running = True
                    continue
                node.scheduling_state = "held"
                if state.control != "pausing":
                    step.status = HelixJobStatus.CANCELLED
                    step.status_details = {**step.status_details, WORKFLOW_INTERNAL_CANCELLATION: True}
                    await store.update(step)
                    node.active_step_id = None
                    node.active_run_revision = None
                    node.active_inputs = None
                continue
            running = True
            if state.control == "cancelling" and step.status != HelixJobStatus.CANCELLING:
                step.status = HelixJobStatus.CANCELLING
                await store.update(step)
        if not running:
            if state.control == "pausing":
                state.control = "paused"
                state.paused_at = now
                attempt.status = HelixJobStatus.PAUSED
            else:
                attempt.status = (
                    HelixJobStatus.CANCELLED
                    if state.control == "cancelling" or _pass_cancelled(state)
                    else HelixJobStatus.ERROR
                )
                state.stopped_at = now
        else:
            attempt.status = (
                HelixJobStatus.PAUSING
                if state.control == "pausing"
                else HelixJobStatus.CANCELLING
                if state.control == "cancelling"
                else HelixJobStatus.ACTIVE
            )
        attempt.workflow_state = state
        return await store.update(attempt)

    signals = WorkflowSignals.model_validate(attempt.status_details.get(WORKFLOW_REQUESTS, {})).root
    observations: dict[str, FilesetOutput] = {}
    observation_errors: dict[str, str] = {}
    for spec in attempt.platform_spec.steps:
        node = state.nodes[spec.name]
        signal = signals.get(spec.name)
        if signal is not None and signal != node.last_invalidation:
            node.last_invalidation = signal
            node.requested_run_revision = str(uuid4())
        node.last_poll_attempt_at = now
        for fileset_id in dict.fromkeys(spec.trigger_filesets + spec.dependency_filesets):
            if fileset_id in observations or fileset_id in observation_errors:
                continue
            try:
                observed = (await files.get_fileset_by_id(workspace=job.workspace, fileset_id=fileset_id)).data()
                if observed.commit_revision is None:
                    raise ValueError(f"Input {fileset_id} has no commit_revision")
                observations[fileset_id] = observed
            except (NemoClientError, ValueError) as error:
                observation_errors[fileset_id] = str(error)
        errors = [
            observation_errors[identifier]
            for identifier in spec.trigger_filesets + spec.dependency_filesets
            if identifier in observation_errors
        ]
        node.last_poll_error = "; ".join(errors) or None
        node.observed_dependencies = {}
        for identifier in spec.dependency_filesets:
            if identifier in observations:
                token = observations[identifier].commit_revision
                assert token is not None
                node.observed_dependencies[identifier] = token
        vector = dict(node.observed_inputs or {}) if spec.trigger is not None else {}
        trigger_errors = any(identifier in observation_errors for identifier in spec.trigger_filesets)
        if trigger_errors and spec.trigger is None:
            node.inputs_available = False
            node.reason = "input_unavailable"
            continue
        for identifier in spec.trigger_filesets:
            if identifier in observations:
                token = observations[identifier].commit_revision
                assert token is not None
                vector[identifier] = token
        for parent in spec.trigger_steps:
            execution_id = state.nodes[parent].successful_step_id
            if execution_id is not None:
                vector["step:" + parent] = execution_id
        if node.observed_inputs is not None and node.observed_inputs != vector:
            node.requested_run_revision = str(uuid4())
        node.observed_inputs = vector
        node.inputs_available = spec.trigger is None or bool(vector) or node.last_invalidation is not None
        node.last_inputs_checked_at = now
        if node.reason == "input_unavailable":
            node.reason = None

    new_pass = not state.pass_open
    if new_pass:
        if not _has_eligible_pending(attempt, state):
            attempt.workflow_state = state
            return await store.update(attempt)
        state.pass_number += 1
        state.pass_open = True
        for node in state.nodes.values():
            node.decision_pass = 0
            node.scheduling_state = "waiting_dependencies"
            node.reason = None
            node.blocked_by = []

    for node in state.nodes.values():
        if not new_pass and node.pass_run_revision is not None:
            continue
        node.pass_invalidation = node.last_invalidation
        node.pass_dependencies = dict(node.observed_dependencies)
        # Existing executions retain their captured inputs when upgrading stored state.
        if not new_pass and node.active_run_revision is not None:
            node.pass_run_revision = node.active_run_revision
            node.pass_inputs = node.active_inputs
        elif not new_pass and node.decision_pass == state.pass_number and node.last_outcome == "completed":
            node.pass_run_revision = node.successful_revision
            node.pass_inputs = node.successful_inputs
        else:
            node.pass_run_revision = node.requested_run_revision
            node.pass_inputs = (
                dict(node.observed_inputs) if node.observed_inputs is not None and node.inputs_available else None
            )

    for spec in attempt.platform_spec.steps:
        node = state.nodes[spec.name]
        if node.active_run_revision is not None or node.decision_pass == state.pass_number:
            continue
        # Successes produced by this pass can trigger nodes not yet visited in the pass.
        vector = dict(node.pass_inputs or {})
        for parent in spec.trigger_steps:
            execution_id = state.nodes[parent].successful_step_id
            if execution_id is not None:
                vector["step:" + parent] = execution_id
        if vector != (node.pass_inputs or {}):
            node.pass_inputs = vector
            node.pass_run_revision = (
                node.requested_run_revision
                if vector == node.observed_inputs and node.pass_invalidation == node.last_invalidation
                else str(uuid4())
            )

    attempt.workflow_state = state
    attempt = await store.update(attempt)
    assert attempt.workflow_state is not None
    state = attempt.workflow_state

    blockers = _workflow_blockers(attempt, state)
    specs = {step.name: step for step in attempt.platform_spec.steps}
    for name, blocked in blockers.items():
        if state.control == "failing":
            break
        spec = specs[name]
        node = state.nodes[name]
        cancelled_parents = [
            parent
            for parent in spec.dependency_steps
            if (
                state.nodes[parent].decision_pass == state.pass_number
                and state.nodes[parent].last_outcome == "cancelled"
            )
            or (parent in active and active[parent].status == HelixJobStatus.CANCELLING)
        ]
        cancelled_parents = [
            parent
            for parent in cancelled_parents
            if parent in (spec.depends_on or []) or state.nodes[parent].successful_step_id is None
        ]
        if cancelled_parents:
            node.blocked_by = cancelled_parents
            node.reason = "cancelled_dependency"
            if name in active:
                step = active[name]
                if step.status in (HelixJobStatus.CREATED, HelixJobStatus.QUEUED):
                    step.status = HelixJobStatus.CANCELLED
                    await store.update(step)
                    node.active_step_id = None
                    node.active_run_revision = None
                    node.active_inputs = None
                else:
                    if step.status != HelixJobStatus.CANCELLING:
                        step.status = HelixJobStatus.CANCELLING
                        await store.update(step)
                    node.scheduling_state = "running"
                    continue
            node.last_outcome = "cancelled"
            node.decision_pass = state.pass_number
            node.scheduling_state = "idle"
            continue
        if name in active:
            step = active[name]
            if step.status in (HelixJobStatus.CREATED, HelixJobStatus.QUEUED):
                if node.scheduling_state != "admitted":
                    node.scheduling_state = "waiting_capacity"
                node.reason = "awaiting_dispatch"
            else:
                node.scheduling_state = "admitted" if step.status == HelixJobStatus.PENDING else "running"
                node.reason = (
                    "waiting_for_docker"
                    if step.status_details.get("docker_recovery") == "waiting_for_daemon"
                    else "starting_execution"
                    if step.status == HelixJobStatus.PENDING
                    else None
                )
            continue
        if node.decision_pass == state.pass_number:
            continue
        parents = [state.nodes[parent] for parent in spec.dependency_steps]
        node.blocked_by = blocked
        if node.blocked_by:
            node.scheduling_state = "waiting_dependencies"
            node.reason = "dependencies"
            if all(parent.decision_pass == state.pass_number for parent in parents):
                node.decision_pass = state.pass_number
                if config.mode == "run_to_completion" and any(item.startswith("fileset:") for item in blocked):
                    state.control = "failing"
            continue
        if spec.trigger is not None and not node.pass_inputs and node.pass_invalidation is None:
            node.scheduling_state = "idle"
            node.reason = "awaiting_trigger"
            if all(state.nodes[parent].decision_pass == state.pass_number for parent in spec.trigger_steps):
                node.decision_pass = state.pass_number
            continue
        if node.pass_inputs is None:
            node.scheduling_state = "idle"
            node.reason = "input_unavailable"
            node.decision_pass = state.pass_number
            if config.mode == "run_to_completion":
                state.control = "failing"
            continue
        if node.last_attempted_revision == node.pass_run_revision and any(
            state.nodes[parent].decision_pass != state.pass_number for parent in spec.trigger_steps
        ):
            node.scheduling_state = "idle"
            node.reason = "awaiting_trigger"
            continue
        if node.successful_revision == node.pass_run_revision and node.successful_inputs == node.pass_inputs:
            node.decision_pass = state.pass_number
            node.last_outcome = "completed"
            node.scheduling_state = "idle"
            node.reason = "unchanged_inputs"
            continue
        if node.last_attempted_revision == node.pass_run_revision:
            node.decision_pass = state.pass_number
            node.scheduling_state = "idle"
            node.reason = "awaiting_invalidation"
            continue
        assert node.pass_run_revision is not None
        node.active_run_revision = node.pass_run_revision
        node.active_inputs = dict(node.pass_inputs)
        # Save the execution snapshot before creating its Step so recovery can adopt it.
        attempt = await store.update(attempt)
        assert attempt.workflow_state is not None
        state = attempt.workflow_state
        node = state.nodes[name]
        assert node.active_run_revision is not None
        key = _execution_key(attempt.id, name, node.active_run_revision)
        try:
            step = await store.get(HelixJobStep, key, workspace=job.workspace, parent=attempt.id)
        except EntityNotFoundError:
            try:
                step = await store.create(
                    HelixJobStep(
                        name=key,
                        workspace=job.workspace,
                        attempt_id=attempt.id,
                        config={**spec.config, STEP_SPEC_NAME_CONFIG_KEY: name},
                    )
                )
            except EntityConflictError:
                step = await store.get(HelixJobStep, key, workspace=job.workspace, parent=attempt.id)
        node.active_step_id = step.id
        node.latest_step_id = step.id
        node.last_attempted_revision = node.active_run_revision
        node.scheduling_state = "ready"
        node.reason = "changed_inputs" if node.successful_revision else "initial_run"

    if all(node.decision_pass == state.pass_number for node in state.nodes.values()):
        state.pass_open = False
        if config.mode == "run_to_completion":
            if _pass_cancelled(state):
                attempt.status = HelixJobStatus.CANCELLED
            elif state.control == "failing" or any(node.last_outcome == "error" for node in state.nodes.values()):
                attempt.status = HelixJobStatus.ERROR
            else:
                attempt.status = HelixJobStatus.COMPLETED
            state.stopped_at = now
    if not attempt.status.is_terminal():
        attempt.status = HelixJobStatus.ACTIVE
    attempt.workflow_state = state
    return await store.update(attempt)
