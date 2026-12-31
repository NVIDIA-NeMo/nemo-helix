# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Saved-context client for the stress controller. The worker does not import this module."""

from __future__ import annotations

import json
import logging
from typing import Any

from bundle import RESULT_NAME, WORKER_PATH, digest, job_request
from cluster import ClusterWriteError, JobView
from config import PodSize, Step
from gym_workload import (
    ensure_igw_mock_model,
    mock_model_name,
    resolve_gateway_model_ref,
    verify_gateway_model,
)
from job_profile import ProfileCandidate, ProfileFacts, choose_profile
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.config.config import ConfigParams, get_context
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError
from nemo_helix_plugin.client.oidc import discover_nhx_config
from nemo_helix_plugin.evals.client import EvaluatorClient
from nemo_helix_plugin.evals.types import SubmitAgentEvalJobRequest
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nemo_helix_plugin.filter_ops import FilterOperator
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.endpoints import ExecutionProfile
from nemo_helix_plugin.jobs.schemas import HelixJobStatus, HelixJobStatusResponse
from nemo_helix_plugin.jobs.types import ListJobsQueryParams
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from pydantic import JsonValue
from redact import redact

AGENT_EVAL_RESULT_NAME = "agent-eval-results"
LOG_TAIL = 20
RUN_OWNER_PATH = "run-owner.json"
log = logging.getLogger("stress")


class ContextError(RuntimeError):
    """The saved context cannot be used for a stress run."""


class HelixCluster:
    """Jobs and files operations against one workspace and one run fileset."""

    def __init__(self, client: NemoClient, workspace: str, fileset: str, run_key: str) -> None:
        self.client = client
        self.workspace = workspace
        self.fileset = fileset
        self.run_key = run_key
        self._jobs = JobsClient.from_client(client)
        self._evals = EvaluatorClient.from_client(client)
        self._files = FilesClient.from_client(client)

    def create_job(
        self,
        name: str,
        environment: dict[str, str],
        pod: PodSize,
        profile_name: str,
        provider: str = "cpu",
        image: str | None = None,
    ) -> bool:
        body = job_request(name, environment, pod, profile_name, provider, image)
        try:
            self._jobs.create_job(workspace=self.workspace, body=body).data()
        except NemoHTTPError as exc:
            log.error("error %s: refused, HTTP %s %s", name, exc.status_code, redact(exc.detail))
            return False
        return True

    def jobs(self, prefix: str) -> list[JobView]:
        query: ListJobsQueryParams = {
            "page_size": 100,
            "filter": json.dumps({"name": {FilterOperator.STARTS_WITH: prefix}}),
        }
        for _ in range(5):
            found: dict[str, JobView] = {}
            expected_total: int | None = None
            raw_count = 0
            shrank = False
            for page in self._jobs.list_jobs(workspace=self.workspace, query_params=query).pages():
                total = page.metadata.get("total_results") if isinstance(page.metadata, dict) else None
                if isinstance(total, int):
                    if expected_total is None:
                        expected_total = total
                    elif total < expected_total:
                        shrank = True
                raw_count += len(page.items)
                for job in page.items:
                    if (
                        job.source == "stress-test"
                        and job.name.startswith(prefix)
                        and any(
                            env.name == "STRESS_RUN_KEY" and env.value == self.run_key
                            for step in job.platform_spec.steps
                            for env in step.environment or []
                        )
                    ):
                        found.setdefault(job.name, JobView(name=job.name, status=_status_text(job.status)))
            if not shrank and (expected_total is None or raw_count >= expected_total):
                return list(found.values())
        raise ContextError(f"job listing for {prefix} shrank during pagination; retry after deletions settle")

    def cancel(self, name: str) -> None:
        try:
            self._jobs.cancel_job(workspace=self.workspace, name=name).data()
        except NemoHTTPError:
            return

    def delete(self, name: str) -> None:
        try:
            self._jobs.delete_job(workspace=self.workspace, name=name)
        except NemoHTTPError as exc:
            if exc.status_code != 404:
                raise

    def read_result(self, name: str) -> bytes | None:
        try:
            return self._jobs.download_job_result(workspace=self.workspace, job=name, name=RESULT_NAME).read()
        except NemoHTTPError as exc:
            if exc.status_code == 404:
                return None
            raise ContextError(f"cannot download result for {name}: HTTP {exc.status_code}") from exc

    def diagnose(self, name: str) -> dict[str, object]:
        found: dict[str, object] = {}
        try:
            status = self._jobs.get_job_status(workspace=self.workspace, name=name).data()
        except NemoHTTPError as exc:
            found["errors"] = [f"cannot read job status: HTTP {exc.status_code}"]
        else:
            found["errors"] = _error_messages(status)
        try:
            page = self._jobs.list_job_logs(workspace=self.workspace, name=name, query_params={"tail": LOG_TAIL})
            found["log_tail"] = [redact(entry.message) for entry in page.page().items]
        except NemoHTTPError:
            found["log_tail"] = []
        return found

    def read_file(self, path: str) -> bytes | None:
        try:
            return self._files.download_file(workspace=self.workspace, name=self.fileset, path=path).read()
        except NemoHTTPError as exc:
            if exc.status_code == 404:
                return None
            raise ContextError(f"cannot read {path}") from exc

    def write_file(self, path: str, data: bytes) -> None:
        try:
            self._files.upload_file(workspace=self.workspace, name=self.fileset, path=path, content=data).data()
        except (NemoHTTPError, NemoTransportError) as exc:
            raise ClusterWriteError(path) from exc

    def remove_prefix(self, prefix: str) -> None:
        listed = self._files.list_files(workspace=self.workspace, name=self.fileset).data()
        for item in listed.data:
            if item.path == RUN_OWNER_PATH or not item.path.startswith(prefix):
                continue
            try:
                self._files.delete_file(workspace=self.workspace, name=self.fileset, path=item.path).data()
            except NemoHTTPError as exc:
                if exc.status_code != 404:
                    raise

    def verify_run_fileset(self, *, claim: bool = False) -> bool:
        expected = (json.dumps({"run_key": self.run_key}) + "\n").encode()
        stored = self.read_file(RUN_OWNER_PATH)
        if stored is None:
            has_files = bool(self._files.list_files(workspace=self.workspace, name=self.fileset).data().data)
            if claim and not has_files:
                self.write_file(RUN_OWNER_PATH, expected)
                stored = self.read_file(RUN_OWNER_PATH)
            elif not has_files:
                return False
        if stored != expected:
            raise ContextError(f"fileset {self.workspace}/{self.fileset} has no verified owner for run {self.run_key}")
        return True

    def sync_worker(self, payload: bytes) -> str:
        """Upload the worker zip when the fileset copy is missing or different."""
        current = digest(payload)
        log.info("bundled %s (%d bytes)", WORKER_PATH, len(payload))
        try:
            remote = self._files.download_file(workspace=self.workspace, name=self.fileset, path=WORKER_PATH).read()
        except NemoHTTPError as exc:
            if exc.status_code != 404:
                raise ContextError(f"cannot read {WORKER_PATH}") from exc
            remote = b""
        if digest(remote) != current:
            log.info("sent %s to the %s fileset", WORKER_PATH, self.fileset)
            try:
                self._files.upload_file(
                    workspace=self.workspace, name=self.fileset, path=WORKER_PATH, content=payload
                ).data()
            except NemoHTTPError as exc:
                raise ContextError(f"cannot publish {WORKER_PATH}") from exc
        else:
            log.info("%s already matches the %s fileset", WORKER_PATH, self.fileset)
        return current

    def prepare_gym_model(self, step: Step, *, mock_prefix: str) -> tuple[str, str]:
        if step.model_mode == "igw_mock":
            name = mock_model_name(self.run_key, step)
            ensure_igw_mock_model(
                self.client,
                workspace=self.workspace,
                model_name=name,
                mock_prefix=mock_prefix,
                environment=step.environment or "mcqa",
            )
            return self.workspace, name
        model_ws, name = resolve_gateway_model_ref(self.workspace, step.model_name)
        verify_gateway_model(self.client, workspace=model_ws, model_name=name)
        return model_ws, name

    def create_gym_job(
        self,
        name: str,
        spec: dict[str, object],
        profile_name: str,
        custom_fields: dict[str, JsonValue],
    ) -> bool:
        body = SubmitAgentEvalJobRequest(
            name=name,
            profile=profile_name,
            custom_fields=custom_fields,
            spec=spec,
        )
        try:
            self._evals.submit_agent_eval_job(workspace=self.workspace, body=body).data()
        except NemoHTTPError as exc:
            if 400 <= exc.status_code < 500 and exc.status_code != 408:
                log.error("error %s: refused, HTTP %s %s", name, exc.status_code, redact(exc.detail))
                return False
            raise
        return True

    def gym_jobs(self, prefix: str) -> list[JobView]:
        found: list[JobView] = []
        query: ListJobsQueryParams = {
            "page_size": 100,
            "filter": json.dumps({"name": {FilterOperator.STARTS_WITH: prefix}}),
        }
        for job in self._evals.list_agent_eval_jobs(workspace=self.workspace, query_params=query).items():
            if (
                job.name.startswith(prefix)
                and isinstance(job.custom_fields, dict)
                and job.custom_fields.get("stress_run_key") == self.run_key
            ):
                found.append(JobView(name=job.name, status=(job.status or "unknown").lower()))
        return found

    def cancel_gym_job(self, name: str) -> None:
        try:
            self._evals.cancel_agent_eval_job(workspace=self.workspace, name=name).data()
        except NemoHTTPError as exc:
            # 404: job already gone. 409: status changed mid-request (usually reached terminal first).
            if exc.status_code not in {404, 409}:
                raise

    def delete_gym_job(self, name: str) -> None:
        try:
            self._evals.delete_agent_eval_job(workspace=self.workspace, name=name)
        except NemoHTTPError as exc:
            if exc.status_code != 404:
                raise

    def read_gym_result(self, name: str) -> bytes | None:
        try:
            return self._evals.download_agent_eval_job_result(
                workspace=self.workspace, job=name, name=AGENT_EVAL_RESULT_NAME
            ).read()
        except NemoHTTPError as exc:
            if exc.status_code == 404:
                return None
            raise ContextError(f"cannot download agent-eval result for {name}: HTTP {exc.status_code}") from exc

    def diagnose_gym_job(self, name: str) -> dict[str, object]:
        found: dict[str, object] = {}
        try:
            status = self._evals.get_agent_eval_job_status(workspace=self.workspace, name=name).data()
        except NemoHTTPError as exc:
            found["errors"] = [f"cannot read agent-eval job status: HTTP {exc.status_code}"]
        else:
            found["errors"] = _error_messages(status)
        try:
            page = self._evals.list_agent_eval_job_logs(
                workspace=self.workspace, name=name, query_params={"tail": LOG_TAIL}
            )
            found["log_tail"] = [redact(entry.message) for entry in page.page().items]
        except NemoHTTPError:
            found["log_tail"] = []
        return found


def open_cluster(
    *,
    context: str | None,
    workspace: str,
    profile_name: str,
    run_key: str,
    require_stock_image: bool = True,
) -> tuple[HelixCluster, ProfileFacts, str, bool]:
    """Connect and resolve ``profile_name``. Auth may be off; the caller decides which steps run."""
    overrides: ConfigParams | None = {"current_context": context} if context else None
    try:
        saved = get_context(overrides=overrides)
    except (OSError, ValueError) as exc:
        raise ContextError(str(exc)) from exc
    client = NemoClient.from_config(context=saved.context_name)
    discovery = discover_nhx_config(str(client.base_url))
    jobs = JobsClient.from_client(client)
    try:
        profiles = jobs.get_execution_profiles().data()
    except NemoHTTPError as exc:
        raise ContextError("cannot read execution profiles") from exc
    facts = choose_profile(_candidates(profiles), profile_name, require_stock_image=require_stock_image)
    WorkspacesClient.from_client(client).create_workspace(body=CreateWorkspaceRequest(name=workspace), exist_ok=True)
    FilesClient.from_client(client).create_fileset(
        workspace=workspace, body=CreateFilesetRequest(name=workspace), exist_ok=True
    )
    return HelixCluster(client, workspace, workspace, run_key), facts, str(client.base_url), discovery.auth_enabled


def _candidates(profiles: list[ExecutionProfile]) -> list[ProfileCandidate]:
    return [
        ProfileCandidate(
            name=item.profile,
            provider=item.provider,
            backend=item.backend,
            task_image=item.config.default_task_image,
            ttl_seconds_before_active=item.config.ttl_seconds_before_active,
            ttl_seconds_active=item.config.ttl_seconds_active,
        )
        for item in profiles
    ]


def _status_text(status: HelixJobStatus) -> str:
    return status.value


def _error_messages(status: HelixJobStatusResponse) -> list[str]:
    details: list[dict[str, Any] | None] = [status.error_details]
    for step in status.steps:
        details.append(step.error_details)
        details.extend(task.error_details for task in step.tasks)
    messages: list[str] = []
    for item in details:
        if not item:
            continue
        text = redact(str(item.get("message") or json.dumps(item, sort_keys=True, default=str)))
        if text not in messages:
            messages.append(text)
    return messages
