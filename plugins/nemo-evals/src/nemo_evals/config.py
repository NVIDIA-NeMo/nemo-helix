# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration namespace for the evals plugin."""

from __future__ import annotations

import posixpath
from typing import Any, ClassVar, Literal, Self

from nemo_evals.harbor.remote.profile import PINNED_IMAGE_REF_PATTERN, OpenSandboxClientSettings
from nemo_evals.sandbox_quantity import quantity_bytes
from nemo_helix_plugin.config import NemoConfig, get_platform_config
from nhx_evals_sdk.agent_eval.runtimes.provenance import credential_shaped_settings
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import SettingsConfigDict

#: Where the sandboxed Gym host finds the job's directories unless the deployment moves them.
DEFAULT_SANDBOX_JOB_MOUNT_ROOT = "/job"


class HarborSandboxProfileConfig(BaseModel):
    """One named sandbox profile for Harbor task Jobs (M2 story 3, trimmed for M2 story 0).

    By default a profile's sandboxes run on the platform's OpenSandbox server. The server address and API key
    come from the platform's ``sandbox_*`` settings, not from here: a profile only tunes the client and sets
    egress, resource ceilings and lifetimes. The sandbox template is the OpenSandbox server's own: 1.1.1 can't
    select one per sandbox.

    A profile that names a ``backend`` runs them on that registered sandbox backend instead, so a deployment can
    offer another sandbox service without changing how runs are submitted. The settings only OpenSandbox honours
    are refused on such a profile, rather than silently ignored.
    """

    # A validation error would otherwise quote the input, which can be the very credential it's refusing.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    #: Settings only the OpenSandbox path reads, refused on a profile that names a backend.
    OPENSANDBOX_ONLY_FIELDS: ClassVar[tuple[str, ...]] = (
        "connection",
        "egress_verification",
        "agent_setup_egress",
        "gpu_types",
    )

    backend: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The name of a sandbox backend registered in the `nhx_sandbox.backends` entry-point group, to run this "
            "profile's sandboxes on. The package that registers it must be installed where the task Job runs "
            "Harbor. Unset runs them on the platform's OpenSandbox server."
        ),
    )
    backend_options: dict[str, Any] = Field(
        default={},
        description=(
            "The backend's own settings, passed to it as given. Every run's plan and Harbor's job files keep a "
            "copy, so point to a file that holds a credential, by its absolute path under an option ending in "
            "`_file` or `_path`, never to the credential itself."
        ),
    )
    platform_egress: bool = Field(
        default=False,
        description=(
            "Run the backend's sandboxes under their platform's own network rules instead of `egress_allow`, for a "
            "backend that can't set egress per sandbox. Only public tasks run then, and the profile lists no "
            "`egress_allow` or `agent_channel` hosts, since nothing would apply them. Off, such a backend refuses "
            "every task. Only with `backend`."
        ),
    )
    max_helper_services: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Lets the profile run compose tasks on the backend, with at most this many compose services besides "
            "`main` as helper containers. Unset, submit refuses every compose task "
            "(`multi_container_not_yet_supported`): set it only for a backend that runs helper containers, to no "
            "more than its sandboxes hold. Submit refuses a task with more before anything is built, and the "
            "backend checks its own limits again when it creates the sandbox. Only with `backend`."
        ),
    )
    max_helper_shm_mib: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Largest `shm_size`, in MiB, a compose service may ask for on the backend, checked at submit like "
            "`max_helper_services`. Unset leaves it to the backend, which checks it when it creates the sandbox. "
            "Only with `backend`."
        ),
    )
    connection: OpenSandboxClientSettings = Field(default_factory=OpenSandboxClientSettings)
    egress_allow: tuple[str, ...] = Field(
        default=(),
        description="Hostnames, IPs or CIDRs every sandbox may reach; no port. Everything else is denied.",
    )
    agent_channel: tuple[str, ...] = Field(
        default=(),
        description=(
            "Hosts a no-network or allowlist task's sandbox may also reach (e.g. the inference gateway), so an "
            "agent running in the sandbox can call its model. Empty keeps no-network tasks fully closed and "
            "allowlist tasks to their own hosts."
        ),
    )
    agent_setup_egress: tuple[str, ...] = Field(
        default=(),
        description=(
            "Hosts the sandbox may also reach while the agent's setup() runs (package registries, release "
            "downloads), on top of the task's own policy in any network mode. They are removed before anything "
            "else runs, and processes started during setup that still hold a connection outside the sandbox are "
            "killed. Empty adds nothing to the task's policy during setup."
        ),
    )
    egress_verification: Literal["off", "default_action", "strict"] = Field(
        default="strict",
        description=(
            "How a sandbox's egress policy is checked once it is created. `strict` and `default_action` read it "
            "back from the sandbox and fail the trial on a mismatch. `off` reads nothing back and never changes "
            "the policy: for a cluster whose sandboxes can't run the egress sidecar, where nothing enforces the "
            "policy and a task's code reaches whatever the cluster's network lets it. Only for tasks and agents "
            'you trust. Write it quoted, `"off"`: YAML reads a bare `off` as the boolean false.'
        ),
    )
    restricted: bool = Field(
        default=False,
        description=(
            "Only a caller who holds `evaluator.sandbox-profiles.restricted.admin` in the run's workspace may "
            "submit a run with this profile: the workspace's Admin role and the `EvalsRestrictedSandbox` role "
            "grant it. For a profile that relaxes egress or isolation. With authentication off nobody can be "
            "granted the permission, so a restricted profile is refused for every caller."
        ),
    )
    max_sandbox_lifetime_s: int = Field(
        default=8 * 3600 + 30 * 60, ge=1, description="OpenSandbox TTL backstop: longest trial plus margin."
    )
    scoring_reserve_s: int = Field(default=600, ge=0)
    unschedulable_after_s: int = Field(default=600, ge=1)
    stale_attempt_cleanup_timeout_s: int = Field(default=300, ge=1)
    image_reference_mode: Literal["digest", "tag"] = "digest"
    max_cpus: int | None = Field(
        default=None, gt=0, description="Largest execution.sandbox.cpus a request may ask for; None means no ceiling."
    )
    max_memory_mb: int | None = Field(
        default=None,
        gt=0,
        description="Largest execution.sandbox.memory_mb a request may ask for; None means no ceiling.",
    )
    max_storage_mb: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Largest execution.sandbox.storage_mb a request may ask for; None means no ceiling. "
            "While enforce_disk_limit is on, max_disk_mb caps requests too."
        ),
    )
    enforce_disk_limit: bool = Field(
        default=True,
        description=(
            "Cap each sandbox's ephemeral storage at its task's storage_mb; Kubernetes evicts a pod that "
            "exceeds it. Turn off only where the sandbox runtime doesn't enforce the limit."
        ),
    )
    max_disk_mb: int | None = Field(
        default=131_072,
        gt=0,
        description=(
            "Ceiling on that limit, in MB, so a task asking for more than any node holds can't leave its pod "
            "unschedulable: a larger task.toml storage_mb is clamped, a larger request override is rejected. "
            "None applies each task's value as given."
        ),
    )
    max_gpus: int = Field(
        default=0,
        ge=0,
        description=(
            "Most GPUs a sandbox may request (task.toml gpus); 0 refuses GPU tasks. A sandbox gets them as "
            "nvidia.com/gpu, so the cluster needs GPU nodes the sandboxes can be scheduled on."
        ),
    )
    gpu_types: tuple[str, ...] = Field(
        default=(),
        description=(
            "GPU types this profile's sandboxes get, as tasks name them in gpu_types (e.g. A100). A task "
            "that accepts only other types is refused, so it never runs on a GPU it didn't ask for. Sandboxes "
            "aren't pinned to a type: list only types that every GPU node they can land on has."
        ),
    )

    def storage_request_ceilings(self) -> list[tuple[str, int]]:
        """The ceilings a request's ``execution.sandbox.storage_mb`` must stay within, each with its key.

        ``max_storage_mb`` when set, and ``max_disk_mb`` while ``enforce_disk_limit`` is on: an override above
        the enforced disk cap is refused, so the sandbox never gets less disk than the run asked for.
        """
        ceilings = [("max_storage_mb", self.max_storage_mb)]
        if self.enforce_disk_limit:
            ceilings.append(("max_disk_mb", self.max_disk_mb))
        return [(name, limit) for name, limit in ceilings if limit is not None]

    @field_validator("egress_verification", mode="before")
    @classmethod
    def _bare_off_is_a_yaml_boolean(cls, value: object) -> object:
        # Helm values and the platform config are YAML 1.1, where a bare off, no or false is the boolean false.
        if value is False:
            raise ValueError(
                'egress_verification came out of YAML as the boolean false: write "off" in quotes to turn the check off'
            )
        return value

    @model_validator(mode="after")
    def _backend_settings_fit_the_backend(self) -> Self:
        """Refuse settings that would be silently ignored where the profile's sandboxes run.

        Checked when the deployment starts, so a mistake fails once there rather than in every run.

        Raises:
            ValueError: An OpenSandbox profile sets backend settings, or a backend profile sets hosts its platform's
                rules wouldn't apply, sets OpenSandbox-only settings, or holds something shaped like a credential.
        """
        # An OpenSandbox profile: the backend settings mean nothing there.
        if self.backend is None:
            if self.backend_options or self.platform_egress:
                raise ValueError(
                    "backend_options and platform_egress need a backend: OpenSandbox profiles take neither"
                )
            if self.max_helper_services is not None or self.max_helper_shm_mib is not None:
                raise ValueError(
                    "max_helper_services and max_helper_shm_mib need a backend: an OpenSandbox profile bounds "
                    "compose services with max_cpus and max_memory_mb"
                )
            return self

        # Under the platform's network rules, the profile's own hosts would never be applied.
        if self.platform_egress and (self.egress_allow or self.agent_channel):
            raise ValueError(
                "platform_egress uses the platform's network rules, so the profile can't also list egress_allow or "
                "agent_channel hosts: nothing would apply them"
            )

        # Settings only the OpenSandbox environment reads. Compared with their defaults rather than with what was set,
        # because the platform's settings loader dumps and revalidates a profile, which sets every field.
        fields = type(self).model_fields
        if ignored := [
            name
            for name in self.OPENSANDBOX_ONLY_FIELDS
            if getattr(self, name) != fields[name].get_default(call_default_factory=True)
        ]:
            raise ValueError(
                f"{', '.join(ignored)} only apply to OpenSandbox; a profile on the {self.backend!r} backend can't "
                "use them"
            )

        # The same rule the task Job's Harbor config applies later, checked here so a deployment that breaks it
        # fails at startup rather than in every run's task Jobs.
        if secrets := credential_shaped_settings(self.backend_options):
            raise ValueError(
                f"backend_options {', '.join(secrets)} look like credentials: every run's plan keeps these options, "
                "so point to a file that holds the credential instead, by its absolute path under an option ending "
                "in _file or _path"
            )
        return self


class HarborTaskJobsConfig(BaseModel):
    """Operator settings that enable Kubernetes taskset runs (``evals.runs.harbor``)."""

    model_config = ConfigDict(extra="forbid")

    agent_layers: bool = Field(
        default=True,
        description=(
            "Start each trial from its task's agent layer (the task's image with the run's agent already installed) "
            "when one is ready, so the trial's setup only checks the install and opens no setup egress. Submit starts "
            "the layers that aren't built yet, and each task waits for its own. False runs every trial on the plain "
            "task image."
        ),
    )
    agent_layer_wait_seconds: int = Field(
        default=1_800,
        gt=0,
        description=(
            "How long a run's tasks wait for agent layers still building at submit (30 min). Past it, a task whose "
            "layer isn't ready runs on the plain task image and installs the agent in setup."
        ),
    )

    dispatcher_image: str | None = Field(
        default=None,
        pattern=PINNED_IMAGE_REF_PATTERN,
        description=(
            "Task Job image, pinned by digest: nemo-evals plus the Harbor OpenSandbox environment, and the package "
            "of every sandbox backend a profile names. "
            "Unset uses the platform's nhx-tasks image, the same release as the API: the run plan stores "
            "nhx-tasks:<platform.image_tag> by tag, so image_tag must be immutable (a release tag, never re-pushed)."
        ),
    )
    dispatcher_profiles: tuple[str, ...] = Field(
        default=("default",),
        min_length=1,
        description=(
            "Jobs execution profiles a request may name as execution.dispatcher_profile; the default nhx-tasks "
            "dispatcher is used when a request names none."
        ),
    )
    sandbox_profiles: dict[str, HarborSandboxProfileConfig] = Field(
        min_length=1, description="Named sandbox profiles; a request picks one with execution.sandbox.profile."
    )
    default_sandbox_profile: str = Field(
        default="harbor-standard",
        min_length=1,
        description="The sandbox_profiles key a request gets when execution.sandbox.profile is omitted.",
    )

    @model_validator(mode="after")
    def _default_profile_exists(self) -> Self:
        if self.default_sandbox_profile not in self.sandbox_profiles:
            names = ", ".join(sorted(self.sandbox_profiles))
            raise ValueError(
                f"default_sandbox_profile {self.default_sandbox_profile!r} isn't a sandbox_profiles key ({names})"
            )
        return self


class RunControllerConfig(BaseModel):
    """The run controller's caps and timing, under evals.runs.controller.

    Read when the controller starts (config is cached per process): a change takes effect after the
    core-controller pod restarts, and runs already going pick it up. Lowering a cap cancels nothing; new
    task Jobs wait until the count is below it.
    """

    model_config = ConfigDict(extra="forbid")

    interval_seconds: float = Field(
        default=20.0,
        gt=0,
        description="Time between controller cycles. The controller reports itself unhealthy after 3 intervals without one.",
    )
    max_cluster_concurrent_jobs: int = Field(
        default=50, gt=0, description="Task Jobs at once across every run in every workspace."
    )
    max_concurrent_task_jobs_per_creator: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Task Jobs at once across all of one creator's runs; None for no per-creator cap. With auth off every "
            "run belongs to user:development, so any value acts as a second, smaller cluster cap."
        ),
    )
    default_max_concurrent_task_jobs: int | None = Field(
        default=20,
        gt=0,
        description=(
            "Task Jobs at once for one run. Takes precedence over the request's max_concurrent_task_jobs: "
            "a request may ask for fewer, never more. None leaves only the request's value."
        ),
    )
    create_grace_seconds: int = Field(
        default=600,
        ge=60,
        description=(
            "How long after a task Job create with an unknown outcome a 404 or stepless read of the Job is "
            "conclusive: Jobs keeps saving after the controller's client times out. At least 60 s, twice the "
            "controller's 30 s create timeout."
        ),
    )
    settle_concurrency: int = Field(
        default=8,
        ge=1,
        description=(
            "Open runs settled at once in a cycle's settle phase (reads, settles, stops, bundles). It takes no slot, "
            "so the caps don't depend on it; 1 settles them one after another."
        ),
    )
    max_creates_per_cycle: int = Field(
        default=10,
        ge=2,
        description=(
            "Task Job creates a cycle attempts, new grants and retries of creates whose Job wasn't found alike. "
            "Retries get up to half while grants are due, and the rest when none are. At least 2, so retries "
            "always get one."
        ),
    )

    @model_validator(mode="after")
    def _creator_cap_within_cluster_cap(self) -> Self:
        cap = self.max_concurrent_task_jobs_per_creator
        if cap is not None and cap > self.max_cluster_concurrent_jobs:
            raise ValueError(
                "runs.controller.max_concurrent_task_jobs_per_creator must be ≤ runs.controller.max_cluster_concurrent_jobs"
            )
        return self


class TasksetRunsConfig(BaseModel):
    """Operator budgets under evals.runs.

    Construction produces validated execution and finalization budgets for submit;
    the default execution timeout cannot exceed the maximum callers may request.

    Environment overrides use JSON, e.g.
    ``NEMO_EVALS_RUNS='{"default_timeout_seconds": 7}'``: the settings delimiter
    splits underscores, so flat environment names cannot address these fields.
    """

    model_config = ConfigDict(extra="forbid")

    default_timeout_seconds: int = Field(
        default=86_400,
        gt=0,
        description="Run budget when the request omits timeout_seconds (24 h; TB3 with 10 slots needs ~16 h).",
    )
    max_timeout_seconds: int = Field(
        default=259_200, gt=0, description="Largest timeout_seconds a request may ask for (72 h)."
    )
    queue_timeout_seconds: int = Field(
        default=172_800,
        gt=0,
        description="How long an accepted run may wait for its first task slot (48 h); past it, the run expires.",
    )
    finalization_grace_seconds: int = Field(
        default=1_800,
        gt=0,
        description=(
            "Time after the execution deadline to finish scoring and bundling (30 min): an expired run's Jobs "
            "must end and the tasks that finished must be bundled by then."
        ),
    )
    harbor: HarborTaskJobsConfig | None = Field(
        default=None, description="Kubernetes taskset runs; None leaves them off in this deployment."
    )
    controller: RunControllerConfig = Field(
        default_factory=RunControllerConfig, description="The run controller's task Job caps and timing."
    )

    @model_validator(mode="after")
    def _default_within_max(self) -> Self:
        """Validate the relationship between this instance's parsed execution budgets.

        Returns:
            These settings unchanged when the default timeout fits within the maximum.

        Raises:
            ValueError: The default timeout exceeds the maximum allowed timeout.
        """
        if self.default_timeout_seconds > self.max_timeout_seconds:
            raise ValueError("runs.default_timeout_seconds must be ≤ runs.max_timeout_seconds")
        return self


#: Smallest container storage an operator may configure. It catches a unit typo such as "30" (30 bytes); a real
#: environment needs as much as its images unpack to.
MIN_CONTAINER_STORAGE_BYTES = 2**30


#: The end of ``min_dispatch_budget_s``, kept for reporting a rollout that never finishes before collection ends.
#: Longer than the session waits for a host that stopped answering (``_LOST_REPLY_GRACE_S`` plus
#: ``_RELEASE_TIMEOUT_S`` in ``sandboxed_gym``).
ROLLOUT_REPORT_MARGIN_S = 120


class GymSandboxLimits(BaseModel):
    """Operator limits for an execution profile running long Gym episodes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host_ttl_s: int = Field(gt=0)
    episode_ttl_s: int = Field(gt=0)
    max_exec_timeout_s: int = Field(gt=0)
    max_request_bytes: int = Field(gt=0)
    # A rollout may run for this long less ROLLOUT_REPORT_MARGIN_S, so allow a full episode plus that margin.
    min_dispatch_budget_s: int | None = Field(default=None, gt=ROLLOUT_REPORT_MARGIN_S)
    egress_allow: tuple[str, ...] | None = None
    restricted: bool = False


class SandboxDockerProfile(BaseModel):
    """What a Gym job that sets ``docker: true`` runs with, on top of the deployment's sandbox settings.

    Only those jobs get the Docker-enabled image, its privileged setup, its container storage and the extra
    egress. Every other Gym job keeps the deployment's plain Gym host.
    """

    model_config = ConfigDict(extra="forbid")

    runtime_image: str = Field(
        min_length=1,
        description="The Docker-enabled Gym host image, such as `nhx-gym-host-podman`, fully qualified.",
    )
    host_provider_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Merged over `sandbox_host_provider_options`, nested keys included, for these jobs only. "
        "The Docker-enabled image needs `create.extensions` to include `bootstrap.execd.isolation: enable`.",
    )
    egress_allow: tuple[str, ...] = Field(
        default=(),
        description="Added to `sandbox_egress_allow` for these jobs only, as `host:port`: every registry the "
        "environment's images come from, including its blob storage hosts.",
    )
    resources: dict[str, str] | None = Field(
        default=None,
        description="Merged over `sandbox_resources` for these jobs only, for example a larger "
        "`ephemeral-storage` request to hold the container storage.",
    )
    container_storage_size: str | None = Field(
        default=None,
        description="The most these jobs' containers, images and volumes may store, as a Kubernetes quantity "
        "such as `100Gi`. The storage is a sparse file, so this is a ceiling, not an allocation. Unset keeps the "
        "image's default of 30Gi. It does not reserve node disk; set `ephemeral-storage` in `resources` for that.",
    )
    container_storage_discard: bool = Field(
        default=False,
        description="Mount the container storage file with `discard`, so space freed by deleting images or "
        "containers goes back to the node during the job instead of when the host ends, at the cost of extra "
        "I/O on every delete.",
    )

    @field_validator("container_storage_size")
    @classmethod
    def _container_storage_size_is_a_quantity(cls, value: str | None) -> str | None:
        if value is not None and quantity_bytes(value) < MIN_CONTAINER_STORAGE_BYTES:
            raise ValueError(f"container_storage_size {value!r} is below the 1Gi minimum")
        return value


class EvaluatorConfig(NemoConfig):
    """Configuration namespace for the evals plugin."""

    plugin_name: ClassVar[str] = "evals"
    plugin_description: ClassVar[str] = "Configuration namespace for the evals plugin."

    # Errors for nested settings are reported here, and their input can be a credential a profile is refusing.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    runs: TasksetRunsConfig = Field(
        default_factory=TasksetRunsConfig,
        description="Operator execution timeout defaults, maximum request budget and finalization grace for taskset runs.",
    )

    container_image_ref: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Optional fully qualified image reference for evaluate and CPU agent-evaluate steps, including "
            "saved-trial scoring and sandboxed Gym orchestration. When unset, uses "
            "platform.image_registry/nhx-tasks:platform.image_tag. Does not override colocated Gym, "
            "Gym sandbox hosts, Harbor taskset dispatchers, staging, retrieval, or image-build jobs."
        ),
    )

    gym_tasks_image: str | None = Field(
        default=None,
        description=(
            "Optional fully qualified image reference for colocated Gym agent-evaluation jobs. Sandboxed Gym "
            "jobs use the platform CPU tasks image and launch Gym in `sandbox_runtime_image`. Override with "
            "NEMO_EVALS_GYM_TASKS_IMAGE; when set, this bypasses platform image registry/tag qualification."
        ),
    )
    # --- Sandboxed Gym execution -------------------------------------------------------------
    #
    # Whether a Gym evaluation runs its environment inside a sandbox is a property of the
    # deployment and selected execution profile, not a job-level sandbox switch: the same target
    # runs colocated on a trusted dev box and sandboxed on a shared cluster. Profile overrides
    # preserve one submit contract while administrators select each profile's execution policy.

    sandboxed_gym_default: bool = Field(
        default=False,
        description="Run Gym evaluations inside a sandboxed Gym host instead of the job container. "
        "Defaults off, unlike the RL equivalent: an existing evaluator deployment has no OpenSandbox "
        "to provision against, so defaulting on would break every one of them.",
    )
    sandboxed_gym_profiles: dict[str, bool] = Field(
        default_factory=dict,
        description="Administrator overrides for Gym sandbox execution by execution-profile name. "
        "An unlisted profile inherits sandboxed_gym_default; an omitted profile uses the name default. "
        "These overrides select execution mode only and do not bypass sandbox capability, credential "
        "or storage checks. Provider, runtime image and sandbox policy remain deployment settings.",
    )
    sandboxed_gym_limits: dict[str, GymSandboxLimits] = Field(
        default_factory=dict,
        description="Gym execution profile limits. Selected profiles refuse oversized timeout requests and "
        "use the OpenSandbox server proxy. Optional egress lists must be subsets of the deployment allowlist.",
    )

    gym_job_executor_profile: str = Field(
        default="default",
        min_length=1,
        description="Execution profile for colocated Gym jobs submitted without one.",
    )
    sandbox_cluster_capable: bool = Field(
        default=False,
        description="Assert that this cluster can actually provision sandboxes. A shared cluster fails "
        "closed until an operator sets this, so a misconfigured deployment refuses the job rather than "
        "silently running user environment code beside the job's own credentials.",
    )
    sandbox_job_storage_pvc_claim: str | None = Field(
        default=None,
        description="PVC claim the sandboxed Gym host mounts for the environment and dataset. Not used by the "
        "`docker` and `sandbox-backend` host providers, which read the job's files from the job's own storage.",
    )
    sandbox_job_mount_root: str = Field(
        default=DEFAULT_SANDBOX_JOB_MOUNT_ROOT,
        description="Directory in the Gym host's sandbox that holds the job's `environment`, `dataset` and "
        "`work` directories. The `sandbox-backend` provider copies these in rather than mounting them, so on a "
        "sandbox whose image filesystem is read-only, set this to a writable directory such as `/workspace/job`.",
    )
    sandbox_rollout_protocol: Literal["sync", "async"] = Field(
        default="sync",
        description="How a sandboxed Gym job sends rollouts to its Gym host. `sync` holds one request open per "
        "chunk until it finishes. `async` submits each chunk under an id and collects its results in short "
        "requests, so a dropped connection costs a retry instead of the chunk; it needs a Gym host image that "
        "supports it.",
    )
    sandbox_runtime_image: str | None = Field(
        default=None,
        description="Optional fully qualified image for the sandboxed Gym host. When unset, the deployment "
        "uses the qualified `nhx-gym-host` image matching the platform registry and tag. Set this only to "
        "override that release-coupled default.",
    )
    sandbox_episode_backend: Literal["opensandbox", "memory"] = Field(
        default="opensandbox",
        description="Backend the episode broker provisions nested episode sandboxes through. `memory` "
        "provisions nothing and applies no isolation; it exists so a local deployment can exercise the "
        "path without a cluster, and requires the explicit opt-in below.",
    )
    sandbox_allow_insecure_memory_backend: bool = Field(
        default=False,
        description="Second key required to select the `memory` episode backend. Two keys rather than one "
        "because a single mistyped setting must not silently disable episode isolation.",
    )
    sandbox_host_provider: str = Field(
        default="opensandbox",
        description="Which job-host provider provisions the sandboxed Gym host. `docker` runs it as a "
        "local container for development: it executes the same runtime image contract but is not an "
        "isolation boundary and enforces no egress policy, so it is not a shared-cluster option. "
        "`sandbox-backend` runs it on a registered `nhx_sandbox` backend, named in the provider options.",
    )
    sandbox_host_provider_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-specific settings, e.g. {'root_dir': '/tmp/nhx-gym-host'} for `docker`, or "
        "{'backend': 'my-service', 'platform_egress': true} for `sandbox-backend`.",
    )
    sandbox_environment_sub_path: str = Field(
        default="environment",
        description="Sub-path within the job-storage PVC holding the Gym environment, mounted read-only. "
        "Distinct from the workspace sub-path by default: the two mounts share one claim, so equal "
        "sub-paths would mount the same directory twice and let the writable mount modify the "
        "environment the run is supposed to be evaluating.",
    )
    sandbox_workspace_sub_path: str = Field(
        default="workspace",
        description="Sub-path within the job-storage PVC the Gym host writes to, mounted read-write.",
    )
    sandbox_resources: dict[str, str] | None = Field(
        default=None,
        description="Resource requests for the sandboxed Gym host, e.g. {'cpu': '2', 'memory': '8Gi', "
        "'ephemeral-storage': '40Gi'}. `ephemeral-storage` is sent as a request in whole GiB, rounded up. "
        "Left unset the host is scheduled with no request, which on a shared cluster means it competes "
        "unbounded and is first to be evicted. No default is guessed: a Gym host's footprint depends on "
        "the environment it runs.",
    )
    sandbox_docker_profile: SandboxDockerProfile | None = Field(
        default=None,
        description="Lets Gym jobs that set `docker: true` run `docker` and `docker compose`: their Gym host "
        "uses this profile's image, settings and extra egress. Unset refuses those jobs. Requires the "
        "`opensandbox` host provider with a Kata runtime class.",
    )
    sandbox_policy_base_urls: tuple[str, ...] = Field(
        default=(),
        description="Model/inference endpoints the sandboxed Gym host may reach, as URLs. Each becomes an "
        "egress allowance for its host and port. Deployment config rather than a job field on purpose: a "
        "job that could widen its own sandbox's egress would defeat the isolation it is running under.",
    )
    sandbox_egress_allow: tuple[str, ...] = Field(
        default=(),
        description="Additional egress destinations as `host:port`, for anything the environment needs "
        "that is not a model endpoint. The episode broker's own address is always allowed and does not "
        "need listing.",
    )
    sandbox_approved_images: tuple[str, ...] = Field(
        default=(),
        description="Images the episode broker will provision for nested episode sandboxes. Empty means "
        "every episode create is refused, matching the broker's own closed default -- a run that needs "
        "episodes must be granted its images explicitly.",
    )

    allow_insecure_cloudpickle_metrics: bool = Field(
        default=False,
        description="Accept and run cloudpickle metric bundles. A cloudpickle bundle is arbitrary Python "
        "supplied by the caller, and it runs with the Evals service's credentials, which reach every "
        "workspace. Enable only where every principal allowed to create metrics or submit Evals jobs "
        "is trusted to run code as the service. Job workers do not read the platform config file: set "
        "`NEMO_EVALS_ALLOW_INSECURE_CLOUDPICKLE_METRICS` in each job backend's "
        "`jobs.executor_defaults.<backend>.env` as well. This setting is the access control: submitters "
        "choose their job's executor profile, so opting in only some profiles restricts nothing.",
    )

    @field_validator("sandbox_job_mount_root")
    @classmethod
    def _normalize_job_mount_root(cls, value: str) -> str:
        """Store one spelling of the directory, so `/job/` and `/job` resolve to the same plan."""
        normalized = posixpath.normpath(value)
        if not normalized.startswith("/") or normalized in {"/", "//"}:
            raise ValueError(f"must be an absolute directory other than the filesystem root, got {value!r}")
        return normalized

    @model_validator(mode="after")
    def _gym_profile_runs_colocated(self) -> Self:
        if self.sandboxed_gym_for_profile(self.gym_job_executor_profile) != self.sandboxed_gym_for_profile(None):
            raise ValueError(
                f"gym_job_executor_profile {self.gym_job_executor_profile!r} must have the default profile's sandbox mode"
            )
        return self

    def sandboxed_gym_for_profile(self, profile: str | None) -> bool:
        """Resolve administrator policy without changing the shared deployment configuration."""
        return self.sandboxed_gym_profiles.get(profile or "default", self.sandboxed_gym_default)


def get_config() -> EvaluatorConfig:
    """Return the Evals plugin configuration singleton."""
    return EvaluatorConfig.get()


config = get_config()
platform_config = get_platform_config()
