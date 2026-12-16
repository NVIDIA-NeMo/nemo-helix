# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service surface for the evals plugin scaffold."""

from __future__ import annotations

from typing import ClassVar

from fastapi import APIRouter
from nemo_evals.api.sandbox_profile_access import RESTRICTED_SANDBOX_ROLE, RestrictedSandboxPerms
from nemo_evals.api.v2 import image_builds as image_builds_routes
from nemo_evals.api.v2 import job_runtime as job_runtime_routes
from nemo_evals.api.v2 import live as live_routes
from nemo_evals.api.v2 import metrics as metrics_routes
from nemo_evals.api.v2 import results as results_routes
from nemo_evals.api.v2 import sandbox_profiles as sandbox_profile_routes
from nemo_evals.api.v2 import tasks as tasks_routes
from nemo_evals.api.v2 import taskset_runs as taskset_run_routes
from nemo_evals.api.v2 import tasksets as tasksets_routes
from nemo_evals.authz import scope
from nemo_evals.core import say_hello
from nemo_evals.gateway.tokens import EVALS_SERVICE
from nemo_evals.job_sources import (
    AGENT_EVAL_JOB_SOURCE,
    EVALUATE_JOB_SOURCE,
    RETRIEVE_EVAL_JOB_SOURCE,
)
from nemo_evals.jobs.agent_evaluate import AgentEvalJob, agent_eval_submission_runner
from nemo_evals.jobs.evaluate import EvaluateJob
from nemo_evals.jobs.retrieve_eval import RetrieveEvalJob
from nemo_evals.schema import HelloResponse
from nemo_helix_plugin.authz import CallerKind, Permission, PermissionSet, path_rule, perm
from nemo_helix_plugin.jobs.api_factory import JobRouteOption
from nemo_helix_plugin.jobs.routes import add_job_routes
from nemo_helix_plugin.service import NemoService, RouterSpec
from pydantic import BaseModel


def _other_runner(_spec: BaseModel) -> str:
    return "other"


class EvaluatorPerms(PermissionSet, namespace="evaluator"):
    """Permissions owned by the evals plugin's hand-written routes.

    The ``EvaluateJob`` collection's permissions (``evaluator.create`` etc.) are stamped
    onto the factory routes and derived from there; only the bespoke ``hello`` route's
    permission is declared here.
    """

    HELLO_READ = perm("Read the evaluator hello greeting", suffix="hello.read")


class EvaluatorPluginService(NemoService):
    """Service surface for the evals plugin."""

    name: ClassVar[str] = "evals"
    dependencies: ClassVar[list[str]] = ["nhx-evals-sdk", "entities", "files"]

    def extra_role_permissions(self) -> dict[str, list[Permission]]:
        """Grant the restricted sandbox profile permission, which no route requires and no role gets by default.

        Its ID ends in ``.admin``, so the suffix defaults give it to neither Viewer nor Editor. A workspace
        Admin gets it, since an Admin can bind any role to themselves anyway, and so does the plugin's own
        ``EvalsRestrictedSandbox`` role, which exists so an admin can grant just this to a user or group.
        """
        return {
            "Admin": [RestrictedSandboxPerms.RESTRICTED],
            RESTRICTED_SANDBOX_ROLE: [RestrictedSandboxPerms.RESTRICTED],
        }

    def get_routers(self) -> list[RouterSpec]:
        router = APIRouter()
        # Explicit, though it's the derived value: the job-runtime result route admits Jobs by this source.
        # ``acting_service``: both job types set a result grant, so Evals creates their Jobs for the submitter.
        # Named reads also accept compatible jobs stored before the evaluator-to-evals rename.
        # The earliest agent jobs shared the row source, but only row jobs have a dataset.
        jobs_router = add_job_routes(
            EvaluateJob,
            service_name=EVALUATE_JOB_SOURCE,
            authz=scope,
            acting_service=EVALS_SERVICE,
            get_job_filter=lambda job: (
                job.source == EVALUATE_JOB_SOURCE or (job.source == "nemo-evaluator" and "dataset" in job.spec)
            ),
            attribute_submissions=True,
            submission_runner=_other_runner,
        )
        # A distinct ``service_name`` gives agent-evaluate jobs their own ``source`` tag so this
        # collection's list endpoint doesn't return (and 500 rendering) row EvaluateJob specs, and
        # vice versa. See nemo_evals.job_sources.
        # ``?dry_run=true`` runs every check a create does, and none of its writes: the job's are deferred.
        agent_jobs_router = add_job_routes(
            AgentEvalJob,
            service_name=AGENT_EVAL_JOB_SOURCE,
            authz=scope,
            attribute_submissions=True,
            submission_runner=agent_eval_submission_runner,
            route_options=[JobRouteOption.CORE, JobRouteOption.DRY_RUN],
            acting_service=EVALS_SERVICE,
            get_job_filter=lambda job: job.source in (AGENT_EVAL_JOB_SOURCE, "nemo-evaluator.agent-evaluate"),
        )
        retrieve_jobs_router = add_job_routes(
            RetrieveEvalJob,
            service_name=RETRIEVE_EVAL_JOB_SOURCE,
            authz=scope,
            get_job_filter=lambda job: job.source in (RETRIEVE_EVAL_JOB_SOURCE, "nemo-evaluator.retrieve-eval"),
            acting_service=EVALS_SERVICE,
            attribute_submissions=True,
            submission_runner=_other_runner,
        )

        @router.get("/healthz")
        @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[])
        async def healthz() -> dict[str, object]:
            return {
                "plugin": self.name,
                "status": "ok",
                "mode": "sdk-backed-job-scaffold",
                "jobs": ["evals.evaluate", "evals.agent-evaluate", "evals.retrieve-eval"],
            }

        return [
            RouterSpec(
                router=router,
                tag="Evals Plugin",
                description="Evals plugin scaffold routes.",
                prefix="/v1",
            ),
            RouterSpec(
                # curl localhost:8080/apis/evals/v1/hello/friend
                router=_build_hello_router(),
                tag="Evals Plugin Hello Routes",
                description="Evaluator hello endpoint.",
                prefix="/v1",
            ),
            RouterSpec(
                # POST /apis/evals/v2/workspaces/{workspace}/evaluate/jobs.
                router=jobs_router,
                tag="Evals Plugin Jobs Routes",
                description="Evals plugin jobs routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # POST /apis/evals/v2/workspaces/{workspace}/agent-evaluate/jobs.
                router=agent_jobs_router,
                tag="Evals Plugin Agent Eval Jobs Routes",
                description="Evals plugin agent-evaluation job routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # POST /apis/evals/v2/workspaces/{workspace}/retrieve-eval/jobs.
                router=retrieve_jobs_router,
                tag="Evals Plugin Retrieve Eval Jobs Routes",
                description="Evals plugin BEIR retrieval evaluation job routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # CRUD /apis/evals/v2/workspaces/{workspace}/metrics.
                router=metrics_routes.router,
                tag="Evals Plugin Metrics Routes",
                description="Stored metric (metric bundle) CRUD routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # list/get/delete /apis/evals/v2/workspaces/{workspace}/agent-eval-results.
                router=results_routes.agent_eval_results_router,
                tag="Evals Plugin Agent Eval Results Routes",
                description="Queryable agent-evaluation result records.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # list/get/delete /apis/evals/v2/workspaces/{workspace}/eval-results.
                router=results_routes.evaluate_results_router,
                tag="Evals Plugin Eval Results Routes",
                description="Queryable (row) evaluation result records.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # CRUD /apis/evals/v2/workspaces/{workspace}/tasks.
                router=tasks_routes.router,
                tag="Evals Plugin Tasks Routes",
                description="Stored agent-eval task CRUD routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # /apis/evals/v2/workspaces/{workspace}/tasks/{name}/revisions/{revision}/image-builds.
                router=image_builds_routes.router,
                tag="Evals Plugin Task Image Build Routes",
                description="Container image builds of stored Harbor task revisions.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # /apis/evals/v2/workspaces/{workspace}/job-runtime/..., hidden from the OpenAPI spec.
                router=job_runtime_routes.router,
                tag="Evals Plugin Job Runtime Routes",
                description="Record reads and writes for evals Jobs.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # CRUD /apis/evals/v2/workspaces/{workspace}/tasksets.
                router=tasksets_routes.router,
                tag="Evals Plugin Tasksets Routes",
                description="Stored taskset CRUD routes.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # POST /apis/evals/v2/workspaces/{workspace}/evaluate/live.
                router=live_routes.router,
                tag="Evals Plugin Live Evaluation Route",
                description="Single-row evaluation run in-process, without creating a job.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                router=taskset_run_routes.router,
                tag="Evals Plugin Taskset Run Routes",
                description="Submit stored Harbor tasksets as durable runs.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                # GET /apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles.
                router=sandbox_profile_routes.router,
                tag="Evals Plugin Sandbox Profile Routes",
                description="The sandbox profiles a Harbor taskset run may name.",
                prefix="/v2/workspaces/{workspace}",
            ),
        ]


def _build_hello_router() -> APIRouter:
    router = APIRouter()

    @router.get("/hello/{name}", response_model=HelloResponse)
    @scope.read
    @path_rule(
        callers=[CallerKind.PRINCIPAL],
        permissions=[EvaluatorPerms.HELLO_READ],
    )
    async def hello(name: str) -> HelloResponse:
        """Greet a name."""
        return HelloResponse(message=say_hello(name))

    return router
