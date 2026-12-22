# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publish a prepared package once and submit it through the typed Evaluator client."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from nemo_evals.api.schemas import TaskRef, TasksetInput, TasksetRef
from nemo_evals.api.service.task_service import stored_evaluator_task_digest
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_spec import AgentEvalInputSpec, GymAgentSource, GymRunnerTarget
from nemo_evals.sdk.resources import Evaluator
from nemo_evals.sdk.task_preparation import prepare_task
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.evals.client import EvaluatorClient
from nemo_helix_plugin.evals.types import SubmitAgentEvalJobRequest
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose

from .deepswe import DeadlineBudget, digest, discover, verify

WORKSPACE = "deepswe-e2e"


def require_workspace(client, workspace):
    if workspace != WORKSPACE or client.require_workspace(None) != workspace:
        raise ValueError("Expected dedicated DeepSWE workspace")


def ordered_refs(taskset, tasks):
    """The service treats membership as a set. Preserve the original rollout indices."""
    by_name = {ref.root.partition("#")[0]: ref for ref in taskset.tasks}
    names = [f"{WORKSPACE}/{task.id}" for task in tasks]
    if len(taskset.tasks) != len(names) or set(names) != set(by_name):
        raise ValueError("Taskset membership differs from approval")
    return [by_name[name] for name in names]


def approved_refs(client, suite, tasks):
    require_workspace(client, WORKSPACE)
    evaluator = Evaluator(EvaluatorClient.from_client(client))
    refs = ordered_refs(evaluator.tasksets.retrieve(suite, workspace=WORKSPACE), tasks)
    files = FilesClient.from_client(client)
    for task, ref in zip(tasks, refs, strict=True):
        prepared = prepare_task(task, files_client=files, workspace=WORKSPACE)
        if stored_evaluator_task_digest(prepared, workspace=WORKSPACE) != ref.root.partition("#")[2]:
            raise ValueError("Unexpected task revision")
    return refs


def golden_request(
    workspace,
    profile,
    run_id,
    environment,
    suite,
    approved,
    concurrency,
    budget=DeadlineBudget(),
    *,
    start_not_after=None,
    output_location=None,
):
    if workspace != WORKSPACE:
        raise ValueError("Expected dedicated DeepSWE workspace")
    target = GymRunnerTarget(
        source=GymAgentSource(component="deepswe_golden_agent"),
        resources_server="deepswe_resources_server",
        environment=FilesetRef(root=f"{workspace}/{environment}"),
        bind_resources_server=False,
        model_type="none",
        start_not_after=datetime.fromtimestamp(start_not_after, UTC) if start_not_after is not None else None,
        num_repeats=1,
        concurrency=concurrency,
        startup_timeout_s=budget.host_bootstrap_s,
        collection_timeout_s=budget.collection_window_s,
        env_vars={"NHX_GYM_ENVIRONMENT_SHA256": approved},
    )
    return build_request(workspace, profile, run_id, suite, target, output_location)


def build_request(workspace, profile, run_id, suite, target, output_location):
    if workspace != WORKSPACE:
        raise ValueError("Expected dedicated DeepSWE workspace")
    spec = AgentEvalInputSpec(
        tasks=suite if isinstance(suite, list) else TasksetRef(f"{workspace}/{suite}"), target=target
    )
    return SubmitAgentEvalJobRequest(
        name=f"deepswe-{run_id}",
        profile=profile,
        output_location=output_location,
        custom_fields={"deepswe_run": run_id},
        spec=spec.model_dump(mode="json"),
    )


def publish(client, workspace, output: Path, approval_sha256: str, *, reuse_environment=False):
    """Publish once, before the scheduled Job. A changed approval record requires a new name."""
    require_workspace(client, workspace)
    raw = (output / "approval.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != approval_sha256:
        raise ValueError("Unapproved build")
    record = json.loads(raw)
    ids = tuple(m["task_id"] for m in record["mapping"])
    tasks, mapping = discover(record["rows"], ids)
    if mapping != record["mapping"] or digest(record["files"]) != record["digest"]:
        raise ValueError("Invalid approval record")
    root = output / "environment"
    verify(root, record["files"], ids)
    suffix = approval_sha256[:16]
    name = f"deepswe-env-{suffix}"
    suite = f"deepswe-tasks-{suffix}"
    files = FilesClient.from_client(client)
    if reuse_environment:
        existing = files.list_files(workspace=workspace, name=name).data().data
        if {item.path for item in existing} != set(record["files"]):
            raise ValueError("Unexpected files in published environment")
        for item in existing:
            data = files.download_file(workspace=workspace, name=name, path=item.path).read()
            if hashlib.sha256(data).hexdigest() != record["files"][item.path]:
                raise ValueError("Environment content differs from approval")
    else:
        files.create_fileset(
            workspace=workspace, body=CreateFilesetRequest(name=name, purpose=FilesetPurpose.ENVIRONMENT)
        ).data()
        for path in sorted(record["files"]):
            files.upload_file(workspace=workspace, name=name, path=path, content=(root / path).read_bytes()).data()
    evaluator = Evaluator(EvaluatorClient.from_client(client))
    refs = []
    for task in tasks:
        prepared = prepare_task(task, files_client=files, workspace=workspace)
        try:
            stored = evaluator.tasks.create(task.id, task=prepared, workspace=workspace)
        except ConflictError:
            stored = evaluator.tasks.retrieve(task.id, workspace=workspace)
        if (
            stored.name != task.id
            or stored.workspace != workspace
            or stored.content_hash != stored_evaluator_task_digest(prepared, workspace=workspace)
        ):
            raise ValueError("Stored task differs from approved public row")
        refs.append(TaskRef(f"{workspace}/{task.id}#{stored.content_hash}"))
    evaluator.tasksets.create(suite, taskset=TasksetInput(tasks=refs), workspace=workspace)
    return name, suite


def submit_once(client, workspace, request: SubmitAgentEvalJobRequest, *, timeout=30):
    require_workspace(client, workspace)
    evaluator = EvaluatorClient.from_client(client).with_options(retry=RetryPolicy(max_retries=0), timeout=timeout)
    return evaluator.submit_agent_eval_job(workspace=workspace, body=request).data()
