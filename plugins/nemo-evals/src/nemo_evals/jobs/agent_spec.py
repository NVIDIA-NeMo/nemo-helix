# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Spec and target models for the agent-evaluation job.

These are the wire (submitter-facing) and canonical (resolved) DTOs that
:class:`~nemo_evals.jobs.agent_evaluate.AgentEvalJob` validates and runs,
plus the ``Target`` union describing what generates trials. They live in their
own module so the job and its compiler can both depend on them without importing
each other.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, Self, TypeAlias

# Imported for their registration side effects: each module registers its bundle
# payload kind so MetricBundle payloads round-trip through validation.
import nemo_evals.shared.metric_bundles.cloudpickle  # noqa: F401
import nemo_evals.shared.metric_bundles.inline  # noqa: F401
from filesets import FilesetPathError, parse_fileset_ref
from nemo_evals._fileset_receipt import FilesetReceipt
from nemo_evals.api.schemas import AgentRef, TaskInputs, TaskMetadataList, TaskRef, TasksetRef
from nemo_evals.api.task_definitions.evaluator import ResolvedEvaluatorTaskDefinition
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.filesets import FilesetRef, is_fileset_glob_pattern
from nemo_evals.gym_versions import GymVersionName
from nemo_evals.jobs.gateway_agents import GatewayAgentEnv, gateway_agent_env, validate_gateway_env
from nemo_evals.jobs.harbor_agent_capabilities import harbor_agent_capabilities, harbor_agent_forbids_option
from nemo_evals.jobs.publication_spec import PublicationSpec
from nemo_evals.metric_refs import MetricRefOrInline
from nemo_helix_plugin.agents.types import EnvironmentSpecInline, FilesetSkillSource
from nemo_helix_plugin.models.refs import split_adapter_ref
from nemo_helix_plugin.refs import ENTITY_REF_PATTERN
from nhx_evals_sdk.agent_eval.runtimes.fabric.env import validate_fabric_env
from nhx_evals_sdk.agent_eval.runtimes.gym.config import (
    BIND_DESCRIPTION,
    HYDRA_DESCRIPTION,
    REWARD_KEY_DESCRIPTION,
    SCORING_DESCRIPTION,
    GymHydraParams,
    GymScoring,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import ID_PREFIX_PATTERN, check_id_prefix
from nhx_evals_sdk.agent_eval.runtimes.harbor.env import validate_harbor_agent_kwargs, validate_harbor_env
from nhx_evals_sdk.agent_eval.runtimes.harbor.mcp_servers import HarborMcpServer, require_unique_mcp_server_names
from nhx_evals_sdk.agent_eval.runtimes.provenance import require_no_plaintext_credentials
from nhx_evals_sdk.agent_eval.tasks import SemanticView
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial
from nhx_evals_sdk.values import Agent, Model, ModelRef, RunConfigOnline, RunConfigOnlineModel, SecretRef
from nhx_evals_sdk.values.agents import AgentBase
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    JsonValue,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

logger = logging.getLogger(__name__)


class _EvalTarget(BaseModel):
    """Behavior every eval target answers, so callers read it directly instead of narrowing the union by type."""

    @property
    def fabric_config(self) -> dict[str, Any] | None:
        """The Fabric config this target runs; ``None`` for targets that do not run Fabric."""
        return None


#: Gym's policy-server Hydra keys, which ``GymRunnerTarget.gateway_model`` sets.
GYM_POLICY_HYDRA_KEYS = frozenset({"policy_base_url", "policy_model_name", "policy_api_key"})


class ModelTarget(_EvalTarget):
    """Generate trials by calling a Model (OpenAI-compatible) endpoint.

    The prompt template *is* the request sent to the model, so it lives here with the endpoint.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["model"] = "model"
    model: Model = Field(description="The model endpoint to generate trials against.")
    prompt_template: str | dict[str, Any] | None = Field(
        default=None,
        description="How each task maps to the chat/completion request. Defaults to a single user "
        "message carrying the task prompt when omitted.",
    )
    params: RunConfigOnlineModel | None = Field(
        default=None, description="Optional online-inference parameters for trial generation."
    )


class AgentTarget(_EvalTarget):
    """Generate trials by calling a generic HTTP or NeMo Agent Toolkit target.

    The selected agent variant owns its request and response profile, so there is no
    separate prompt template here.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["agent"] = "agent"
    agent: Agent = Field(description="The agent endpoint to generate trials against.")
    params: RunConfigOnline | None = Field(
        default=None, description="Optional online-inference parameters for trial generation."
    )


_FLAT_RUNNER_FIELDS = {
    "fabric": {"config", "model"},
    "harbor": {"agent_name", "agent_import_path", "agent_model_name", "model_name"},
    "gym": {"agent", "agent_config", "agent_ref_name"},
}


def reject_flat_runner_fields(target: Any, *, default_kind: str | None = None) -> Any:
    """Refuse a target that selects its agent with pre-0.8 fields; return any other target unchanged."""
    if not isinstance(target, dict):
        return target
    kind = target.get("kind", default_kind)
    if kind is None:
        # Each target defaults its kind. Without it, agent and model objects can be valid
        # endpoint targets, while the old Gym component and Fabric model slug are strings.
        fields = set.union(*_FLAT_RUNNER_FIELDS.values()).intersection(target)
        # No endpoint target takes a source, so beside one they are always leftovers.
        if "source" not in target:
            for name in ("agent", "model"):
                if not isinstance(target.get(name), str):
                    fields.discard(name)
    elif isinstance(kind, str) and kind in _FLAT_RUNNER_FIELDS:
        fields = _FLAT_RUNNER_FIELDS[kind].intersection(target)
    else:
        return target
    if fields:
        message = (
            f"Remove top-level {', '.join(sorted(fields))} from the target. Select the agent under `target.source`."
        )
        # hide_input_in_errors only affects str(exc). FastAPI sends errors() to the CLI,
        # so keep the whole target (including configs and environment values) out of the error.
        raise ValidationError.from_exception_data(
            "Runner target",
            [{"type": "value_error", "loc": ("source",), "input": None, "ctx": {"error": ValueError(message)}}],
        )
    return target


class FabricConfigSource(BaseModel):
    """An agent described inline: one complete Fabric ``agent.yaml`` as a JSON-shaped mapping."""

    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] = Field(
        description="Inline NeMo Fabric agent config (an ``agent.yaml`` as a JSON-shaped mapping). Its "
        "``harness.adapter_id`` selects the harness, e.g. ``nvidia.fabric.codex`` for Codex.",
    )
    model: str | None = Field(
        default=None,
        description="Optional ``provider/model`` slug applied as the config's default model; the harness "
        "default is used when omitted.",
    )


class RegisteredAgentSource(BaseModel):
    """An agent registered on the platform (``nemo agents register``), resolved at submit.

    The model is part of what the agent is, so there is no model override; what an evaluation shapes is
    the ``environment`` the agent runs in.
    """

    model_config = ConfigDict(extra="forbid")

    agent: AgentRef = Field(
        description="The registered agent to run: `workspace/name`, or `name` in the submission workspace. "
        "Rewritten to the qualified form at submit. The agent runs fresh for every trial; an existing "
        "deployment is never called.",
    )
    environment: EnvironmentSpecInline | None = Field(
        default=None,
        description="Environment to evaluate the agent in, merged onto its config exactly as a deployment "
        "would: MCP fulfilments (url/env/secrets) for servers the agent declares, process env, secret refs, "
        "and Fabric environment settings.",
    )
    files: FilesetRef | None = Field(
        default=None,
        description="Set at submit, never by the submitter: a job-owned snapshot of the agent's Ethos FileSet, "
        "taken when the agent was resolved so a re-registration while the job is queued cannot change the "
        "files it runs with. Present only when the resolved config refers to files by relative path.",
    )
    fileset_id: str | None = Field(default=None, description="ID of the snapshot allocation; absent on legacy jobs.")


#: What a Fabric run is made from. The two shapes share no field, so a document is one or the other.
FabricSource: TypeAlias = FabricConfigSource | RegisteredAgentSource


class FabricRunnerTarget(_EvalTarget):
    """Generate trials by driving an agent harness through the NeMo Fabric runtime.

    Fabric is harness-agnostic: the harness (Codex, Hermes, ...) is selected by the config's
    ``harness.adapter_id`` and is never inferred from a model. The config comes from ``source``: given
    inline, or resolved at submit from a registered platform agent with the same resolution a deployment
    gets (environment merge, Inference Gateway binding, translation of the platform ``agent.yaml``). A
    resolved registered agent's config is carried as ``resolved_config`` next to its source, so the job
    never looks the agent up. Fabric 0.1.0rc2 removed profile overlays, so the former ``profiles`` field
    is gone — fold any overlay into the config.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["fabric"] = "fabric"
    source: FabricSource = Field(
        description="The agent to run: an inline `config` (with an optional `model`), or a registered `agent` "
        "(with an optional `environment`)."
    )
    resolved_config: dict[str, Any] | None = Field(
        default=None,
        description="Set by submit-time resolution of a registered `agent`, never by the submitter: the Fabric "
        "config the agent resolved to, which is what the job runs.",
    )
    timeout_s: int = Field(default=600, ge=1, description="Per-task timeout for the Fabric run, in seconds.")
    capture_trajectory: bool = Field(
        default=True,
        description="Capture the agent trajectory as ATIF via NeMo Relay and attach it to trial evidence. "
        "Requires the NeMo Relay gateway in the run environment.",
    )
    env_secrets: dict[str, SecretRef] = Field(
        default_factory=dict,
        description="Environment variables for the Fabric harness, sourced from the secrets service, as "
        "{ENV_NAME: secret-ref}. The reference travels in the spec; the service resolves it into the job's "
        "environment at compile time, where the harness reads it by name (e.g. a model `api_key_env` or an MCP "
        "server's `env`). No credential is stored on the spec or the run bundle.",
    )

    @model_validator(mode="after")
    def _resolved_config_belongs_to_a_registered_agent(self) -> Self:
        if self.resolved_config is not None and not isinstance(self.source, RegisteredAgentSource):
            raise ValueError(
                "`resolved_config` is the resolution of a registered `agent`; an inline `config` needs none"
            )
        return self

    @model_validator(mode="after")
    def _env_vars_are_fabric_safe(self) -> Self:
        """Reject environment overrides once an inline or registered agent config is available."""
        if self.config is not None:
            validate_fabric_env(self.config, self.env_secrets)
        return self

    @property
    def config(self) -> dict[str, Any] | None:
        """The Fabric config the job runs: the inline one, or the registered agent's once resolved."""
        if isinstance(self.source, FabricConfigSource):
            return self.source.config
        return self.resolved_config

    @property
    def fabric_config(self) -> dict[str, Any] | None:
        return self.config

    @property
    def model(self) -> str | None:
        """The inline source's model override; a registered agent's model is part of the agent."""
        return self.source.model if isinstance(self.source, FabricConfigSource) else None


class HarborModelName(BaseModel):
    """A model the agent calls by name, through whatever endpoint its environment gives it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Model slug passed to the agent as-is, e.g. `openai/gpt-5`.")


class HarborGatewayModel(BaseModel):
    """A model the Inference Gateway serves. Evals sets the agent's model name, base URL and API key variables."""

    model_config = ConfigDict(extra="forbid")

    ref: ModelRef = Field(
        description="A model the Inference Gateway serves, as `workspace/name`: a model or a VirtualModel. A LoRA "
        "adapter is named by its base model and the adapter, `workspace/name&adapters/workspace/adapter`; it needs "
        "an OpenAI-style agent and cannot be used with `closed_book`. The "
        "agent must declare an OpenAI- or Anthropic-style model connection, or take its provider from the model "
        "name, as `codex`, `claude-code`, `aider`, `goose` and `openhands` do; an agent of that last kind calls "
        "the gateway's OpenAI-style route and is given the model as `openai/<name>`. Other agents are refused."
    )


def _harbor_model_kind(value: Any) -> str | None:
    if isinstance(value, Mapping):
        return "name" if "name" in value else "ref" if "ref" in value else None
    return "name" if isinstance(value, HarborModelName) else "ref" if isinstance(value, HarborGatewayModel) else None


#: How a built-in agent's model is given: by `name`, or as a gateway model `ref`.
HarborAgentModel: TypeAlias = Annotated[
    Annotated[HarborModelName, Tag("name")] | Annotated[HarborGatewayModel, Tag("ref")],
    Discriminator(
        _harbor_model_kind,
        custom_error_type="harbor_agent_model",
        custom_error_message="`model` takes either `name` or `ref`",
    ),
]


class HarborSkillRef(BaseModel):
    """One agent skill a run gives a built-in Harbor agent, by the name of a registered Skill.

    A run names Skills only. Where a skill's files live is the Skill's to say, so a new kind of source
    changes no run request.
    """

    model_config = ConfigDict(extra="forbid")

    skill: str = Field(
        pattern=ENTITY_REF_PATTERN,
        description="A registered Skill, as `workspace/name` or `name` in the submission workspace. Rewritten to "
        "the qualified form at submit. The skill keeps the Skill's name.",
    )
    source: FilesetSkillSource | None = Field(
        default=None,
        description="Set at submit, never by the submitter: where the Skill's files lived when the run was submitted.",
    )
    digest: str | None = Field(
        default=None,
        description="Set at submit, never by the submitter: SHA-256 of the skill's files as copied for the run.",
    )

    @property
    def name(self) -> str:
        """The skill's name: the folder Harbor puts it in for the agent."""
        return self.skill.rpartition("/")[2]


#: What Harbor's ``openhands`` agent can't write into its TOML config: it quotes each value without escaping it.
_TOML_UNSAFE = re.compile(r'["\\\x00-\x1f\x7f]')


def _require_mcp_servers_the_agent_can_take(agent: str, servers: Sequence[HarborMcpServer]) -> None:
    """Refuse the MCP servers a Harbor 0.24 agent says it supports and then fails on in every trial.

    Raises:
        ValueError: ``vibe`` is given an ``sse`` server, or ``openhands`` a value its config can't hold.
    """
    for server in servers:
        if agent == "vibe" and server.transport == "sse":
            raise ValueError(
                f"Harbor agent 'vibe' can't use MCP server {server.name!r} over `sse`, the default transport; "
                "set `transport` to `streamable-http` or `stdio`"
            )
        values = [server.name, server.url or "", server.command or "", *server.args]
        if agent == "openhands" and any(_TOML_UNSAFE.search(value) for value in values):
            raise ValueError(
                f"Harbor agent 'openhands' can't take MCP server {server.name!r}: its `name`, `url`, `command` "
                "and `args` can't hold a double quote, a backslash or a control character"
            )


def _uniquely_named(servers: list[HarborMcpServer]) -> list[HarborMcpServer]:
    require_unique_mcp_server_names(servers)
    return servers


#: The MCP servers a run gives a built-in or imported agent. ``HarborMcpServer`` refuses one that holds a credential.
HarborRunMcpServers: TypeAlias = Annotated[
    list[HarborMcpServer],
    AfterValidator(_uniquely_named),
    Field(
        description="MCP servers the agent gets in every trial of this run, on top of the ones a task declares; a "
        "server named like a task's replaces it. Harbor gives these servers no environment variables or headers, so "
        "they carry no secrets: an MCP server that needs one belongs to a registered agent. A task that restricts "
        "network access must itself allow a server's host. The agent must support MCP servers."
    ),
]


class HarborBuiltinAgentSource(BaseModel):
    """One of Harbor's built-in agents, selected by name."""

    # A rejected MCP server may hold a credential, so validation error text never echoes inputs.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(description="Built-in Harbor agent to run, e.g. `oracle`.")
    model: HarborAgentModel | None = Field(
        default=None,
        description='Optional model for the agent: `{"name": ...}` passes a model slug as-is, `{"ref": ...}` '
        "calls a model the Inference Gateway serves.",
    )
    mcp_servers: HarborRunMcpServers = Field(
        default_factory=list,
        # This field and the ones after it are left out when unset, so a run without them serializes as it
        # did before they existed: a task Job rebuilt from an older plan still validates on that plan's
        # dispatcher image.
        exclude_if=lambda servers: not servers,
    )
    skills: list[HarborSkillRef] = Field(
        default_factory=list,
        exclude_if=lambda skills: not skills,
        description="Agent skills the agent gets in every trial of this run, each a registered Skill. Their files "
        "are copied at submit, so a later change to a Skill or to the files it points to doesn't change the run. "
        "Skill names must be unique. The agent must support skills.",
    )
    files: FilesetRef | None = Field(
        default=None,
        exclude_if=lambda files: files is None,
        description="Set at submit, never by the submitter: the job-owned copy of the `skills` the run stages.",
    )
    fileset_id: str | None = Field(
        default=None, exclude_if=lambda fileset_id: fileset_id is None, description="ID of the copy's allocation."
    )

    @model_validator(mode="after")
    def _agent_takes_what_it_is_given(self) -> Self:
        repeated = sorted(name for name, count in Counter(skill.name for skill in self.skills).items() if count > 1)
        if repeated:
            raise ValueError(f"skill names must be unique; repeated: {', '.join(repeated)}")
        # Harbor skips a folder whose name starts with a dot when it looks for skills.
        hidden = sorted(skill.name for skill in self.skills if skill.name.startswith("."))
        if hidden:
            raise ValueError(f"a skill's name can't start with a dot: {', '.join(hidden)}")
        # Reading an agent's capabilities imports its module, so only a source that needs them pays for it.
        if not self.mcp_servers and not self.skills:
            return self
        try:
            capabilities = harbor_agent_capabilities(self.name)
        except ImportError as error:
            # Raised as it is, this would be a server error rather than a refused run.
            raise ValueError(
                f"Harbor agent {self.name!r} can't be loaded to check what it supports: {error}"
            ) from error
        if capabilities is None:  # not a built-in agent: the run refuses the name itself
            return self
        if self.mcp_servers and not capabilities.mcp_servers:
            raise ValueError(f"Harbor agent {self.name!r} doesn't support MCP servers; remove `mcp_servers`")
        if self.skills and not capabilities.skills:
            raise ValueError(f"Harbor agent {self.name!r} doesn't support skills; remove `skills`")
        _require_mcp_servers_the_agent_can_take(self.name, self.mcp_servers)
        return self

    @model_validator(mode="before")
    @classmethod
    def _lift_legacy_model_name(cls, data: Any) -> Any:
        """Accept ``model_name`` for one release. Deprecated since 0.10; remove in 0.11."""
        if not isinstance(data, dict) or "name" not in data or "model_name" not in data:
            return data
        if data.get("model") is not None:
            raise ValueError("`model_name` is the deprecated spelling of `model.name`; give only `model`")
        lifted = {key: value for key, value in data.items() if key != "model_name"}
        if data["model_name"] is not None:
            lifted["model"] = {"name": data["model_name"]}
        logger.warning(
            'HarborBuiltinAgentSource: `model_name` is deprecated; use `model: {"name": ...}`. '
            "This shape stops being accepted in the release after 0.10."
        )
        return lifted


class HarborImportedAgentSource(BaseModel):
    """A Harbor agent class the run environment can already import."""

    # A rejected MCP server may hold a credential, so validation error text never echoes inputs.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    import_path: str = Field(
        description="Harbor agent import path, e.g. `harbor_wrapper:WrappedAgent`. The module must already be "
        "importable in the run environment.",
    )
    model_name: str | None = Field(default=None, description="Optional model slug passed to the agent.")
    # Left out when empty, like a built-in agent's. Submit can't import the class to ask what it supports, so
    # Harbor checks that when it runs the trial.
    mcp_servers: HarborRunMcpServers = Field(default_factory=list, exclude_if=lambda servers: not servers)


#: What Harbor runs in each task container.
HarborAgentSource: TypeAlias = HarborBuiltinAgentSource | HarborImportedAgentSource | RegisteredAgentSource

#: The SDK's installed Fabric agent, which a registered agent runs as: it brings its own Python, so any
#: task image works.
REGISTERED_AGENT_HARBOR_IMPORT_PATH = (
    "nhx_evals_sdk.agent_eval.runtimes.harbor.fabric_installed_agent:FabricInstalledAgent"
)


class HarborRunnerTarget(_EvalTarget):
    """Generate trials by driving a Harbor job through the SDK's :class:`HarborAgentTaskRunner`.

    Runs in *native* mode: Harbor builds and runs its own ``JobConfig`` (executing each task in a
    Docker environment, retrying, and writing a per-trial results tree), then the runtime adapts that
    tree into SDK trials. The dataset Harbor runs against is recovered from each task's
    ``harbor_dataset_path`` metadata, so it is not configured here. The runtime-only jobs directory is
    injected from the job's storage at run time; only the harness-selection and run knobs live here.
    """

    # Validation error text never echoes inputs, so a rejected credential isn't printed back.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["harbor"] = "harbor"
    source: HarborAgentSource = Field(
        default_factory=lambda: HarborBuiltinAgentSource(name="oracle"),
        description="The agent Harbor runs in each task container: a built-in agent by `name` (with an optional "
        "`model`, by name or as a gateway model ref, and optional `mcp_servers` and `skills` for this run), your own "
        "by `import_path` (with an optional `model_name` and `mcp_servers`), or a registered platform `agent` "
        "(with an optional `environment`). A registered agent is resolved at submit into the SDK's installed Fabric "
        "agent with the agent's translated config in `agent_kwargs.fabric_config`, so it runs as registered — "
        "identity, skills, MCP servers, and telemetry included — and stays, qualified, as the run's provenance.",
    )
    agent_kwargs: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Keyword arguments forwarded to the Harbor agent's constructor, the equivalent of Harbor's "
        "`--ak key=value`. Not for secrets: Harbor persists these unredacted across the job dir. "
        "Credential-shaped plaintext is rejected, but that check is a heuristic — use `env_secrets` regardless.",
    )
    env_secrets: dict[str, SecretRef] = Field(
        default_factory=dict,
        description="Environment variables for the Harbor agent, sourced from the secrets service, as "
        "{ENV_NAME: secret-ref}. The reference travels in the spec; the service resolves it into the job's "
        "environment at compile time, and Harbor receives a `${ENV_NAME}` template it expands when the agent "
        "is created, so no credential is stored on the spec, the run bundle, or the job dir's `config.json`. "
        "A bare ref resolves in the job's workspace.",
    )
    env_vars: dict[str, str] = Field(
        default_factory=dict,
        description="Non-secret environment variables for the Harbor agent, as literal values that travel in the "
        "spec and reach only the agent. Keys Harbor treats as secrets (matching KEY, SECRET, TOKEN but not "
        "TOKENS, PASSWORD, CREDENTIAL or AUTH) are rejected; use `env_secrets` for credentials.",
    )
    n_attempts: int = Field(default=1, ge=1, description="Number of attempts Harbor runs per task.")
    n_concurrent_trials: int | None = Field(
        default=None,
        ge=1,
        description="Maximum concurrent Harbor trials. Native Harbor's default parallelism is 4; "
        "unset or null uses that default on Docker. "
        "Must be unset or null on Kubernetes runs, which run trials one at a time.",
        json_schema_extra={"nullable": True},
    )
    max_retries: int = Field(default=0, ge=0, description="Harbor per-trial retry attempts on transient failures.")
    artifacts: list[str] = Field(default_factory=list, description="Harbor artifact sources to collect per trial.")
    trace_dir: str | None = Field(
        default=None,
        description="Container path of agent traces to collect as the 'traces' artifact (e.g. '/app/traces').",
    )
    reward_key: str = Field(
        default="reward", description="Key read from Harbor's per-trial rewards mapping to score against."
    )
    closed_book: bool = Field(
        default=False,
        description="Run the trials closed-book. Each trial's gateway calls are held to closed-book capable "
        "VirtualModels (ones whose request_middleware ends with nemo-evals-closed-book), and the closed-book "
        "middleware applies to them. Every VirtualModel the agent can reach, a router's routes_to included, "
        "must be closed-book capable. Off by default, also for no-network tasks: their sandbox has no network, but "
        "the model provider may. Set it to hold the run closed-book.",
    )
    agent_setup_timeout_multiplier: float | None = Field(
        default=None,
        gt=0,
        description="Harbor agent-setup timeout multiplier. An agent that installs itself into the task container "
        "(a Fabric harness, a registered agent) needs several times Harbor's default, which is tuned for prebuilt "
        "agents.",
    )
    agent_timeout_multiplier: float | None = Field(
        default=None, gt=0, description="Harbor agent-phase timeout multiplier, applied to every trial."
    )
    verifier_timeout_multiplier: float | None = Field(
        default=None,
        gt=0,
        exclude_if=lambda value: value is None,
        description="Harbor verifier-phase timeout multiplier, applied to every trial.",
    )

    @model_validator(mode="before")
    @classmethod
    def _check_source(cls, data: Any) -> Any:
        # Unlike Fabric and Gym, Harbor defaults to oracle, so a missing source alone is valid.
        return reject_flat_runner_fields(data, default_kind="harbor")

    @model_validator(mode="after")
    def _agent_kwargs_carry_no_credentials(self) -> Self:
        require_no_plaintext_credentials(self.agent_kwargs, field="agent_kwargs", alternative="env_secrets")
        return self

    @model_validator(mode="after")
    def _env_vars_are_harbor_safe(self) -> Self:
        validate_harbor_env(self.env_vars, self.env_secrets)
        return self

    @model_validator(mode="after")
    def _gateway_agent_can_call_the_gateway(self) -> Self:
        if self.gateway_model is None or not isinstance(self.source, HarborBuiltinAgentSource):
            return self
        env = gateway_agent_env(self.source.name)
        if env is None:
            raise ValueError(
                f"Harbor agent {self.source.name!r} can't call a gateway model: it declares no model connection with "
                'an OpenAI- or Anthropic-style provider. Give the model as `{"name": ...}` instead.'
            )
        validate_gateway_env(env, self.env_vars, self.env_secrets)
        if split_adapter_ref(self.gateway_model.root)[1] is not None:
            if env.api_style != "openai":
                raise ValueError(
                    f"Harbor agent {self.source.name!r} calls the gateway in Anthropic style, which does not serve a "
                    "LoRA adapter; use an OpenAI-style agent."
                )
            if self.closed_book:
                raise ValueError(
                    "`closed_book` needs a VirtualModel, not a LoRA adapter; give a closed-book VirtualModel."
                )
        return self

    @property
    def gateway_model(self) -> ModelRef | None:
        """The Inference Gateway model the agent calls, when the source names one."""
        if isinstance(self.source, HarborBuiltinAgentSource) and isinstance(self.source.model, HarborGatewayModel):
            return self.source.model.ref
        return None

    @property
    def gateway_agent_env(self) -> GatewayAgentEnv | None:
        """The variables the agent reads its gateway endpoint and key from, when it calls a gateway model."""
        if self.gateway_model is None or not isinstance(self.source, HarborBuiltinAgentSource):
            return None
        return gateway_agent_env(self.source.name)

    @property
    def agent_name(self) -> str | None:
        """The built-in Harbor agent the source names, if it names one."""
        return self.source.name if isinstance(self.source, HarborBuiltinAgentSource) else None

    @property
    def mcp_servers(self) -> list[HarborMcpServer]:
        """The MCP servers the run gives a built-in or imported agent; a registered agent brings its own."""
        return [] if isinstance(self.source, RegisteredAgentSource) else self.source.mcp_servers

    @property
    def agent_import_path(self) -> str | None:
        """The Harbor agent class to import; a registered agent runs as the installed Fabric agent."""
        if isinstance(self.source, HarborImportedAgentSource):
            return self.source.import_path
        if isinstance(self.source, RegisteredAgentSource):
            return REGISTERED_AGENT_HARBOR_IMPORT_PATH
        return None

    @property
    def agent_model_name(self) -> str | None:
        """The model slug handed to a built-in or imported agent."""
        source = self.source
        if isinstance(source, HarborImportedAgentSource):
            return source.model_name
        if not isinstance(source, HarborBuiltinAgentSource) or source.model is None:
            return None
        if isinstance(source.model, HarborModelName):
            return source.model.name
        env = gateway_agent_env(source.name)
        ref = source.model.ref.root
        # An adapter is called by its full composite id on the workspace route; a model by its name on its own route.
        name = ref if split_adapter_ref(ref)[1] is not None else ref.partition("/")[2]
        return (env.model_prefix if env is not None else "") + name


def _validate_harbor_fabric_options(target: HarborRunnerTarget) -> None:
    """Check known agent contracts without running preflight against the submitter's files or environment."""
    kwargs = target.agent_kwargs
    # Harbor also accepts module:Class in the name field.
    agent = target.agent_import_path or target.agent_name
    if agent in {
        REGISTERED_AGENT_HARBOR_IMPORT_PATH,
        "nhx_evals_sdk.agent_eval.runtimes.harbor.fabric_agent:NemoFabricAgent",
    }:
        # FabricInstalledAgent wraps NemoFabricAgent, whose constructor rejects even explicit defaults.
        from nhx_evals_sdk.agent_eval.runtimes.harbor.fabric_agent import FLAT_CONFIG_KWARGS

        rejected = sorted(FLAT_CONFIG_KWARGS.intersection(kwargs))
        if not rejected:
            return
        fields = ", ".join(f"agent_kwargs.{key}" for key in rejected)
        if isinstance(target.source, RegisteredAgentSource):
            hint = "Set telemetry.enabled" if "fabric_telemetry" in rejected else "Configure these settings"
            raise ValueError(f"Remove {fields}. {hint} in the registered agent's definition.")
        hint = "Configure telemetry and relay" if "fabric_telemetry" in rejected else "Configure these settings"
        raise ValueError(f"Remove {fields}. {hint} in agent_kwargs.fabric_config.")

    if "fabric_telemetry" not in kwargs:
        return
    if agent in {
        "nemo_fabric.integrations.harbor:FabricAgent",
        "nemo_fabric.integrations.harbor.fabric_agent:FabricAgent",
    }:
        if kwargs["fabric_telemetry"] not in ("none", "relay"):
            raise ValueError("FabricAgent expects agent_kwargs.fabric_telemetry to be 'none' or 'relay'.")
    elif harbor_agent_forbids_option(target.agent_name, target.agent_import_path, "fabric_telemetry"):
        raise ValueError(f"Harbor agent {agent!r} does not accept agent_kwargs.fabric_telemetry. Remove it.")


class GymAgentSource(BaseModel):
    """A Gym agent, selected the way ``gym`` selects one: a component, its config, and the instance.

    The keys are Gym's words rather than the target's former ``agent`` / ``agent_config`` /
    ``agent_ref_name``: a sibling source member names a platform agent under ``agent``, and the union's
    members must share no required key.
    """

    model_config = ConfigDict(extra="forbid")

    component: str = Field(description="Gym agent component to collect rollouts with, e.g. `simple_agent` (--agent).")
    config: str | None = Field(
        default=None,
        description="Repo-relative agent config passed to `gym env start` (--config). Required without an "
        "environment FileSet; with a FileSet it is used only when the package does not declare the selected "
        "instance.",
    )
    instance: str | None = Field(
        default=None,
        description="Gym agent *instance*, as distinct from the `component` it configures. Defaults to "
        "`component`. Set it whenever the two differ, which is common in stock Gym: `rewoo_agent` is an instance "
        "of the `langgraph_agent` component, as are the whole `anyswe_*` and `anyterminal_*` families of theirs. "
        "It keys the resources-server binding, decides whether an environment package declares the agent, and is "
        "stamped as each row's `agent_ref`. Requires sandboxed execution.",
    )


#: What Gym collects rollouts with. A registered platform agent runs through the component the staging
#: step writes into the environment package, so the shapes share no required key.
GymSource: TypeAlias = GymAgentSource | RegisteredAgentSource

#: The Gym agent component the staging step writes into the environment package for a registered agent.
REGISTERED_AGENT_GYM_COMPONENT = "nemo_registered_agent"


def registered_agent_gym_instance(agent: AgentRef) -> str:
    """The Gym agent instance a registered agent is registered under: its name, made a Hydra key."""
    name = agent.root.rpartition("/")[2]
    return "registered_" + re.sub(r"[^a-z0-9_]", "_", name.lower())


def registered_agent_gym_config_path(agent: AgentRef) -> str:
    """Package-relative path of the agent-instance config the staging step generates."""
    return f"responses_api_agents/{REGISTERED_AGENT_GYM_COMPONENT}/configs/{registered_agent_gym_instance(agent)}.yaml"


#: Left out of the serialized target when unset, so a job that names no version is stored as it was before.
_GymVersionChoice = Annotated[
    GymVersionName | None,
    Field(
        exclude_if=lambda value: value is None,
        description="Name of a NeMo Gym version this deployment offers, matched exactly. Omit to use the "
        "deployment's default Gym. An operator lists the versions in `evals.gym_versions`.",
    ),
]


class GymRunnerTarget(_EvalTarget):
    """Generate trials by driving a NeMo Gym environment through the SDK's :class:`GymAgentTaskRunner`.

    The deployment chooses colocated execution in the Gym task container or a separate sandboxed
    Gym host. An environment FileSet requires the sandboxed path. The environment dataset is
    recovered from the tasks at run time — ``discover_gym_tasks`` records the source row data needed
    to materialize the selected tasks for rollout collection.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["gym"] = "gym"
    gym_version: _GymVersionChoice = None
    environment: FilesetRef | None = Field(
        default=None,
        description="Environment FileSet containing a native-v1 or wheels-v1 Gym package. "
        "The complete FileSet is staged read-only; file fragments are not supported.",
    )
    source: GymSource = Field(
        description="The agent Gym collects rollouts with: a Gym agent by `component` (with its `config` and "
        "optionally the `instance` the package registers it under), or a registered platform `agent` (with an "
        "optional `environment`). A registered agent is resolved at submit into `resolved_config`; the job's "
        "staging step turns that into an environment package running the platform's Gym agent component, so "
        "the agent runs as registered — identity, skills, MCP servers — with its model on Gym's policy server.",
    )
    resolved_config: dict[str, Any] | None = Field(
        default=None,
        description="Set by submit-time resolution of a registered `agent`, never by the submitter: the Fabric "
        "config the agent resolved to, which the staging step writes into the Gym environment package.",
    )
    resources_server: str | None = Field(
        default=None,
        min_length=1,
        description="Resources server to select, e.g. 'mcqa'. Omit for a self-scoring Gym agent; required for registered agents.",
    )
    model_type: str = Field(
        default="inference_provider",
        description="Model-type config (--model-type). `inference_provider` speaks OpenAI-compatible chat; "
        "`openai_model` uses the OpenAI Responses API.",
    )
    bind_resources_server: bool = Field(
        default=True,
        description=BIND_DESCRIPTION,
    )
    docker: bool = Field(
        default=False,
        description="Let the environment's resources servers and agents run `docker` and `docker compose`. "
        "Requires sandboxed Gym and the deployment's `sandbox_docker_profile`; a deployment without them "
        "refuses the job at submit.",
    )
    gateway_model: ModelRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Platform model or VirtualModel served through the Inference Gateway for Gym's policy server "
        "(`policy_*`). Configures `policy_base_url`, `policy_model_name`, and a per-job Inference Gateway key "
        "automatically for colocated Gym runs; does not configure environment-specific judge servers.",
    )
    hydra_params: GymHydraParams = Field(
        default_factory=dict,
        description=HYDRA_DESCRIPTION,
    )
    env_vars: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables set on the `gym` invocation. Some Gym environments are "
        "configurable only this way — `wmt_translation` reads `WMT_TRANSLATION_COMET_PY_CACHE` for its "
        "model-cache root and defaults to a container-only path — and a job spec has no ambient "
        "environment to inherit from, so whatever the environment needs has to travel in the spec.",
    )
    env_secrets: dict[str, SecretRef] = Field(
        default_factory=dict,
        description="Environment variables sourced from the secrets service, as {ENV_NAME: secret-ref}. "
        "The reference travels in the spec; the service resolves it into the job's environment at "
        "compile time, so no credential is stored on the spec or written to a run bundle. Use this "
        "rather than `env_vars` for anything secret -- a Gym model API key belongs here.",
    )
    num_repeats: int = Field(default=1, ge=1, description="Attempts per row; each attempt becomes one trial.")
    concurrency: int = Field(
        default=4,
        ge=1,
        description="Concurrent rollouts for `gym eval run`.",
    )
    startup_timeout_s: float = Field(
        default=600.0,
        gt=0,
        description="Max wait for the Gym servers to report ready: `gym env start` colocated, the host's "
        "bootstrap when sandboxed. Excludes pulling a sandboxed host's image.",
    )
    collection_timeout_s: float | None = Field(
        default=None,
        gt=0,
        description="Max wait for rollout collection, measured from when it starts; exceeding it fails the "
        "run. None = unbounded, though a sandboxed host still stops at the end of its lifetime.",
    )
    shutdown_grace_s: float = Field(
        default=30.0,
        gt=0,
        description="Grace period for the Gym subprocess group to exit on SIGTERM before escalating to SIGKILL.",
    )
    reward_key: str = Field(default="reward", description=REWARD_KEY_DESCRIPTION)
    scoring: GymScoring = Field(default="gym", description=SCORING_DESCRIPTION)

    @field_validator("environment")
    @classmethod
    def _require_whole_environment_fileset(cls, value: FilesetRef | None) -> FilesetRef | None:
        if value is None:
            return None
        try:
            _, _, file_path = parse_fileset_ref(value.root, workspace_fallback="_validation")
        except FilesetPathError as exc:
            raise ValueError(f"invalid environment FileSet reference: {value.root!r}") from exc
        if file_path:
            raise ValueError("environment FileSet references must not include a file fragment")
        return value

    @model_validator(mode="after")
    def _registered_agent_requires_resources_server(self) -> Self:
        if isinstance(self.source, RegisteredAgentSource) and self.resources_server is None:
            raise ValueError("`resources_server` is required to verify rollouts from a registered agent")
        return self

    @model_validator(mode="after")
    def _require_builtin_agent_config_without_environment(self) -> Self:
        if isinstance(self.source, GymAgentSource) and self.environment is None and self.source.config is None:
            raise ValueError("`source.config` is required when no environment FileSet is supplied")
        return self

    @model_validator(mode="after")
    def _resolved_config_belongs_to_a_registered_agent(self) -> Self:
        if self.resolved_config is not None and not isinstance(self.source, RegisteredAgentSource):
            raise ValueError("`resolved_config` is the resolution of a registered `agent`; a Gym agent needs none")
        return self

    @model_validator(mode="after")
    def _no_variable_is_both_plaintext_and_a_secret(self) -> Self:
        overlap = sorted(set(self.env_vars) & set(self.env_secrets))
        if overlap:
            raise ValueError(f"{overlap} appear in both env_vars and env_secrets; name each variable once")
        return self

    @model_validator(mode="after")
    def _validate_gateway_model(self) -> Self:
        if self.gateway_model is None:
            return self
        if isinstance(self.source, RegisteredAgentSource):
            raise ValueError(
                "`gateway_model` cannot be combined with a registered `agent`; a registered agent uses its own model"
            )
        conflicting_hydra = sorted(GYM_POLICY_HYDRA_KEYS & set(self.hydra_params))
        if conflicting_hydra:
            raise ValueError(
                f"{conflicting_hydra} in `hydra_params` conflict with `gateway_model`; remove them when setting `gateway_model`"
            )
        return self

    @property
    def agent(self) -> str:
        """The Gym agent component (`--agent`); the platform's component for a registered agent."""
        if isinstance(self.source, RegisteredAgentSource):
            return REGISTERED_AGENT_GYM_COMPONENT
        return self.source.component

    @property
    def agent_config(self) -> str | None:
        """The package-relative agent config (`--config`); generated at staging for a registered agent."""
        if isinstance(self.source, RegisteredAgentSource):
            return registered_agent_gym_config_path(self.source.agent)
        return self.source.config

    @property
    def agent_ref_name(self) -> str | None:
        """The Gym agent instance, when it differs from the component; always set for a registered agent."""
        if isinstance(self.source, RegisteredAgentSource):
            return registered_agent_gym_instance(self.source.agent)
        return self.source.instance


class GymPlacement(BaseModel):
    """Where and how the platform runs a :class:`GymAgentTaskRunner`, supplied at submission.

    Deliberately *not* on ``GymRuntimeConfig``: the local ``gym`` CLI has no equivalent of any of these,
    so a runner carrying them would hold fields that do nothing wherever it actually runs. A setting
    that means the same thing in both worlds — ``env_secrets`` — stays on the runner.
    """

    model_config = ConfigDict(extra="forbid")

    gym_version: _GymVersionChoice = None
    environment: FilesetRef | None = Field(
        default=None,
        description="Environment FileSet containing a native-v1 or wheels-v1 Gym package. "
        "The complete FileSet is staged read-only; file fragments are not supported. Requires a "
        "deployment with sandboxed Gym execution.",
    )
    agent_ref_name: str | None = Field(
        default=None,
        description="Gym agent *instance* the sandboxed host composes its config around, as distinct from "
        "the runner's `agent` component. Defaults to `agent`. Set it whenever the two differ, which is "
        "common in stock Gym -- `rewoo_agent` is an instance of the `langgraph_agent` component. Requires "
        "sandboxed execution.",
    )


#: The agent-runner slot of the target union — the spec-side mirror of ``AgentTaskRunner``, resolved
#: to a runtime at run time. ``kind``-discriminated; widen with more members as runners land.
AgentRunnerTarget: TypeAlias = FabricRunnerTarget | GymRunnerTarget | HarborRunnerTarget


#: What generates trials: a Model or Agent endpoint, or an agent runner. ``kind``-discriminated, and
#: the spec-level analog of the SDK's runtime ``AgentEvalTarget`` (Model | Agent | AgentTaskRunner).
Target: TypeAlias = ModelTarget | AgentTarget | AgentRunnerTarget


def registered_agent_source(target: Target | None) -> RegisteredAgentSource | None:
    """The registered agent a Fabric, Harbor or Gym target runs, if it runs one."""
    if isinstance(target, (FabricRunnerTarget, HarborRunnerTarget, GymRunnerTarget)) and isinstance(
        target.source, RegisteredAgentSource
    ):
        return target.source
    return None


def registered_agent_config(target: FabricRunnerTarget | HarborRunnerTarget | GymRunnerTarget) -> dict[str, Any] | None:
    """The Fabric config a registered agent resolved to: Fabric and Gym carry it whole, Harbor inside ``agent_kwargs``."""
    if isinstance(target, (FabricRunnerTarget, GymRunnerTarget)):
        return target.resolved_config
    config = target.agent_kwargs.get("fabric_config")
    return config if isinstance(config, dict) else None


def registered_agent_name(target: Target | None) -> str | None:
    """The bare name of the registered agent a Fabric or Harbor target names, if any."""
    source = registered_agent_source(target)
    return source.agent.root.rpartition("/")[2] if source is not None else None


def registered_agent_config_needs_files(config: Mapping[str, Any]) -> bool:
    """Whether a translated Fabric config refers to files by relative path (skills, local adapters)."""
    skills = config.get("skills") or {}
    discovery = config.get("discovery") or {}
    return bool(skills.get("paths") or discovery.get("local_paths"))


def agent_files_source(target: Target | None) -> RegisteredAgentSource | HarborBuiltinAgentSource | None:
    """The source whose files a run stages from a copy taken at submit, if the target has one.

    A registered agent's Ethos files (the skills, prompts and local adapters its config refers to), or the
    skills a run gives a built-in Harbor agent.
    """
    if isinstance(target, HarborRunnerTarget) and isinstance(target.source, HarborBuiltinAgentSource):
        return target.source
    return registered_agent_source(target)


def agent_files(target: Target | None) -> FilesetRef | None:
    """The FileSet the agent's files are staged from: the copy submit took, if it took one."""
    source = agent_files_source(target)
    return source.files if source is not None else None


def agent_files_receipt(
    target: Target | None,
) -> FilesetReceipt | None:
    """Return a recorded snapshot allocation after the caller has upgraded any legacy reference."""
    source = agent_files_source(target)
    if source is None or source.files is None:
        return None
    if source.fileset_id is None:
        return None
    return FilesetReceipt(ref=source.files.root, fileset_id=source.fileset_id)


def target_agent_identity(target: Target | Model | AgentBase | ModelRef | None) -> tuple[str | None, str | None]:
    """``(agent_name, model_name)`` derivable from a target, for publishing to Intake.

    Only targets that carry a real name yield one — nothing here invents an identity, because a
    made-up agent name is worse than an explicit one the submitter had to supply. A ``ModelTarget``
    has a model but no agent; a Fabric runner names a harness, not an agent, unless it runs a registered
    agent. Those cases return ``None`` and the spec must carry ``publication.intake.agent_name``.

    Accepts both unions: agent-eval passes its ``Target`` spec wrappers, while the dataset-driven
    eval's ``TargetSpec`` is the bare ``Model``/``Agent`` SDK value. Without the bare branches a row
    target falls through to ``(None, None)`` and publishes under an empty agent name. A submitted
    ``ModelRef`` target is not resolved yet and names no agent, so it yields ``(None, None)`` too.

    Distinct from ``result_persistence._agent_target_fields``, which flattens the same targets to
    ``(kind, name, url)`` filter traits and folds runner *models* into its ``name`` slot.
    """
    if isinstance(target, AgentTarget):
        return target.agent.name, None
    if isinstance(target, HarborRunnerTarget):
        if isinstance(target.source, RegisteredAgentSource):
            return registered_agent_name(target), None
        return target.agent_import_path or target.agent_name, target.agent_model_name
    if isinstance(target, GymRunnerTarget):
        if isinstance(target.source, RegisteredAgentSource):
            return registered_agent_name(target), None
        return target.agent, None
    if isinstance(target, ModelTarget):
        return None, target.model.name
    if isinstance(target, FabricRunnerTarget):
        return registered_agent_name(target), target.model
    # Bare SDK values, as carried by the dataset-driven eval spec.
    if isinstance(target, AgentBase):
        return target.name, None
    if isinstance(target, Model):
        return None, target.name
    return None, None


class FilesetTaskSource(BaseModel):
    """A Gym jsonl dataset file in a FileSet, converted into tasks at submission, optionally published first."""

    model_config = ConfigDict(extra="forbid")

    fileset: FilesetRef = Field(
        description="The dataset file, as `workspace/fileset#path/to/file.jsonl`. One file only: a whole "
        "FileSet or a glob is refused. It is read once, as the submitter, at submission. Each distinct "
        "row becomes one task, `gym-<row content hash>` unless `id_field` names it, scored by the Gym reward. "
        "Requires a `gym` target.",
    )
    snapshot: TasksetRef | None = Field(
        default=None,
        description="Taskset to publish the file's tasks as, `workspace/name` or `name`; it is created if "
        "absent, and tasks are written to its workspace. Each submission publishes a revision only when "
        "the file changed, and the evaluation runs exactly the published tasks. Omit to run the file's "
        "tasks inline, storing nothing but the job.",
    )
    id_field: str | None = Field(
        default=None,
        min_length=1,
        description="Row key that names each task, so an edited row keeps its task (and, with `snapshot`, gets a "
        "new revision of it) instead of becoming a new task. Every row must carry a non-empty string or finite "
        "number there, unique within the file. Requires `id_prefix`.",
    )
    id_prefix: str | None = Field(
        default=None,
        pattern=ID_PREFIX_PATTERN,
        description="Prefix of keyed task ids, `<id_prefix>-<hash of the row's id_field value>`: a lowercase "
        "letter, then up to 7 lowercase letters or digits, and not `gym`, which ids without a key use. Choose one per dataset, so two files with the "
        "same keys don't share tasks in a workspace. Requires `id_field`.",
    )

    @model_validator(mode="after")
    def _key_fields_together(self) -> FilesetTaskSource:
        if (self.id_field is None) != (self.id_prefix is None):
            raise ValueError("`id_field` and `id_prefix` go together: set both, or neither")
        if self.id_prefix is not None:
            check_id_prefix(self.id_prefix)
        return self

    @field_validator("fileset")
    @classmethod
    def _require_one_file(cls, value: FilesetRef) -> FilesetRef:
        try:
            _, _, file_path = parse_fileset_ref(value.root, workspace_fallback="_validation")
        except FilesetPathError as exc:
            raise ValueError(f"invalid FileSet reference: {value.root!r}") from exc
        if not file_path:
            raise ValueError("name one dataset file in the FileSet: `workspace/fileset#path/to/file.jsonl`")
        if is_fileset_glob_pattern(file_path):
            raise ValueError("a FileSet task source names one file; globs are not supported")
        return value

    @field_validator("snapshot")
    @classmethod
    def _reject_revision_selector(cls, value: TasksetRef | None) -> TasksetRef | None:
        if value is not None and "#" in value.root:
            raise ValueError("a snapshot taskset is a write destination; drop its `#tag` or `#digest`")
        return value


class AgentEvalTaskInput(BaseModel):
    """Submitter-facing task DTO: metrics may be inline bundles or stored-metric references."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Stable task identifier, unique within the task collection.")
    intent: str = Field(description="Human-readable description of the desired agent behavior.")
    inputs: TaskInputs = Field(default_factory=TaskInputs, description="Inputs supplied to the task.")
    reference: dict[str, Any] = Field(
        default_factory=dict,
        description="Grader-only ground truth (held-out tests, expected outputs, rubric data). Surfaced to "
        "metrics but never seeded into the agent's workspace or shown to the agent, so a metric can grade "
        "against artifacts the agent cannot influence.",
    )
    views: dict[str, SemanticView] = Field(
        default_factory=dict,
        description="Optional reporting views mapping this task's metric outputs into named semantic scores.",
    )
    metadata: TaskMetadataList = Field(default_factory=list, description="Key/value annotations for the task.")

    metrics: list[MetricRefOrInline] = Field(
        default_factory=list,
        description="Metrics that score this task, inline and/or references to stored metrics.",
    )


ResolvedTaskDefinition: TypeAlias = Annotated[
    ResolvedEvaluatorTaskDefinition | ResolvedHarborTaskDefinition, Field(discriminator="kind")
]


class ResolvedTask(BaseModel):
    """A task captured in the canonical specification of a submitted job.

    This submission-time snapshot is distinct from a persisted task revision: it contains the
    runtime identity, metadata, and execution-ready definition with metric references expanded.
    For a stored task, ``spec.provenance`` identifies the immutable revision from which the
    snapshot was derived. Expanding metric/model references does not rewrite that
    provenance digest; an inline task has no stored revision or provenance.
    """

    model_config = ConfigDict(extra="forbid")
    id: str
    spec: ResolvedTaskDefinition
    metadata: TaskMetadataList = Field(default_factory=list)

    @model_validator(mode="after")
    def _harbor_envelope_invariants(self) -> Self:
        """Require Harbor snapshots to use the native task ID as their runtime ID."""
        if self.spec.kind == "harbor":
            if self.id != self.spec.native_task_id:
                raise ValueError("Harbor task id must equal spec.native_task_id")
        return self


def validate_task_collection(tasks: Sequence[ResolvedTask]) -> None:
    """Require a nonempty selection with unique runtime IDs ignoring case and no repeated stored entities."""
    if not tasks:
        raise ValueError("Expected at least one task")
    ids = [task.id.casefold() for task in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids must be unique within an evaluation")
    entities = [task.spec.provenance.entity_name for task in tasks if task.spec.provenance is not None]
    if len(set(entities)) != len(entities):
        raise ValueError("Duplicate task identity")


def validate_single_kind(tasks: Sequence[ResolvedTask]) -> str:
    """Require one task kind across an evaluation and return its discriminator.

    Args:
        tasks: Resolved tasks already validated as a nonempty collection.

    Returns:
        The single shared task-kind discriminator.

    Raises:
        ValueError: The collection mixes evaluator and Harbor tasks.
    """
    kinds = {task.spec.kind for task in tasks}
    if len(kinds) != 1:
        raise ValueError("An evaluation requires exactly one task kind; cannot mix Harbor and evaluator tasks")
    return next(iter(kinds))


class _AgentEvalSpecCommon(BaseModel):
    """Fields shared by the submitter input and canonical agent-eval specs (everything but ``tasks``)."""

    # ``oneOf`` mirrors the ``_require_exactly_one_trial_source`` validator into the OpenAPI schema, so
    # the generated contract (and clients) reject a target-less or both-supplied request instead of
    # only discovering it via a 422 at runtime. Each branch also excludes an explicit ``null`` (the
    # validator keys off non-null, not mere presence), so a request that sends ``"target": null``
    # alongside ``trials`` is accepted by the schema exactly as the runtime accepts it.
    # ``hide_input_in_errors`` keeps a nested target's rejected credential out of the error text; pydantic
    # has no per-field option, so every field's error loses its ``input_value``.
    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_extra={
            "oneOf": [
                {"required": ["target"], "properties": {"target": {"not": {"type": "null"}}}},
                {"required": ["trials"], "properties": {"trials": {"not": {"type": "null"}}}},
            ]
        },
    )

    target: Target | None = Field(
        default=None,
        description="What generates trials online: a Model or Agent endpoint, or an agent runner (e.g. a "
        "Fabric harness). Endpoint targets carry their own request config (prompt template / inference "
        "params). Mutually exclusive with `trials`.",
    )
    trials: list[AgentEvalTrial] | None = Field(
        default=None,
        description="Precomputed trials to score directly (offline eval), instead of generating them from a "
        "`target`. Mutually exclusive with `target`.",
    )
    max_concurrent_tasks: int = Field(
        default=4,
        ge=1,
        description="Concurrency for this evaluation's SDK work. Harbor and Gym: concurrent scoring calls only "
        "(trials are bounded by the runner). Other runners: concurrent trials and scoring calls. "
        "For model and agent targets, target.params.parallelism bounds concurrent inference requests "
        "during trial generation. "
        "On Kubernetes runs it applies per task Job; the task-Job cap is execution.max_concurrent_task_jobs.",
    )
    fail_fast: bool = Field(
        default=False,
        description="Fail on the first metric error instead of recording an errored score. "
        "On Kubernetes runs it fails that task's Job.",
    )
    labels: dict[str, str] = Field(
        default_factory=dict,
        description="Caller-supplied tags recorded on the run's metadata (e.g. benchmark, mode, backend).",
    )
    result_ignore_patterns: list[Annotated[str, Field(min_length=1)]] = Field(
        default_factory=list,
        description="Files to leave out of the saved result bundle. `*.ext` and `name` match files at any "
        "depth, `name/` matches directories with that name at any depth (folder globs allowed), "
        "and `dir/sub/` matches that directory at "
        "the bundle root, with each folder name a glob such as `sub*`. Omit to keep every file.",
    )
    publication: PublicationSpec | None = Field(
        default=None,
        description="Where the completed run publishes its results, beyond its own result bundle. "
        "Omit to publish nowhere.",
    )

    @model_validator(mode="after")
    def _require_resolvable_publication_identity(self) -> Self:
        # Publishing needs an agent name, and only some targets carry one. Rejecting here makes it a
        # 422 on submit rather than a failure discovered after the evaluation has already run.
        intake = self.publication.intake if self.publication is not None else None
        if intake is None or intake.agent_name is not None:
            return self
        if target_agent_identity(self.target)[0] is None:
            source = "the precomputed `trials`" if self.target is None else f"a `{self.target.kind}` target"
            raise ValueError(
                f"`publication.intake.agent_name` is required: it cannot be derived from {source}. "
                "Supply the name the published trajectories should be recorded under."
            )
        return self

    @model_validator(mode="after")
    def _require_exactly_one_trial_source(self) -> Self:
        # The SDK evaluator requires exactly one of trials/target (one generates trials online, the
        # other scores precomputed ones); enforce it at the spec boundary so a target-less or
        # both-supplied spec is rejected at validation rather than failing inside the run.
        if (self.target is None) == (self.trials is None):
            raise ValueError(
                "provide exactly one of `target` (generate trials online) or `trials` (score precomputed trials)"
            )
        return self


class AgentEvalInputSpec(_AgentEvalSpecCommon):
    """Submitter-facing agent-evaluation input.

    ``tasks`` accepts inline tasks, stored task references, a stored taskset reference, or a dataset
    file in a FileSet. Stored definitions, files and scoring expand at submission; Harbor archives are
    prepared on the worker.
    """

    # Give a single migration hint before the target union reports errors from every alternative.
    _check_source = field_validator("target", mode="before")(reject_flat_runner_fields)

    tasks: (
        TasksetRef
        | FilesetTaskSource
        | Annotated[list[AgentEvalTaskInput], Field(min_length=1)]
        | Annotated[list[TaskRef], Field(min_length=1)]
    ) = Field(
        description="Tasks to evaluate: a nonempty list containing only inline tasks or only task references, "
        "a stored taskset reference, or a FileSet task source (`{fileset, snapshot}`) whose dataset file is "
        "converted to tasks at submission.",
    )

    @model_validator(mode="after")
    def _validate_harbor_agent_kwargs(self) -> Self:
        # Validate new submissions here so jobs stored before this check remain readable.
        if isinstance(self.target, HarborRunnerTarget):
            validate_harbor_agent_kwargs(
                self.target.agent_kwargs,
                agent_name=self.target.agent_name,
                agent_import_path=self.target.agent_import_path,
                has_mcp_servers=bool(self.target.mcp_servers),
                registered_agent=isinstance(self.target.source, RegisteredAgentSource),
            )
        return self

    @model_validator(mode="after")
    def _fileset_source_needs_a_matching_target(self) -> Self:
        if isinstance(self.tasks, FilesetTaskSource) and not isinstance(self.target, GymRunnerTarget):
            source = "precomputed `trials`" if self.target is None else f"a `{self.target.kind}` target"
            raise ValueError(f"a FileSet task source needs a `gym` target, not {source}")
        return self

    @field_validator("target")
    @classmethod
    def _check_harbor_fabric_options(cls, target: Target | None) -> Target | None:
        # The same target also appears in stored jobs, which must remain readable.
        if isinstance(target, HarborRunnerTarget) and target.agent_kwargs:
            _validate_harbor_fabric_options(target)
        return target

    @model_validator(mode="after")
    def _reject_empty_inline_tasks(self) -> Self:
        # A TasksetRef is validated (and required non-empty) when it is expanded during resolution; an
        # inline list must carry at least one task, mirroring the canonical spec's ``min_length=1``.
        if isinstance(self.tasks, list) and not self.tasks:
            raise ValueError("provide at least one task, or a `tasks` taskset reference")
        return self

    @model_validator(mode="after")
    def _reject_resolution_outputs_on_submit(self) -> Self:
        target = self.target
        if isinstance(target, (FabricRunnerTarget, GymRunnerTarget)) and target.resolved_config is not None:
            raise ValueError("`resolved_config` is set by registered-agent resolution, not the submitter")
        files_source = agent_files_source(target)
        if files_source is not None and (files_source.files is not None or files_source.fileset_id is not None):
            raise ValueError("`source.files` is set at submit, not by the submitter")
        if isinstance(files_source, HarborBuiltinAgentSource):
            for skill in files_source.skills:
                if skill.digest is not None:
                    raise ValueError("a skill's `digest` is set at submit, not by the submitter")
                if skill.source is not None:
                    raise ValueError("a skill's `source` is set at submit, not by the submitter")
        source = registered_agent_source(target)
        if isinstance(target, HarborRunnerTarget) and source is not None and "fabric_config" in target.agent_kwargs:
            raise ValueError(
                "`agent_kwargs.fabric_config` is derived from the registered `agent`; pass one or the other"
            )
        return self


class AgentEvalSpec(_AgentEvalSpecCommon):
    """Canonical evaluation containing self-contained, resolved task snapshots."""

    tasks: Annotated[list[ResolvedTask], Field(min_length=1)] = Field(
        description="Resolved task snapshots in execution order. Only archive materialization remains on the worker."
    )

    @model_validator(mode="after")
    def _reject_unresolved_registered_agent(self) -> Self:
        target = self.target
        if (
            isinstance(target, (FabricRunnerTarget, HarborRunnerTarget, GymRunnerTarget))
            and registered_agent_source(target) is not None
        ):
            if registered_agent_config(target) is None:
                raise ValueError(
                    f"AgentEvalSpec {target.kind} target names registered agent {registered_agent_name(target)!r} but "
                    "carries no resolved config; it must be resolved before run"
                )
        elif isinstance(target, FabricRunnerTarget) and target.config is None:
            raise ValueError("AgentEvalSpec Fabric target has no config")
        return self

    @model_validator(mode="after")
    def _reject_uncopied_harbor_agent_skills(self) -> Self:
        # Without the copy there is nothing to stage, and the agent would run without the skills it was given.
        source = self.target.source if isinstance(self.target, HarborRunnerTarget) else None
        if isinstance(source, HarborBuiltinAgentSource) and source.skills and source.files is None:
            raise ValueError(
                f"AgentEvalSpec harbor target gives agent {source.name!r} skills but carries no copy of them; it "
                "must be resolved before run"
            )
        return self

    @model_validator(mode="after")
    def _validate_resolved_tasks(self) -> Self:
        validate_task_collection(self.tasks)
        validate_single_kind(self.tasks)
        return self

    def only_task(self, index: int) -> AgentEvalSpec:
        """A new validated spec running only ``tasks[index]``; everything else equal. Never mutates this spec.

        Raises:
            IndexError: ``index`` is outside ``tasks``.
        """
        if not 0 <= index < len(self.tasks):
            raise IndexError(f"task index {index} is outside 0..{len(self.tasks) - 1}")
        data = self.model_dump(mode="json")
        data["tasks"] = [data["tasks"][index]]
        return AgentEvalSpec.model_validate(data)


class FrozenTasksRef(BaseModel):
    """The file a job keeps its resolved tasks and trials in, and the SHA-256 of its exact bytes."""

    # The file is `tasks.json` in a fileset of the job's workspace, stored the way a taskset run stores its plan
    # (`nemo_evals.taskset_runs.plan_storage`). It holds `{"tasks": [...], "trials": [...] | null}` as canonical
    # JSON, the bytes the step config's `tasks_digest` covers, so the worker refuses a file that changed after
    # submission. Unknown fields are ignored, so a later release can add to it without this one failing to render
    # the jobs it stores.
    model_config = ConfigDict(extra="ignore")

    ref: str = Field(min_length=1, description="The file, as `<workspace>/<fileset>#tasks.json`.")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the file's exact bytes, in hex.")


def restore_stored_runner_target(target: Any) -> Any:
    """Read a pre-0.8 job or step without changing the stored target or accepting a mixed shape."""
    if not isinstance(target, dict) or "source" in target:
        return target
    kind = target.get("kind")
    restored = target.copy()
    if kind == "fabric" and "config" in target:
        source = {"config": restored.pop("config"), "model": restored.pop("model", None)}
    elif kind == "harbor" and not _FLAT_RUNNER_FIELDS["harbor"].isdisjoint(target):
        name = restored.pop("agent_name", None)
        path = restored.pop("agent_import_path", None)
        model = restored.pop("agent_model_name", None)
        # An import path took precedence over the built-in name, even when both were stored.
        if path is not None:
            source = {"import_path": path, "model_name": model}
        else:
            source = {"name": name if name is not None else "oracle"}
            if model is not None:
                source["model"] = {"name": model}
    elif kind == "gym" and "agent" in target:
        source = {
            "component": restored.pop("agent"),
            "config": restored.pop("agent_config", None),
            "instance": restored.pop("agent_ref_name", None),
        }
    else:
        return target
    restored["source"] = source
    return restored


class AgentEvalOutputSpec(_AgentEvalSpecCommon):
    """An agent evaluation as its job stores and returns it.

    It holds the resolved tasks, or, for a job that keeps them in a file, their count and that file.
    """

    # Replies describe an accepted job, not a request: an offline job whose trials are in its tasks file shows
    # neither `target` nor `trials`, so the request-side ``oneOf`` doesn't apply. Unknown top-level fields are
    # ignored, so a stored spec from a later release that adds one still renders, and a client parsing replies
    # keeps working. The nested models (targets, tasks) still refuse unknown fields.
    model_config = ConfigDict(json_schema_extra=None, extra="ignore")

    tasks: Annotated[list[ResolvedTask], Field(min_length=1)] | None = Field(
        default=None,
        # Omitted, not null, for a job that keeps its tasks in a file: the schema allows only a list.
        exclude_if=lambda value: value is None,
        description="Resolved task snapshots in execution order. Only archive materialization remains on the worker.",
    )
    task_count: int | None = Field(
        default=None,
        ge=1,
        # Shown only in place of `tasks`, so replies for jobs that keep their tasks inline are unchanged for
        # clients that don't know the field.
        exclude_if=lambda value: value is None,
        description="Number of tasks the job runs, set when `tasks` is omitted because the job keeps its tasks "
        "outside its record.",
    )
    frozen_tasks: FrozenTasksRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The file that holds the job's tasks and trials, set when the job keeps them outside its "
        "record. Helix deletes it once the job succeeds; the result bundle keeps a copy, `frozen_tasks.json`.",
    )

    _restore_target = field_validator("target", mode="before")(restore_stored_runner_target)

    @model_validator(mode="after")
    def _require_exactly_one_trial_source(self) -> Self:
        # Submission checks this on the canonical spec. A reply describes a job that was accepted, and an offline
        # job whose trials are in its tasks file shows neither `target` nor `trials`.
        return self

    @model_validator(mode="after")
    def _require_tasks_or_their_count(self) -> Self:
        if (self.tasks is None) == (self.task_count is None):
            raise ValueError("an agent-eval job spec carries exactly one of `tasks` or `task_count`")
        return self

    @classmethod
    def keeping_tasks_in(cls, spec: AgentEvalSpec, frozen_tasks: FrozenTasksRef) -> AgentEvalOutputSpec:
        """What a job stores and returns when it keeps ``spec``'s tasks and trials in the file ``frozen_tasks``."""
        settings = {name: getattr(spec, name) for name in _AgentEvalSpecCommon.model_fields if name != "trials"}
        return cls(**settings, task_count=len(spec.tasks), frozen_tasks=frozen_tasks)
