# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One Harbor task of a taskset run, as one Jobs Service Job running in sandboxes.

``HarborTaskDispatchJob.compile`` (M2 story 6a) turns a ``HarborTaskJobSpec`` into the Job;
``HarborTaskAgentEvalJob`` is what the dispatcher entrypoint runs inside it: today's agent evaluation
over the one task, with its images bound to the prepared digests and Harbor's environment set to
``NemoOpenSandboxEnvironment``, or to ``AgentChannelBackendEnvironment`` when the run's sandbox profile names a
registered sandbox backend.

TODO(M2 story 6b): replace the agent evaluation with a dedicated dispatcher.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, MutableMapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

from harbor.models.task.config import ArtifactConfig
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.harbor.agent_setup_egress import (
    INNER_AGENT_KWARG,
    SETUP_EGRESS_AGENT,
    SETUP_HOSTS_KWARG,
    setup_timeout_multiplier,
)
from nemo_evals.harbor.backend_sweep import delete_labelled_sandboxes
from nemo_evals.harbor.compose.models import ComposeError
from nemo_evals.harbor.compose.parser import parse_compose
from nemo_evals.harbor.compose.sandbox_services import sandbox_services_kwarg, to_sandbox_services
from nemo_evals.harbor.compose.spec import compose_services_kwarg
from nemo_evals.harbor.remote.network import agent_setup_hosts, trusted_hosts
from nemo_evals.harbor.remote.profile import resource_defaults
from nemo_evals.harbor.trial_progress import TrialProgressReporter
from nemo_evals.image_builds.planning import task_artifacts
from nemo_evals.intake.mapping import session_id_for
from nemo_evals.jobs.agent_compiler import _environment_stage_step, _secret_refs, _staged_fileset
from nemo_evals.jobs.agent_evaluate import AsyncAgentEvalJob
from nemo_evals.jobs.gateway_models import (
    AGENT_CHANNEL_HOSTS_KWARG,
    add_gateway_key_placeholder,
    add_gateway_url_override,
    check_tasks_reach_the_gateway,
)
from nemo_evals.jobs.harbor_task_spec import HarborTaskJobSpec, PreparedHarborEnvironment
from nemo_evals.jobs.run_outcome import status_details_writer
from nemo_evals.jobs.secret_env import build_task_environment
from nemo_evals.taskset_runs.identifiers import task_job_name
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import ContainerSpec, CPUExecutionProviderSpec, HelixJobSpec, HelixJobStep
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
    HarborEnvironmentConfig,
    HarborJobScope,
    HarborRuntimeConfig,
)
from nhx_evals_sdk.agent_eval.runtimes.harbor.tasks import HARBOR_TASK_DIR_KEY
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_sandbox.compose_env import externalize_env
from nhx_sandbox.core.backend import SandboxServices
from nhx_sandbox.harbor_backend_environment import artifact_folders, helper_artifact_folders, main_artifact_folders
from pydantic import BaseModel

logger = logging.getLogger(__name__)

DISPATCH_STEP_NAME = "harbor-task-dispatch"
DISPATCH_ENTRYPOINT = ["python", "-m"]
DISPATCH_COMMAND = ["nemo_evals.tasks.harbor_task_dispatch"]
OPENSANDBOX_ENVIRONMENT = "nemo_evals.harbor.opensandbox_environment:AgentChannelOpenSandboxEnvironment"
"""Harbor environment the task Job runs trials in: nhx-sandbox's environment plus the agent channel."""
BACKEND_ENVIRONMENT = "nemo_evals.harbor.backend_environment:AgentChannelBackendEnvironment"
"""Harbor environment for a run whose sandbox profile names a registered sandbox backend, plus the agent channel."""
UNWRAPPED_AGENTS = frozenset({"oracle", "nop"})
"""Agents that install nothing, and that Harbor constructs or scores differently by name, so they stay unwrapped."""

SANDBOX_READY_TIMEOUT_S = 600


class ExecutionDeadlinePassedError(RuntimeError):
    """The run's execution deadline passed before this task Job started."""


class SandboxServerChangedError(RuntimeError):
    """The platform now points at another OpenSandbox server than the run was accepted for."""


class HarborTaskDispatchJob(NemoJob):
    """Compile one task of a taskset run into its Job. Not registered under ``nemo.jobs``: no route, no CLI."""

    name: ClassVar[str] = "harbor-task-dispatch"
    description: ClassVar[str] = "Run one Harbor task of a taskset run in sandboxes."
    spec_schema: ClassVar[type[BaseModel] | None] = HarborTaskJobSpec
    input_spec_schema: ClassVar[type[BaseModel] | None] = HarborTaskJobSpec

    @classmethod
    async def compile(
        cls, *, spec: HarborTaskJobSpec, profile: str, gateway_url_override: str | None = None, **_: Any
    ) -> HelixJobSpec:  # ty: ignore[invalid-method-override]
        """A staging step for a registered agent's files, if any, then the dispatcher step; both on the dispatcher image.

        No sandbox credentials: Jobs injects OPEN_SANDBOX_DOMAIN and OPEN_SANDBOX_API_KEY into every pod, and a
        sandbox backend reads its own from a file the dispatcher profile mounts.
        """
        steps: list[HelixJobStep] = []
        staged = _staged_fileset(spec.spec)
        if staged is not None:
            steps.append(_environment_stage_step(staged, profile, use_subprocess=False, image=spec.dispatcher_image))
        steps.append(
            HelixJobStep(
                name=DISPATCH_STEP_NAME,
                executor=CPUExecutionProviderSpec(
                    profile=profile,
                    provider="cpu",
                    container=ContainerSpec(
                        image=spec.dispatcher_image, entrypoint=DISPATCH_ENTRYPOINT, command=DISPATCH_COMMAND
                    ),
                ),
                config=spec.model_dump(mode="json"),
                environment=add_gateway_url_override(
                    add_gateway_key_placeholder(build_task_environment(_secret_refs(spec.spec)), spec.spec.target),
                    gateway_url_override,
                ),
            )
        )
        return HelixJobSpec(steps=steps)


class HarborTaskAgentEvalJob(AsyncAgentEvalJob):
    """Today's agent evaluation over one task of a run, in OpenSandbox sandboxes or a sandbox backend's.

    - Fails before any sandbox if the run's execution deadline has passed: the controller only cancels the
      Jobs it sees when it expires the run, so a Job a submit retry creates after that must stop itself.
    - On OpenSandbox, fails before any sandbox if the platform's server isn't the one the run was accepted for.
    - On a sandbox backend, deletes what earlier attempts of the task left before Harbor starts, and what this
      attempt left when it's done or told to stop, since a pod that's killed can't delete its own (see
      ``nemo_evals.harbor.backend_sweep``).
    - Fails before any sandbox if a no-network task's sandbox couldn't reach the gateway model its agent calls.
    - Binds the materialized task to its prepared image digests.
    - Never deletes the agent-files snapshot: sibling task Jobs and Jobs retries still stage it.
    - Runs under its own name as the SDK run id, so trials it publishes to the run's Intake Evaluation
      have stable sessions (``<run_id>-task-<i>:<trial>``) and a re-publish replaces them.
    - Never writes the shared Evaluation's metadata: the run controller stamps the run's duration once.
    - Reports each trial's progress in its status details as Harbor runs it, for the run's task pages and the
      controller's per-task trial counts.
    """

    discard_agent_files: ClassVar[bool] = False
    record_publication_durations: ClassVar[bool] = False
    _task_spec: HarborTaskJobSpec
    # The task's ``compose_services`` with its env values as templates, set by ``_prepared_tasks`` for
    # ``_configure_harbor_runtime``.
    _compose_services: dict[str, Any] | None = None
    # On a sandbox backend, the task's helpers instead, set the same way, their env values also templates.
    _sandbox_services: SandboxServices | None = None

    def run(self, config: dict, *, ctx: JobContext, async_client: AsyncNemoClient) -> dict:
        """Run the task Job's one task and persist its result bundle.

        Before any sandbox exists, it checks the run's deadline, the OpenSandbox server, and that a closed task's
        agent can reach its model.
        """
        spec = HarborTaskJobSpec.model_validate(config)
        check_execution_deadline(spec)
        check_sandbox_server(spec)
        check_tasks_reach_the_gateway(
            spec.spec.target,
            [(t.id, t.spec.config) for t in spec.spec.tasks if isinstance(t.spec, ResolvedHarborTaskDefinition)],
            spec.sandbox_policy.agent_channel,
        )
        self._task_spec = spec

        backend = spec.sandbox_policy.backend
        if backend is None:
            return self._run_with_client(
                spec.spec.model_dump(mode="json"), ctx=ctx, platform_client=async_client, async_client=async_client
            )

        return self._run_on_backend(spec, backend, ctx=ctx, async_client=async_client)

    def _run_on_backend(
        self, spec: HarborTaskJobSpec, backend: str, *, ctx: JobContext, async_client: AsyncNemoClient
    ) -> dict:
        """Run the task on its sandbox backend, deleting leftover sandboxes before and after.

        A pod that's killed can't delete its own sandboxes, so the Job sweeps them by label:

        - Before Harbor starts, every sandbox of the task, by run and task (not by Job, since an earlier attempt may
          have been another Job). This attempt hasn't created any yet, so only earlier attempts' leftovers go.
        - After Harbor ends, only this attempt's: a rerun of the task may already be running its own. This also runs
          when the Job is told to stop, because the task runner turns SIGTERM into ``SystemExit``.
        """
        options = spec.sandbox_policy.backend_options
        task = task_sandbox_labels(spec)
        delete_labelled_sandboxes(backend, options, task)

        try:
            return self._run_with_client(
                spec.spec.model_dump(mode="json"), ctx=ctx, platform_client=async_client, async_client=async_client
            )
        finally:
            this_attempt = {**task, ATTEMPT_LABEL: sandbox_attempt(ctx, spec)}
            delete_labelled_sandboxes(backend, options, this_attempt)

    def _run_id(self) -> str | None:
        return task_job_name(self._task_spec.run_id, self._task_spec.task_index)

    def _prepared_tasks(self, tasks: list[AgentEvalTask]) -> None:
        """Read each task's compose services for the runtime, then point the task at its prepared images.

        The services are read before binding: binding sets ``docker_image``, which would make the parser drop
        ``main``'s ENTRYPOINT when it has to guess it from the Dockerfile, and on a backend the task's compose file
        must be merged over the same base file as at submit.
        """
        environment = self._task_spec.environment
        verifier = environment.verifier.image_ref if environment.verifier is not None else None
        for task in tasks:
            task_dir = Path(str(task.metadata[HARBOR_TASK_DIR_KEY]))
            if self._task_spec.sandbox_policy.backend is not None:
                self._sandbox_services = _externalized_sandbox_services(task_dir, environment)
            else:
                self._compose_services = _externalized_compose_services(task_dir, environment)
            bind_task_image(task_dir, environment.agent.image_ref, verifier_image_ref=verifier)

    def _configure_harbor_runtime(self, config: HarborRuntimeConfig, ctx: JobContext) -> HarborRuntimeConfig:
        """Select the run's sandbox environment, passing it the services ``_prepared_tasks`` read."""
        return configure_runtime(
            config, ctx, self._task_spec, self._compose_services, sandbox_services=self._sandbox_services
        )

    def _trial_progress_scope(
        self, config: HarborRuntimeConfig, ctx: JobContext, async_client: AsyncNemoClient | None
    ) -> HarborJobScope | None:
        run_id = task_job_name(self._task_spec.run_id, self._task_spec.task_index)
        reporter = TrialProgressReporter(
            status_details_writer(ctx, async_client),
            reward_key=config.reward_key,
            session_id=lambda trial: session_id_for(run_id, trial),
        )
        return reporter.job_scope()


def check_execution_deadline(spec: HarborTaskJobSpec, now: datetime | None = None) -> None:
    """Fail with ``execution_deadline_passed`` when ``now`` (default: current UTC) is past the run's deadline."""
    now = now or datetime.now(timezone.utc)
    deadline = spec.execution_deadline_at
    if deadline.utcoffset() is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if now >= deadline:
        raise ExecutionDeadlinePassedError(
            f"execution_deadline_passed: run {spec.run_id} passed its execution deadline "
            f"{deadline.isoformat()} before task {spec.task_index} started"
        )


def check_sandbox_server(spec: HarborTaskJobSpec) -> None:
    """Fail with ``sandbox_server_changed`` when the injected server isn't the plan's.

    Jobs injects the API key of the live platform config; calling the plan's server with another
    server's key would fail later and less clearly. A run on a sandbox backend uses no OpenSandbox server,
    so there's nothing to check.
    """
    connection = spec.sandbox_policy.connection
    if connection is None:
        return

    live = os.environ.get("OPEN_SANDBOX_DOMAIN") or os.environ.get("OPENSANDBOX_DOMAIN")
    planned = connection.domain
    if live != planned:
        raise SandboxServerChangedError(
            f"sandbox_server_changed: the run was accepted for OpenSandbox server {planned!r}, "
            f"but this Job was given {live!r}; resubmit the run"
        )


def prepared_compose_services(task_dir: Path, environment: PreparedHarborEnvironment) -> dict[str, Any] | None:
    """The task's ``compose_services`` kwarg with each service on the image the run prepared for it; None without any.

    When Builder recorded how ``main``'s image starts, the sandbox restores its ``ENTRYPOINT`` from that (see
    :func:`image_entrypoints`), so the spec only carries an ``entrypoint`` the compose file sets. Otherwise the
    parser guesses it from ``main``'s Dockerfile, so call this before :func:`bind_task_image`: binding sets
    ``docker_image``, which makes the parser skip the Dockerfile.

    Raises:
        ComposeError: The task's compose file can't run as a pod, or ``main`` sets a command whose image's
            ``ENTRYPOINT`` isn't known.
        ValueError: The prepared images are not for the task's services.
    """
    images = {name: image.image_ref for name, image in environment.compose_images.items()}
    spec = compose_services_kwarg(task_dir, images, read_entrypoint=environment.agent.runtime_config is None)

    main = spec.get("main", {}) if spec is not None else {}
    if main.get("command") and "entrypoint" not in main and environment.agent.runtime_config is None:
        # The command runs after the image's ENTRYPOINT, which isn't known for an image Builder didn't record.
        raise ComposeError(
            "compose_entrypoint_unknown",
            "`main` sets a command, which runs after its image's ENTRYPOINT, but Builder built the image before it "
            "recorded image ENTRYPOINTs, so it can't be started as Harbor would start it",
            compose_path=f"{task_dir.name}/environment/docker-compose.yaml",
        )

    services = {service["name"] for service in spec.get("services", [])} if spec is not None else set()
    if services != set(images):
        raise ValueError(
            f"the task's compose services {sorted(services)} are not the services the run prepared images for "
            f"{sorted(images)}"
        )
    return spec


def prepared_sandbox_services(task_dir: Path, environment: PreparedHarborEnvironment) -> SandboxServices | None:
    """The task's helpers for a sandbox backend, each service on the image the run prepared for it; None for a task
    without a compose file.

    Only an ``entrypoint`` the compose file sets on ``main`` counts, as at submit: a backend starts ``main`` idle
    whatever its image's ``ENTRYPOINT``, as it does a single-container task.

    Raises:
        ComposeError: The task's compose file can't run on a sandbox backend.
        ValueError: The prepared images are not for the task's services.
    """
    task = parse_compose(task_dir, read_entrypoint=False)
    if task is None:
        return None
    images = {name: image.image_ref for name, image in environment.compose_images.items()}
    services = to_sandbox_services(task, images)
    if (names := {service.name for service in services.services}) != set(images):
        raise ValueError(
            f"the task's compose services {sorted(names)} are not the services the run prepared images for "
            f"{sorted(images)}"
        )
    return services


def _externalized_compose_services(task_dir: Path, environment: PreparedHarborEnvironment) -> dict[str, Any] | None:
    """The task's ``compose_services`` for OpenSandbox, their env values swapped for templates.

    The values go into this process's environment and the config keeps templates: Harbor persists the config, and
    the values are the task's own, not credentials the caller passed.
    """
    services = prepared_compose_services(task_dir, environment)
    return externalize_env(services, os.environ) if services is not None else None


def _externalized_sandbox_services(task_dir: Path, environment: PreparedHarborEnvironment) -> SandboxServices | None:
    """The task's helpers for a sandbox backend, their env values swapped for templates as for OpenSandbox."""
    helpers = prepared_sandbox_services(task_dir, environment)
    if helpers is None:
        return None
    return SandboxServices.model_validate(externalize_env(helpers.model_dump(mode="json"), os.environ))


def trial_artifacts(config: HarborRuntimeConfig, spec: HarborTaskJobSpec) -> list[str | ArtifactConfig]:
    """Every artifact entry Harbor collects in the task's trials: the run's, the task's and each step's."""
    return [*run_artifacts(config), *own_artifacts(spec)]


def run_artifacts(config: HarborRuntimeConfig) -> list[str | ArtifactConfig]:
    """The artifact entries the run adds to every task: its ``trace_dir``, as Harbor's runtime adds it, and its
    ``artifacts``. Both name paths in the main container."""
    traces = [config.trace_dir] if config.trace_dir is not None else []
    return [*traces, *config.artifacts]


def own_artifacts(spec: HarborTaskJobSpec) -> list[str | ArtifactConfig]:
    """The artifact entries of the task's ``task.toml``, its steps' included: what its images' build labels listed.

    Read as the image build reads them (``task_artifacts``). The run's own artifacts (:func:`run_artifacts`) aren't
    among them, because the images were built before any run named them.
    """
    return [
        artifact
        for task in spec.spec.tasks
        if isinstance(task.spec, ResolvedHarborTaskDefinition)
        for artifact in task_artifacts(task.spec.config)
    ]


def image_entrypoints(environment: PreparedHarborEnvironment) -> dict[str, list[str]]:
    """Each prepared sandbox image's own ``ENTRYPOINT``, by reference, for the images Builder recorded it for.

    OpenSandbox replaces a container's entrypoint, so the sandbox restores its image's from here. An image that has
    none maps to an empty list; one Builder didn't record is left out, and starts as it did before.
    """
    images = [environment.agent, *([environment.verifier] if environment.verifier is not None else [])]
    return {
        image.image_ref: list(image.runtime_config.entrypoint or [])
        for image in images
        if image.runtime_config is not None
    }


ATTEMPT_LABEL = "nemo-attempt"
"""The label naming the Jobs attempt that created a sandbox, so one attempt's sweep never deletes a rerun's sandboxes."""


def task_sandbox_labels(spec: HarborTaskJobSpec) -> dict[str, str]:
    """The labels every sandbox of the task carries, whichever Job or attempt created it."""
    return {"nemo-run": spec.run_id, "nemo-task-index": str(spec.task_index)}


def sandbox_attempt(ctx: JobContext, spec: HarborTaskJobSpec) -> str:
    """This attempt's ``ATTEMPT_LABEL`` value.

    Every platform task Job has an attempt ID. Only a local run lacks one, and it has no reruns to tell apart, so
    it falls back to the Job, then the run.
    """
    return ctx.attempt_id or ctx.job_id or spec.run_id


def image_workdirs(environment: PreparedHarborEnvironment) -> dict[str, str]:
    """Each prepared sandbox image's own ``WORKDIR``, by reference, for the images Builder recorded one for.

    A sandbox backend that starts commands elsewhere runs them here, and checks before creating the sandbox that it
    can make this directory writable. An image with no ``WORKDIR``, or one Builder didn't record, is left out.
    """
    images = [environment.agent, *([environment.verifier] if environment.verifier is not None else [])]

    return {
        image.image_ref: image.runtime_config.working_dir
        for image in images
        if image.runtime_config is not None and image.runtime_config.working_dir
    }


def configure_runtime(
    config: HarborRuntimeConfig,
    ctx: JobContext,
    spec: HarborTaskJobSpec,
    compose_services: dict[str, Any] | None = None,
    *,
    sandbox_services: SandboxServices | None = None,
) -> HarborRuntimeConfig:
    """Select the run's sandbox environment, with its frozen policy, labels and one trial at a time.

    A policy that names a sandbox backend gets ``AgentChannelBackendEnvironment`` (see ``_backend_runtime``); any other
    gets ``NemoOpenSandboxEnvironment``, as follows.

    The request's resource overrides size the agent sandbox only; a separate verifier keeps task.toml's
    resources. Every sandbox gets ``resource_defaults(policy)`` for unset cpus and memory_mb, the values
    submit checked against the profile's ceilings. No Harbor resource mode is set, so every value is a limit.

    No sandbox outlives the run's execution deadline: the environment cuts each sandbox's lifetime to the time
    left when it creates it, so a later one (a retry, a separate verifier) ends then too. A dispatcher that is
    cancelled, OOM-killed or evicted leaks its sandboxes only until the deadline, not for the profile's whole
    ``max_sandbox_lifetime_s``. TODO: the controller deletes them on stop.

    A compose task's services go to the environment as ``compose_services``, and each image's own ``ENTRYPOINT``
    as ``image_entrypoints``. On a backend they go as ``sandbox_services`` instead (see
    :func:`prepared_sandbox_services`).
    """
    policy = spec.sandbox_policy
    deadline = spec.execution_deadline_at
    if deadline.utcoffset() is None:
        deadline = deadline.replace(tzinfo=timezone.utc)

    # A backend run has no OpenSandbox connection, and everything below is OpenSandbox's.
    connection = policy.connection
    if connection is None:
        return _backend_runtime(config, ctx, spec, deadline, sandbox_services)

    # The profile's operator turned the egress check off: this cluster's sandboxes have no sidecar to ask.
    unenforced = policy.egress_verification == "off"
    if unenforced:
        logger.warning(
            "Sandbox profile %s has egress_verification off: the sandboxes of run %s task %d are not checked for "
            "an egress policy, and nothing here stops their code from reaching the network",
            policy.profile,
            spec.run_id,
            spec.task_index,
        )
    kwargs: dict[str, Any] = {
        "domain": connection.domain,
        "protocol": connection.protocol,
        "use_server_proxy": connection.use_server_proxy,
        "ready_timeout_sec": SANDBOX_READY_TIMEOUT_S,
        "request_timeout_sec": connection.request_timeout_s,
        "sandbox_timeout_sec": policy.max_sandbox_lifetime_s,
        "sandbox_expires_at": deadline.isoformat(),
        "trusted_allowed_hosts": trusted_hosts(policy),
        AGENT_CHANNEL_HOSTS_KWARG: list(policy.agent_channel),
        "agent_setup_hosts": agent_setup_hosts(policy, agent_preinstalled=spec.environment.agent_preinstalled),
        "egress_verification": policy.egress_verification,
        "enforce_disk_limit": policy.enforce_disk_limit,
        "max_disk_mb": policy.max_disk_mb,
        "agent_resource_overrides": policy.resource_overrides.model_dump(exclude_none=True),
        "sandbox_resource_defaults": resource_defaults(policy),
        "metadata": {
            "nemo-run": spec.run_id,
            "nemo-task-index": str(spec.task_index),
            "nemo-job": ctx.job_id or spec.run_id,
        },
    }
    if compose_services is not None:
        kwargs["compose_services"] = compose_services
    if entrypoints := image_entrypoints(spec.environment):
        kwargs["image_entrypoints"] = entrypoints
    environment = HarborEnvironmentConfig(import_path=OPENSANDBOX_ENVIRONMENT, kwargs=kwargs)
    update: dict[str, Any] = {"environment": environment, "n_concurrent_trials": 1}
    agent = config.agent_import_path or config.agent_name or "oracle"
    if spec.environment.agent_preinstalled:
        logger.info("Agent %s starts from its agent layer: setup runs without the agent setup egress window", agent)
    elif unenforced:
        if policy.agent_setup_egress:
            logger.info("Agent %s runs setup without the agent setup egress window: egress_verification is off", agent)
    elif policy.agent_setup_egress and (config.agent_dir is not None or agent in UNWRAPPED_AGENTS):
        reason = "a loose agent file (agent_dir)" if config.agent_dir is not None else "it installs nothing"
        logger.info("Agent %s runs setup without the agent setup egress window: %s", agent, reason)
    elif policy.agent_setup_egress:
        update["agent_import_path"] = SETUP_EGRESS_AGENT
        update["agent_kwargs"] = {
            **config.agent_kwargs,
            INNER_AGENT_KWARG: agent,
            SETUP_HOSTS_KWARG: list(policy.agent_setup_egress),
        }
        # Harbor falls back to the global multiplier, then 1.0, when the setup one is unset.
        multiplier = config.agent_setup_timeout_multiplier
        if multiplier is None:
            multiplier = config.timeout_multiplier if config.timeout_multiplier is not None else 1.0
        update["agent_setup_timeout_multiplier"] = setup_timeout_multiplier(agent, multiplier)
    return config.model_copy(update=update)


def _backend_runtime(
    config: HarborRuntimeConfig,
    ctx: JobContext,
    spec: HarborTaskJobSpec,
    deadline: datetime,
    sandbox_services: SandboxServices | None = None,
) -> HarborRuntimeConfig:
    """Run the task's trials in ``AgentChannelBackendEnvironment`` on the policy's backend, one at a time.

    The sandboxes get what an OpenSandbox run's get: the same lifetime and deadline, labels, network rules, agent
    channel, sizing and disk caps. Four things differ:

    - Each sandbox also carries this attempt's label, so the Job's sweeps can tell attempts apart.
    - Each image's recorded ``WORKDIR`` is passed on, and the folders of the task's and the run's artifacts are asked
      for as writable, so a backend that can't make them writable refuses the task before creating its sandbox:
      ``main``'s in every sandbox, the rest only in a separate verifier's.
    - There's no setup window opening extra hosts while the agent installs: the agent installs under the sandbox's
      own rules.
    - A compose task's services go as ``services``, the generic spec's JSON text, not OpenSandbox's pod spec. Their
      env values are templates, as in ``compose_services``.

    The skills directory is asked for only when the run gives the agent skills, because a backend that limits
    writes refuses a directory nothing will use.
    """
    policy = spec.sandbox_policy
    kwargs: dict[str, Any] = {
        # Where the sandboxes run.
        "backend": policy.backend,
        "backend_options": dict(policy.backend_options),
        # How long they may live.
        "ready_timeout_sec": SANDBOX_READY_TIMEOUT_S,
        "sandbox_timeout_sec": policy.max_sandbox_lifetime_s,
        "sandbox_expires_at": deadline.isoformat(),
        # What they may reach.
        "trusted_allowed_hosts": [*policy.egress_allow, *policy.request_egress_allow],
        AGENT_CHANNEL_HOSTS_KWARG: list(policy.agent_channel),
        "platform_egress": policy.platform_egress,
        # How big they are.
        "enforce_disk_limit": policy.enforce_disk_limit,
        "max_disk_mb": policy.max_disk_mb,
        "agent_resource_overrides": policy.resource_overrides.model_dump(exclude_none=True),
        "sandbox_resource_defaults": resource_defaults(policy),
        # How the Job finds them again to clean up.
        "metadata": {
            **task_sandbox_labels(spec),
            "nemo-job": ctx.job_id or spec.run_id,
            ATTEMPT_LABEL: sandbox_attempt(ctx, spec),
        },
        "inject_skills": bool(config.skills),
    }
    if workdirs := image_workdirs(spec.environment):
        kwargs["image_workdirs"] = workdirs
    kwargs |= _artifact_and_service_kwargs(trial_artifacts(config, spec), sandbox_services)

    environment = HarborEnvironmentConfig(import_path=BACKEND_ENVIRONMENT, kwargs=kwargs)
    return config.model_copy(update={"environment": environment, "n_concurrent_trials": 1})


def _artifact_and_service_kwargs(
    artifacts: list[str | ArtifactConfig], sandbox_services: SandboxServices | None
) -> dict[str, Any]:
    """The backend environment's kwargs for the folders the trial's artifacts need, and for a compose task's helpers.

    The folders are asked for, so a backend whose images were made writable there when they were prepared (from
    their build labels) checks it, and one whose weren't refuses the task before it runs. The agent writes main's
    folders; Harbor writes every artifact, a helper's and the run's too, back into a separate verifier's sandbox.
    The run's artifacts aren't in the images' labels, so a backend that has to prepare a folder when it builds the
    image refuses a run that names one outside the task's folders, before any sandbox exists.
    """
    kwargs: dict[str, Any] = {}
    if folders := main_artifact_folders(artifacts):
        kwargs["extra_writable_paths"] = folders
    if folders := artifact_folders(artifacts):
        kwargs["verifier_writable_paths"] = folders

    if sandbox_services is not None:
        kwargs["services"] = sandbox_services_kwarg(sandbox_services)
        # The environment never sees the task's artifacts, and a helper must be able to write the folders Harbor
        # collects from it.
        kwargs["helper_writable_paths"] = _helper_writable_paths(artifacts, sandbox_services)
    return kwargs


def _helper_writable_paths(artifacts: list[str | ArtifactConfig], services: SandboxServices) -> dict[str, list[str]]:
    """The folders each of the task's helpers must write for the trial's ``artifacts``.

    Harbor doesn't check an artifact's service against the compose file, and only reports an artifact it can't
    collect. An entry naming a service this task doesn't have is left out here for the same reason: the environment
    refuses folders for a helper it doesn't run, which would fail the whole trial over one artifact.
    """
    folders = helper_artifact_folders(artifacts)
    helpers = {helper.name for helper in services.services}
    if others := sorted(set(folders) - helpers):
        logger.debug("Artifacts name services this task doesn't have, so no folders are asked for there: %s", others)
    return {name: paths for name, paths in folders.items() if name in helpers}


def bind_task_image(task_dir: Path, image_ref: str, *, verifier_image_ref: str | None = None) -> bool:
    """Point a materialized task at its prepared images; OpenSandbox never builds images.

    ``verifier_image_ref`` is bound only when the task runs its verifier separately; any image the
    task names for the verifier is replaced. Returns whether it was bound. Ported from scaled-evals.

    Raises:
        ValueError: The task's task.toml tables are malformed.
    """
    import tomlkit  # the cpu-tasks group installs it in the dispatcher image
    from tomlkit.items import InlineTable, Table

    task_toml = task_dir / "task.toml"
    document = tomlkit.parse(task_toml.read_text(encoding="utf-8"))

    environment = document.get("environment")
    if environment is None:
        environment = tomlkit.table()
        document["environment"] = environment
    if not isinstance(environment, MutableMapping):
        raise ValueError(f"task [environment] must be a TOML table: {task_toml}")
    environment["docker_image"] = image_ref

    verifier_bound = verifier_image_ref is not None and uses_separate_verifier(document)
    if verifier_bound:
        verifier = document.get("verifier")
        if not isinstance(verifier, MutableMapping):
            raise ValueError(f"task [verifier] must be a TOML table: {task_toml}")
        verifier_environment = verifier.get("environment")
        if verifier_environment is None:
            # Without [verifier.environment], Harbor verifies in a copy of [environment]; make it explicit.
            verifier_environment = tomlkit.table()
            plain = environment.unwrap() if isinstance(environment, Table | InlineTable) else dict(environment)
            for key, value in plain.items():
                verifier_environment[key] = value
            verifier["environment"] = verifier_environment
        if not isinstance(verifier_environment, MutableMapping):
            raise ValueError(f"task [verifier.environment] must be a TOML table: {task_toml}")
        verifier_environment["docker_image"] = verifier_image_ref

    temporary = task_toml.with_suffix(".toml.tmp")
    temporary.write_text(tomlkit.dumps(document), encoding="utf-8")
    os.replace(temporary, task_toml)
    return verifier_bound


def uses_separate_verifier(document: Mapping[str, Any]) -> bool:
    """True when any verify pass of the task runs in its own sandbox, as Harbor 0.20 resolves it."""
    task_mode = _verifier_mode(document.get("verifier")) or "shared"
    steps = document.get("steps") or []
    if not steps:
        return task_mode == "separate"
    for step in steps:
        step_verifier = step.get("verifier") if isinstance(step, Mapping) else None
        if (_verifier_mode(step_verifier) or task_mode) == "separate":
            return True
    return False


def _verifier_mode(verifier: object) -> str | None:
    if not isinstance(verifier, Mapping):
        return None
    mode = verifier.get("environment_mode")
    if mode is not None:
        return str(mode)
    return "separate" if verifier.get("environment") is not None else None
