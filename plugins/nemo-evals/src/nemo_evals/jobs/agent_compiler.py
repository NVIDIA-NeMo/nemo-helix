# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Plugin-native agent-evaluation job compiler.

Parallels :mod:`nemo_evals.jobs.compiler` (row/model eval), emitting an
``agent-evaluate`` step in the platform task environment and, for FileSet-backed
Gym targets, a preceding ``stage-environment`` step. Standard and sandboxed
targets use ``cpu-tasks``; colocated Gym targets use ``gym-tasks``. Metric/endpoint
secrets are surfaced as ``from_secret`` environment variables, as are the
``env_secrets`` an agent *runner* target declares for its harness.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass

from nemo_evals.config import config, platform_config
from nemo_evals.gym_versions import GymVersionError, approved_gym_version, gym_version_image
from nemo_evals.jobs.agent_spec import (
    AgentEvalSpec,
    AgentTarget,
    FabricRunnerTarget,
    GymRunnerTarget,
    HarborRunnerTarget,
    ModelTarget,
    RegisteredAgentSource,
    Target,
    agent_files,
    registered_agent_config,
)
from nemo_evals.jobs.attempt_tasks import step_config_without_tasks
from nemo_evals.jobs.environment_stage import EnvironmentStageSpec
from nemo_evals.jobs.fabric_harness_packages import fabric_harness_requirements
from nemo_evals.jobs.gateway_models import add_gateway_key_placeholder
from nemo_evals.jobs.gym_registered_agent_package import GymRegisteredAgentPackageSpec, host_gym_revision
from nemo_evals.jobs.gym_sandbox import (
    SandboxPlan,
    SandboxUnavailableError,
    resolve_sandbox_plan,
    staged_environment_mount_path,
)
from nemo_evals.jobs.secret_env import GYM_REVISION_ENVVAR, GYM_SANDBOX_PLAN_ENVVAR, build_task_environment
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    EnvironmentVariable,
    HelixJobSpec,
    HelixJobStep,
    SubprocessExecutionProviderSpec,
)
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.image import get_qualified_image

AGENT_EVAL_STEP_NAME = "agent-evaluate"

#: Container wiring for agent-evaluate steps, run via ``python -m``. Colocated Gym targets use a
#: dedicated image because NeMo Gym requires Ray. Sandboxed Gym targets only orchestrate the separate
#: Gym host, so they use the shared CPU task image.
AGENT_EVAL_IMAGE = "nhx-tasks"
GYM_AGENT_EVAL_IMAGE = "nhx-gym-tasks"
AGENT_EVAL_ENTRYPOINT = ["python", "-m"]
GYM_AGENT_EVAL_ENTRYPOINT = ["/app/.venv/bin/python", "-m"]
AGENT_EVAL_COMMAND = ["nemo_evals.tasks.agent_evaluate"]
ENVIRONMENT_STAGE_STEP_NAME = "stage-environment"
ENVIRONMENT_STAGE_COMMAND = ["nemo_evals.tasks.stage_environment"]

#: The largest step config this compiler emits, as the Kubernetes backends serialize it into a ConfigMap.
#: Kubernetes caps a ConfigMap at 1 MiB including its metadata; this leaves room for that metadata, so an
#: oversized job is refused at submit instead of failing when its step is scheduled.
MAX_STEP_CONFIG_BYTES = 1_000_000


@dataclass(frozen=True)
class _AgentEvalCPUStep:
    step: HelixJobStep
    executor: CPUExecutionProviderSpec


@dataclass(frozen=True)
class _AgentEvalCPUCompilation:
    platform_spec: HelixJobSpec
    eval_step: HelixJobStep
    executor: CPUExecutionProviderSpec


def compile_agent_eval_job(
    spec: AgentEvalSpec,
    *,
    profile: str | None = None,
    use_subprocess: bool = False,
) -> HelixJobSpec:
    """Compile a canonical agent-evaluation spec into a plugin-native platform job."""
    if not use_subprocess:
        return _compile_agent_eval_cpu_job(spec, profile=profile).platform_spec

    sandbox_plan = _sandbox_plan(spec, profile=profile)
    steps = []
    staged = _staged_fileset(spec, sandbox_plan=sandbox_plan)
    if staged is not None:
        steps.append(_environment_stage_step(staged, profile, use_subprocess=use_subprocess))

    steps.append(
        _agent_eval_step(
            spec,
            profile,
            use_subprocess=use_subprocess,
            sandbox_plan=sandbox_plan,
        )
    )

    _require_step_configs_fit(steps)
    return HelixJobSpec(steps=steps)


def _compile_agent_eval_cpu_job(
    spec: AgentEvalSpec,
    *,
    profile: str | None = None,
) -> _AgentEvalCPUCompilation:
    """Compile agent evaluation with a CPU executor and return the final step's executor."""
    sandbox_plan = _sandbox_plan(spec, profile=profile)
    steps = []
    staged = _staged_fileset(spec, sandbox_plan=sandbox_plan)
    if staged is not None:
        steps.append(_environment_stage_step(staged, profile, use_subprocess=False))

    eval_step = _agent_eval_cpu_step(spec, profile, sandbox_plan=sandbox_plan)
    steps.append(eval_step.step)
    _require_step_configs_fit(steps)
    return _AgentEvalCPUCompilation(
        platform_spec=HelixJobSpec(steps=steps),
        eval_step=eval_step.step,
        executor=eval_step.executor,
    )


def _require_step_configs_fit(steps: list[HelixJobStep]) -> None:
    """Refuse a job whose step config Kubernetes can't hold in a ConfigMap.

    Tasks and trials are read from the job attempt instead (see :mod:`nemo_evals.jobs.attempt_tasks`), so
    what can still grow is the target (a registered agent's resolved config) and the staging step's spec.

    Raises:
        HelixJobCompilationError: A step config is larger than :data:`MAX_STEP_CONFIG_BYTES`.
    """
    for step in steps:
        size = len(json.dumps(step.config).encode("utf-8"))
        if size > MAX_STEP_CONFIG_BYTES:
            raise HelixJobCompilationError(
                f"the {step.name!r} step's config is {size} bytes, over the {MAX_STEP_CONFIG_BYTES}-byte limit a "
                "Kubernetes ConfigMap can hold; shrink the agent's config or the files it inlines"
            )


def _secret_refs(spec: AgentEvalSpec) -> Iterator[tuple[str, str]]:
    """Yield ``(env_name, secret_name)`` for each metric secret and the endpoint target's api key."""
    for task in spec.tasks:
        metrics = task.spec.metrics
        for bundle in metrics:
            for env_name, secret_ref in bundle.secrets.items():
                yield env_name, secret_ref.root

    # A runner target may need credentials of its own -- a Gym environment's, Harbor agent's, or Fabric
    # harness's model API key reaches it through the OS environment, not through an endpoint spec.
    if isinstance(spec.target, (FabricRunnerTarget, GymRunnerTarget, HarborRunnerTarget)):
        for env_name, secret_ref in spec.target.env_secrets.items():
            yield env_name, secret_ref.root

    endpoint = None
    if isinstance(spec.target, ModelTarget):
        endpoint = spec.target.model
    elif isinstance(spec.target, AgentTarget):
        endpoint = spec.target.agent
    if endpoint is not None and endpoint.api_key_secret is not None and endpoint.api_key_env:
        yield endpoint.api_key_env, endpoint.api_key_secret.root


def _gym_version(target: Target | None) -> str | None:
    """The Gym version a job names, if any."""
    return target.gym_version if isinstance(target, GymRunnerTarget) else None


def _agent_eval_image(*, is_colocated_gym: bool, gym_version: str | None = None) -> str:
    if is_colocated_gym:
        if gym_version is not None:
            return gym_version_image(config.gym_versions, gym_version, "tasks_image")
        return config.gym_tasks_image or get_qualified_image(GYM_AGENT_EVAL_IMAGE)
    return config.container_image_ref or get_qualified_image(AGENT_EVAL_IMAGE)


def _agent_eval_step(
    spec: AgentEvalSpec,
    profile: str | None,
    *,
    use_subprocess: bool,
    sandbox_plan: SandboxPlan | None,
) -> HelixJobStep:
    """Build the evaluation step, including the sandbox plan when Gym runs sandboxed."""
    if not use_subprocess:
        return _agent_eval_cpu_step(spec, profile, sandbox_plan=sandbox_plan).step

    is_gym_target = isinstance(spec.target, GymRunnerTarget)
    is_colocated_gym = is_gym_target and sandbox_plan is None
    if is_colocated_gym and _gym_version(spec.target) is not None:
        raise GymVersionError(
            "`gym_version` can't be chosen on this execution profile: its jobs run as processes on the host and use "
            "the `gym` on the host's PATH. Choose a profile that runs containers or sandboxes, or omit `gym_version`."
        )
    image = _agent_eval_image(is_colocated_gym=is_colocated_gym)
    executor = _executor(
        profile=profile,
        image=image,
        entrypoint=GYM_AGENT_EVAL_ENTRYPOINT if is_colocated_gym else AGENT_EVAL_ENTRYPOINT,
        command=AGENT_EVAL_COMMAND,
        use_subprocess=use_subprocess,
    )
    return HelixJobStep(
        name=AGENT_EVAL_STEP_NAME,
        executor=executor,
        config=step_config_without_tasks(spec.model_dump(mode="json")),
        environment=_environment(spec, sandbox_plan=sandbox_plan),
    )


def _agent_eval_cpu_step(
    spec: AgentEvalSpec,
    profile: str | None,
    *,
    sandbox_plan: SandboxPlan | None,
) -> _AgentEvalCPUStep:
    """Build the CPU-backed evaluation step and keep its concrete executor type."""
    is_gym_target = isinstance(spec.target, GymRunnerTarget)
    is_colocated_gym = is_gym_target and sandbox_plan is None
    image = _agent_eval_image(is_colocated_gym=is_colocated_gym, gym_version=_gym_version(spec.target))
    executor = CPUExecutionProviderSpec(
        profile=profile or "default",
        provider="cpu",
        container=ContainerSpec(
            image=image,
            entrypoint=GYM_AGENT_EVAL_ENTRYPOINT if is_colocated_gym else AGENT_EVAL_ENTRYPOINT,
            command=AGENT_EVAL_COMMAND,
        ),
    )
    step = HelixJobStep(
        name=AGENT_EVAL_STEP_NAME,
        executor=executor,
        config=step_config_without_tasks(spec.model_dump(mode="json")),
        environment=_environment(spec, sandbox_plan=sandbox_plan),
    )
    return _AgentEvalCPUStep(step=step, executor=executor)


def _sandbox_plan(spec: AgentEvalSpec, *, profile: str | None) -> SandboxPlan | None:
    """Resolve the deployment-selected Gym sandbox plan once during compilation."""
    if not isinstance(spec.target, GymRunnerTarget):
        return None
    plan = resolve_sandbox_plan(
        config,
        spec.target,
        sandbox_server_protocol=platform_config.sandbox_server_protocol,
        profile=profile,
    )
    if plan is not None and spec.target.gateway_model is not None:
        raise SandboxUnavailableError(
            "`gateway_model` is not yet supported for sandboxed Gym execution; use a colocated execution profile "
            "or configure `hydra_params` and `env_secrets` directly"
        )
    return plan


def _environment(spec: AgentEvalSpec, *, sandbox_plan: SandboxPlan | None) -> list[EnvironmentVariable]:
    """The step's environment: secret refs, the chosen Gym version's commit, and the sandbox plan, where they apply.

    Resolving the plan here rather than in the job is what makes the operator's configuration reach
    the run at all -- see :class:`nemo_evals.jobs.gym_sandbox.SandboxPlan`. It also moves the
    sandbox-capability gates to submit time, so a deployment that cannot sandbox is refused with a
    message naming the setting instead of failing partway through an evaluation.
    """
    environment = add_gateway_key_placeholder(build_task_environment(_secret_refs(spec)), spec.target)
    gym_version = _gym_version(spec.target)
    if gym_version is not None:
        approved = approved_gym_version(config.gym_versions, gym_version)
        environment.append(EnvironmentVariable(name=GYM_REVISION_ENVVAR, value=approved.gym_revision))
    if sandbox_plan is None:
        return environment
    environment.append(EnvironmentVariable(name=GYM_SANDBOX_PLAN_ENVVAR, value=sandbox_plan.serialized()))
    return environment


def _staged_fileset(spec: AgentEvalSpec, *, sandbox_plan: SandboxPlan | None = None) -> EnvironmentStageSpec | None:
    """What the evaluation step needs on job storage before it starts, if anything.

    A Gym target stages its environment package, plus, for a registered agent, that agent's Ethos files
    and the generated package that runs it; a Fabric or Harbor target running a registered agent stages
    the agent's Ethos files (skills and prompts its config refers to by relative path), and a Harbor target
    stages the skills its run gives a built-in agent.

    ``sandbox_plan`` says where the Gym host will find the staged environment, which a registered agent's
    package names in its own config.
    """
    target = spec.target
    if isinstance(target, GymRunnerTarget):
        if isinstance(target.source, RegisteredAgentSource):
            _require_gym_runs_registered_agents(target.gym_version)
            agent_config = registered_agent_config(target) or {}
            return EnvironmentStageSpec(
                environment=target.environment,
                agent_files=agent_files(target),
                gym_registered_agent=GymRegisteredAgentPackageSpec(
                    agent=target.source.agent,
                    resolved_config=agent_config,
                    requirements=fabric_harness_requirements(agent_config["harness"]["adapter_id"], companions=False),
                    environment_mount_path=staged_environment_mount_path(sandbox_plan),
                ),
            )
        return EnvironmentStageSpec(environment=target.environment) if target.environment is not None else None
    if isinstance(target, (FabricRunnerTarget, HarborRunnerTarget)):
        files = agent_files(target)
        return EnvironmentStageSpec(environment=files) if files is not None else None
    return None


def _require_gym_runs_registered_agents(gym_version: str | None) -> None:
    """Refuse a chosen Gym that isn't the build a registered agent's package is resolved for.

    The staging step resolves the agent's wheels against the default Gym host's lock, so on another build they
    could replace packages that Gym depends on.
    """
    if gym_version is None:
        return
    approved = approved_gym_version(config.gym_versions, gym_version).gym_revision
    default = host_gym_revision()
    if approved != default:
        raise GymVersionError(
            f"`gym_version` {gym_version!r} can't run a registered agent. Registered agents are packaged for this "
            f"release's default Gym, commit {default}, and this version is commit {approved}. Omit `gym_version`, or "
            "select a Gym agent by `source.component`."
        )


def _environment_stage_step(
    stage_spec: EnvironmentStageSpec,
    profile: str | None,
    *,
    use_subprocess: bool,
    image: str | None = None,
) -> HelixJobStep:
    """Stage FileSets, and a registered Gym agent's package, into the job PVC before evaluation.

    ``image`` defaults to the platform tasks image; a taskset run's task Job passes its pinned dispatcher image.
    """
    image = image or get_qualified_image(AGENT_EVAL_IMAGE)
    return HelixJobStep(
        name=ENVIRONMENT_STAGE_STEP_NAME,
        executor=_executor(
            profile=profile,
            image=image,
            entrypoint=AGENT_EVAL_ENTRYPOINT,
            command=ENVIRONMENT_STAGE_COMMAND,
            use_subprocess=use_subprocess,
        ),
        config=stage_spec.model_dump(mode="json", exclude_none=True),
        environment=build_task_environment(()),
    )


def _executor(
    *,
    profile: str | None,
    image: str,
    entrypoint: list[str],
    command: list[str],
    use_subprocess: bool,
) -> CPUExecutionProviderSpec | SubprocessExecutionProviderSpec:
    """Select the command form appropriate for the resolved execution profile."""
    resolved_profile = profile or "default"
    if use_subprocess:
        return SubprocessExecutionProviderSpec(
            profile=resolved_profile,
            provider="subprocess",
            command=[*AGENT_EVAL_ENTRYPOINT, *command],
        )

    return CPUExecutionProviderSpec(
        profile=resolved_profile,
        provider="cpu",
        container=ContainerSpec(image=image, entrypoint=entrypoint, command=command),
    )
