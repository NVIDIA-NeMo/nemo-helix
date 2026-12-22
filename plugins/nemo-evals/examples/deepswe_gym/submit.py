# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publish a prepared package once and submit it through the typed Evaluator client."""

import hashlib
import json
from pathlib import Path

from nemo_evals.api.schemas import TaskRef, TasksetInput, TasksetRef
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_spec import AgentEvalInputSpec, GymAgentSource, GymRunnerTarget
from nemo_evals.sdk.resources import Evaluator
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.evals.client import EvaluatorClient
from nemo_helix_plugin.evals.types import SubmitAgentEvalJobRequest
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose

from .deepswe import DeadlineBudget, digest, discover, verify


def golden_request(workspace, profile, run_id, environment, suite, approved, concurrency, budget=DeadlineBudget()):
    target = GymRunnerTarget(
        source=GymAgentSource(component="deepswe_golden_agent"),
        resources_server="deepswe_resources_server",
        environment=FilesetRef(root=f"{workspace}/{environment}"),
        bind_resources_server=False,
        model_type="none",
        num_repeats=1,
        concurrency=concurrency,
        startup_timeout_s=budget.host_bootstrap_s,
        collection_timeout_s=budget.collection_window_s,
        env_vars={"NHX_GYM_ENVIRONMENT_SHA256": approved},
    )
    spec = AgentEvalInputSpec(tasks=TasksetRef(f"{workspace}/{suite}"), target=target)
    return SubmitAgentEvalJobRequest(
        name=f"deepswe-{run_id}",
        profile=profile,
        custom_fields={"deepswe_run": run_id},
        spec=spec.model_dump(mode="json"),
    )


def publish(client, workspace, output: Path, approval_sha256: str):
    """Publish once, before the scheduled Job. A changed approval record requires a new name."""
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
    files.create_fileset(workspace=workspace, body=CreateFilesetRequest(name=name, purpose=FilesetPurpose.ENVIRONMENT))
    for path in sorted(record["files"]):
        files.upload_file(workspace=workspace, name=name, path=path, content=(root / path).read_bytes())
    evaluator = Evaluator(EvaluatorClient.from_client(client))
    refs = []
    for index, task in enumerate(tasks):
        task_name = f"deepswe-{suffix}-{index}"
        evaluator.tasks.create(task_name, task=task, workspace=workspace)
        refs.append(TaskRef(f"{workspace}/{task_name}"))
    evaluator.tasksets.create(suite, taskset=TasksetInput(tasks=refs), workspace=workspace)
    return name, suite


def submit_once(client, workspace, request: SubmitAgentEvalJobRequest):
    evaluator = EvaluatorClient.from_client(client).with_retry(RetryPolicy(max_retries=0))
    return evaluator.submit_agent_eval_job(workspace=workspace, body=request).data()
