# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SDK resource class for the Agents plugin.

Registered under the ``nemo.sdk`` entry-point group. ``client.agents`` is the
typed ``AgentsClient`` property, so build this resource explicitly from a
``NemoClient``.

Usage::

    from nemo_agents_plugin.sdk import AgentsResource
    from nemo_agents_plugin.entities import (
        ComputeResources,
        ComputeSpecInline,
        EnvironmentSpecInline,
    )
    from nemo_helix_plugin.agents.types import FilesetSkillSource
    from nemo_helix_plugin.client.client import NemoClient

    client =NemoClient(base_url="http://localhost:8000", workspace="default")
    agents = AgentsResource(client)

    # Agent CRUD
    agent = agents.register(name="calculator", config={...})
    all_agents = agents.list()
    agent = agents.get("calculator")
    agents.delete("calculator")

    # Deployment lifecycle
    dep = agents.deployments.create(agent="calculator")  # subprocess
    dep = agents.deployments.create(
        agent="calculator", deployment_mode="docker", image="calculator:local"
    )
    deps = agents.deployments.list()
    dep = agents.deployments.get("calculator-a1b2")
    agents.deployments.delete("calculator-a1b2")

    # Environments / specs (the request/fulfill split)
    spec = agents.environment_specs.create(
        name="ben",
        spec=EnvironmentSpecInline(
            env={"LOG_LEVEL": "debug"},
            secrets={"GITHUB_PERSONAL_ACCESS_TOKEN": "default/ben-pat"},
        ),
    )
    env = agents.environments.create(name="repo-research-ben", environment_spec="default/ben")
    cs = agents.compute_specs.create(
        name="big", spec=ComputeSpecInline(resources=ComputeResources(limits={"cpu": "2"})),
    )
    dep = agents.deployments.create(agent="calculator", environment="default/repo-research-ben")

    # Skills: named pointers to where a skill's files live
    skill = agents.skills.create(
        name="code-review", source=FilesetSkillSource(fileset="review-skills", path="code-review"),
    )

    # Invocation (routes through the agents gateway)
    result = agents.invoke(agent="calculator", input="What is 2+2?")
    result = agents.invoke(
        deployment="calculator-a1b2",
        session_id="c46d3588-d205-497f-b96b-37f938263064",
        input="Continue",
    )

    # agents.execute jobs
    job = agents.jobs.execute.create(spec={"agent": "calculator", "input": "What is 2+2?"})
    job = agents.jobs.execute.get(job["name"])
    results = agents.jobs.execute.list_results(job["name"])
    run = agents.jobs.execute.download_result("fabric_run_result", job=job["name"])

``AsyncAgentsResource`` is the ``AsyncNemoClient`` counterpart. It currently
exposes ``jobs`` only; agent CRUD, deployments, and ``invoke`` remain sync-only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TypeVar

from nemo_agents_plugin.entities import (
    AgentEnvironmentInline,
    ComputeSpecInline,
    EnvironmentSpecInline,
    supports_image_entrypoint,
)
from nemo_agents_plugin.session_protocol import SESSION_ID_HEADER
from nemo_helix_plugin.agents.client import AgentsClient, AsyncAgentsClient
from nemo_helix_plugin.agents.types import (
    AgentJobRequest,
    CreateComputeSpecRequest,
    CreateDeploymentRequest,
    CreateEnvironmentRequest,
    CreateEnvironmentSpecRequest,
    CreateScheduleRequest,
    CreateSkillRequest,
    FilesetSkillSource,
    InvokeAgentRequest,
    JsonMap,
    ListAgentJobsQueryParams,
    ListAgentsQueryParams,
    ReferenceConfig,
    RegisterAgentRequest,
)
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.response import AsyncNemoPaginatedResponse, NemoPaginatedResponse, NemoResponse
from nemo_helix_plugin.refs import parse_entity_ref
from nemo_helix_plugin.sdk import NemoPluginSDKResources
from pydantic import BaseModel, TypeAdapter

_DEFAULT_WORKSPACE = "default"
_JSON_MAP_ADAPTER = TypeAdapter(JsonMap)
_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _json_map(value: object) -> JsonMap:
    return _JSON_MAP_ADAPTER.validate_python(value)


def _json_map_from_response(response: NemoResponse[_ModelT]) -> JsonMap:
    response.data()
    body: object = response.http_response.json()
    return _json_map(body)


def _json_map_from_page(response: NemoPaginatedResponse[_ModelT] | AsyncNemoPaginatedResponse[_ModelT]) -> JsonMap:
    response.page()
    body: object = response.http_response.json()
    return _json_map(body)


def _spec_to_dict(spec: BaseModel | Mapping[str, object] | None) -> JsonMap:
    """Normalize a typed ``*Inline`` model or a loose mapping to a request body."""
    if spec is None:
        return {}
    if isinstance(spec, BaseModel):
        return _json_map(spec.model_dump(exclude_unset=True, mode="json"))
    return _json_map(dict(spec))


def _agents_client_from_client(client: NemoClient) -> AgentsClient:
    if not isinstance(client, NemoClient):
        raise TypeError(
            "AgentsResource requires a nemo_helix_plugin.client.client.NemoClient. "
            "Legacy nemo_helix.NeMoHelix SDK clients are not supported; migrate by "
            "constructing NemoClient(base_url=..., workspace=...) and passing that client."
        )
    agents_client = AgentsClient.from_client(client)
    if agents_client.workspace is None:
        return agents_client.with_workspace(_DEFAULT_WORKSPACE)
    return agents_client


def _async_agents_client_from_client(async_client: AsyncNemoClient) -> AsyncAgentsClient:
    if not isinstance(async_client, AsyncNemoClient):
        raise TypeError(
            "AsyncAgentsResource requires a nemo_helix_plugin.client.client.AsyncNemoClient. "
            "Legacy nemo_helix.AsyncNeMoHelix SDK clients are not supported; migrate by "
            "constructing AsyncNemoClient(base_url=..., workspace=...) and passing that client."
        )
    async_agents_client = AsyncAgentsClient.from_client(async_client)
    if async_agents_client.workspace is None:
        return async_agents_client.with_workspace(_DEFAULT_WORKSPACE)
    return async_agents_client


class AgentsResource:
    """SDK namespace for ``nemo.agents.*``."""

    def __init__(self, client: NemoClient) -> None:
        """
        Args:
            client: The platform ``NemoClient``. The Agents resource builds a
                typed ``AgentsClient`` that shares the same base URL, default
                workspace, auth headers, timeout, retry policy, and underlying
                HTTP transport.
        """
        self._client = _agents_client_from_client(client)
        self._deployments: _DeploymentResource | None = None
        self._environments: _EnvironmentResource | None = None
        self._environment_specs: _EnvironmentSpecResource | None = None
        self._compute_specs: _ComputeSpecResource | None = None
        self._skills: _SkillResource | None = None
        self._schedules: _ScheduleResource | None = None
        self._jobs: _JobsResource | None = None

    # ------------------------------------------------------------------
    # Agent CRUD
    # ------------------------------------------------------------------

    def register(
        self,
        *,
        name: str,
        config: Mapping[str, object] | None = None,
        description: str = "",
        labels: Mapping[str, str] | None = None,
        config_format: str | None = None,
        reference: ReferenceConfig | Mapping[str, object] | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Register an agent.

        Args:
            name: Unique agent name within the workspace.
            config: Optional agent config dict.
            description: Optional human-readable description.
            labels: Optional key/value labels for filtering. Keys are
                ``<name>`` or ``<prefix>/<name>`` with no dots.
            config_format: Config format identifier. Uses the config's format
                when present and defaults to Fabric. For a legacy NAT workflow,
                pass ``nat-workflow-v1``. Conflicting formats are rejected.
            reference: Optional fileset and container image references.
            workspace: Target workspace. Defaults to the workspace configured
                on the platform client, or ``"default"`` when the client has no
                workspace.

        Returns:
            The registered agent as a dict.
        """
        from nemo_agents_plugin.utils import contains_default_model_placeholder, inject_default_model

        payload: JsonMap = {"name": name}
        if description:
            payload["description"] = description
        if labels:
            payload["labels"] = dict(labels)
        if config is not None:
            resolved_config = _json_map(inject_default_model(dict(config)))
            if contains_default_model_placeholder(resolved_config):
                raise ValueError(
                    "Agent config references ${NEMO_DEFAULT_MODEL}, but no default model is selected. "
                    "Run `nemo setup`, set NEMO_DEFAULT_MODEL, or replace the placeholder with an explicit "
                    "VirtualModel name."
                )
            payload["config"] = resolved_config
        if config_format is not None:
            payload["config_format"] = config_format
        if reference is not None:
            payload["reference"] = _spec_to_dict(reference)
        response = self._client.register_agent(
            workspace=workspace,
            body=RegisterAgentRequest.model_validate(payload),
        )
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None, *, labels: Mapping[str, str] | None = None) -> JsonMap:
        """List agents in *workspace*, optionally only those carrying every label in *labels*."""
        query_params: ListAgentsQueryParams = {}
        if labels:
            query_params["filter"] = json.dumps({f"labels.{key}": value for key, value in labels.items()})
        return _json_map_from_page(self._client.list_agents(workspace=workspace, query_params=query_params))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get an agent by name."""
        return _json_map_from_response(self._client.get_agent(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete an agent by name."""
        self._client.delete_agent(workspace=workspace, name=name).data()

    # ------------------------------------------------------------------
    # Deployment sub-resource
    # ------------------------------------------------------------------

    @property
    def deployments(self) -> "_DeploymentResource":
        """Sub-resource for deployment lifecycle operations."""
        if self._deployments is None:
            self._deployments = _DeploymentResource(self._client)
        return self._deployments

    @property
    def environments(self) -> "_EnvironmentResource":
        """Sub-resource for AgentEnvironment CRUD (``nemo.agents.environments``)."""
        if self._environments is None:
            self._environments = _EnvironmentResource(self._client)
        return self._environments

    @property
    def environment_specs(self) -> "_EnvironmentSpecResource":
        """Sub-resource for AgentEnvironmentSpec CRUD (``nemo.agents.environment_specs``)."""
        if self._environment_specs is None:
            self._environment_specs = _EnvironmentSpecResource(self._client)
        return self._environment_specs

    @property
    def compute_specs(self) -> "_ComputeSpecResource":
        """Sub-resource for AgentComputeSpec CRUD (``nemo.agents.compute_specs``)."""
        if self._compute_specs is None:
            self._compute_specs = _ComputeSpecResource(self._client)
        return self._compute_specs

    @property
    def schedules(self) -> "_ScheduleResource":
        """Sub-resource for AgentSchedule CRUD (``nemo.agents.schedules``)."""
        if self._schedules is None:
            self._schedules = _ScheduleResource(self._client)
        return self._schedules

    @property
    def skills(self) -> "_SkillResource":
        """Sub-resource for Skill CRUD (``nemo.agents.skills``)."""
        if self._skills is None:
            self._skills = _SkillResource(self._client)
        return self._skills

    @property
    def jobs(self) -> "_JobsResource":
        """Sub-resource for agents job collections."""
        if self._jobs is None:
            self._jobs = _JobsResource(self._client)
        return self._jobs

    # ------------------------------------------------------------------
    # Invocation and evaluation
    # ------------------------------------------------------------------

    def invoke(
        self,
        *,
        input: str,
        agent: str | None = None,
        deployment: str | None = None,
        session_id: str | None = None,
        workspace: str | None = None,
        timeout: int = 300,
    ) -> JsonMap:
        """Send a single request to an agent via the gateway.

        Args:
            input: The user message / query string.
            agent: Agent name (gateway resolves the active deployment).
            deployment: Deployment name (direct targeting).
            session_id: Optional ``session_uuid`` from a Platform session response.
                Sent unchanged in the ``X-Nemo-Session-Id`` request header.
                Legacy session entity IDs are also accepted.
            workspace: Workspace.
            timeout: Request timeout in seconds.

        Returns:
            The agent's response as a dict.
        """
        if agent is not None and deployment is not None:
            raise ValueError("Provide either agent= or deployment=, not both.")
        if session_id == "":
            raise ValueError("session_id must not be empty.")

        body = InvokeAgentRequest(messages=[{"role": "user", "content": input}], stream=False)
        client = self._client.with_options(
            headers={SESSION_ID_HEADER: session_id} if session_id is not None else None,
            timeout=timeout,
        )
        if agent is not None:
            return client.invoke_agent(workspace=workspace, name=agent, body=body).data()
        if deployment is not None:
            return client.invoke_deployment(workspace=workspace, name=deployment, body=body).data()
        raise ValueError("Provide either agent= or deployment=.")

    def evaluate(
        self,
        *,
        eval_config: str,
        agent: str | None = None,
        endpoint: str | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Unimplemented legacy NAT evaluation. Use the Evaluator's AgentEval job for Fabric agents."""
        raise NotImplementedError(
            "AgentsResource.evaluate is not implemented. Use nemo evals agent-evaluate "
            "with an AgentEval spec for registered Fabric agents."
        )


class _DeploymentResource:
    """Deployment lifecycle operations under ``nemo.agents.deployments``."""

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        agent: str,
        name: str | None = None,
        deployment_mode: str = "subprocess",
        image: str | None = None,
        use_image_entrypoint: bool = False,
        environment: str | Mapping[str, object] | AgentEnvironmentInline | None = None,
        gateway_read_timeout_seconds: int | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Create a deployment for *agent*.

        Args:
            agent: Name of the agent to deploy.
            name: Deployment name (auto-generated if omitted).
            deployment_mode: Runtime backend — ``"subprocess"`` (default),
                ``"docker"``, ``"k8s"``, ``"openshell"``, or ``"opensandbox"``. Container modes run the agent as a
                durable container through the deployments plugin and require a
                configured executor.
            image: Container image for container modes. When omitted, uses the
                agent's ``reference.container_image``, then
                ``agents.deployments.default_image``. Rejected in ``subprocess`` mode.
            use_image_entrypoint: For ``docker``/``k8s`` modes, preserve the
                image ENTRYPOINT/CMD instead of injecting the platform-owned
                agent server command.
            environment: Optional AgentEnvironment to deploy under — a
                ``"workspace/name"`` ref to a stored AgentEnvironment, or an
                inline environment dict. Its EnvironmentSpec is merged into the
                agent config and its ComputeSpec/secret refs are snapshotted onto
                the deployment at creation time.
            gateway_read_timeout_seconds: Maximum seconds the gateway waits between reads from the agent.
            workspace: Target workspace.

        Returns:
            The created deployment as a dict.
        """
        if image and deployment_mode == "subprocess":
            raise ValueError("image requires deployment_mode='docker', 'k8s', or 'openshell'.")
        if use_image_entrypoint and not supports_image_entrypoint(deployment_mode):
            raise ValueError("use_image_entrypoint requires deployment_mode='docker' or 'k8s'.")
        if isinstance(environment, Mapping):
            environment_body: str | AgentEnvironmentInline | None = AgentEnvironmentInline.model_validate(environment)
        else:
            environment_body = environment
        payload: dict[str, object] = {"agent": agent, "deployment_mode": deployment_mode}
        if name is not None:
            payload["name"] = name
        if image is not None:
            payload["image"] = image
        if use_image_entrypoint:
            payload["use_image_entrypoint"] = True
        if environment_body is not None:
            payload["environment"] = environment_body
        if gateway_read_timeout_seconds is not None:
            payload["gateway_read_timeout_seconds"] = gateway_read_timeout_seconds
        response = self._client.create_deployment(
            workspace=workspace,
            body=CreateDeploymentRequest.model_validate(payload),
        )
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None) -> JsonMap:
        """List all deployments in *workspace*."""
        return _json_map_from_page(self._client.list_deployments(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get a deployment by name."""
        return _json_map_from_response(self._client.get_deployment(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Mark a deployment for deletion."""
        self._client.delete_deployment(workspace=workspace, name=name).data()


class _EnvironmentSpecResource:
    """AgentEnvironmentSpec CRUD under ``nemo.agents.environment_specs``.

    An EnvironmentSpec is the fulfillment half of the request/fulfill split: the
    Agent declares the dependencies it needs; the spec provides concrete
    endpoints, plaintext env, and secret refs. It is merged into the agent config
    at deployment/job create time.
    """

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        name: str,
        spec: EnvironmentSpecInline | Mapping[str, object] | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Create an environment spec.

        Args:
            name: Unique environment-spec name within the workspace.
            spec: The environment spec, as a shared :class:`EnvironmentSpecInline`
                model (the typed, discoverable path) or a plain dict. Only the
                fields explicitly set on the model are sent.
            workspace: Target workspace.

        Returns:
            The created AgentEnvironmentSpec as a dict.
        """
        payload = {**_spec_to_dict(spec), "name": name}
        response = self._client.create_environment_spec(
            workspace=workspace,
            body=CreateEnvironmentSpecRequest.model_validate(payload),
        )
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None) -> JsonMap:
        """List environment specs in *workspace*."""
        return _json_map_from_page(self._client.list_environment_specs(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get an environment spec by name."""
        return _json_map_from_response(self._client.get_environment_spec(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete an environment spec by name."""
        self._client.delete_environment_spec(workspace=workspace, name=name).data()


class _EnvironmentResource:
    """AgentEnvironment CRUD under ``nemo.agents.environments``.

    An AgentEnvironment composes an ``environment_spec`` and a ``compute_spec``
    (each a ``"workspace/name"`` ref or an inline object). It is the single thing
    a deployment or execute job references via its ``environment`` field.
    """

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        name: str,
        spec: AgentEnvironmentInline | Mapping[str, object] | None = None,
        environment_spec: str | Mapping[str, object] | EnvironmentSpecInline | None = None,
        compute_spec: str | Mapping[str, object] | ComputeSpecInline | None = None,
        description: str | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Create an AgentEnvironment.

        Args:
            name: Unique environment name within the workspace.
            spec: The full environment composition as a shared
                :class:`AgentEnvironmentInline` model (the typed, discoverable
                path) or a plain dict. Only the fields explicitly set are sent.
                The ``environment_spec`` / ``compute_spec`` / ``description``
                arguments below override the matching keys from ``spec`` when
                given — handy for the common ref case.
            environment_spec: A ``"workspace/name"`` ref to a stored
                AgentEnvironmentSpec, an inline spec dict, or ``None``.
            compute_spec: A ``"workspace/name"`` ref to a stored AgentComputeSpec,
                an inline spec dict, or ``None``.
            description: Optional human-readable description. Overrides ``spec``'s
                description when passed (including ``""`` to clear it); left unset,
                ``spec``'s value — or the server default — stands.
            workspace: Target workspace.

        Returns:
            The created AgentEnvironment as a dict.
        """
        payload = {**_spec_to_dict(spec), "name": name}
        if description is not None:
            payload["description"] = description
        if environment_spec is not None:
            payload["environment_spec"] = _environment_spec_body(environment_spec)
        if compute_spec is not None:
            payload["compute_spec"] = _compute_spec_body(compute_spec)
        response = self._client.create_environment(
            workspace=workspace,
            body=CreateEnvironmentRequest.model_validate(payload),
        )
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None) -> JsonMap:
        """List environments in *workspace*."""
        return _json_map_from_page(self._client.list_environments(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get an environment by name."""
        return _json_map_from_response(self._client.get_environment(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete an environment by name."""
        self._client.delete_environment(workspace=workspace, name=name).data()


class _ComputeSpecResource:
    """AgentComputeSpec CRUD under ``nemo.agents.compute_specs``.

    A ComputeSpec is a reusable set of k8s-style resource requests/limits an
    invocation runs with.
    """

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        name: str,
        spec: ComputeSpecInline | Mapping[str, object] | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Create a compute spec.

        Args:
            name: Unique compute-spec name within the workspace.
            spec: The compute spec, as a shared :class:`ComputeSpecInline` model
                (the typed, discoverable path) or a plain dict. Only the fields
                explicitly set on the model are sent.
            workspace: Target workspace.

        Returns:
            The created AgentComputeSpec as a dict.
        """
        payload = {**_spec_to_dict(spec), "name": name}
        response = self._client.create_compute_spec(
            workspace=workspace,
            body=CreateComputeSpecRequest.model_validate(payload),
        )
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None) -> JsonMap:
        """List compute specs in *workspace*."""
        return _json_map_from_page(self._client.list_compute_specs(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get a compute spec by name."""
        return _json_map_from_response(self._client.get_compute_spec(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete a compute spec by name."""
        self._client.delete_compute_spec(workspace=workspace, name=name).data()


class _SkillResource:
    """Skill CRUD under ``nemo.agents.skills``.

    A Skill names where an agent skill's files live: a folder of a FileSet that holds a ``SKILL.md``. A run
    that names the Skill copies the files from there when it is submitted.
    """

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        name: str,
        source: FilesetSkillSource | Mapping[str, object],
        description: str = "",
        workspace: str | None = None,
    ) -> JsonMap:
        """Create a Skill.

        Args:
            name: Unique skill name within the workspace. It is the folder an agent finds the skill under.
            source: Where the skill's files live, as a :class:`FilesetSkillSource` or a plain dict. The files
                need not exist yet: a run that names the Skill checks them when it is submitted.
            description: Human-readable description of the skill.
            workspace: Target workspace.

        Returns:
            The created Skill as a dict.
        """
        payload = {"name": name, "description": description, "source": _spec_to_dict(source)}
        response = self._client.create_skill(workspace=workspace, body=CreateSkillRequest.model_validate(payload))
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None) -> JsonMap:
        """List Skills in *workspace*."""
        return _json_map_from_page(self._client.list_skills(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get a Skill by name."""
        return _json_map_from_response(self._client.get_skill(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete a Skill by name. The files its source names are left as they are."""
        self._client.delete_skill(workspace=workspace, name=name).data()


class _ScheduleResource:
    """AgentSchedule CRUD under ``nemo.agents.schedules``."""

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(self, *, name: str, agent: str, cron: str, workspace: str | None = None, **fields: object) -> JsonMap:
        """Create a schedule that runs *agent* at each *cron* time (UTC).

        *fields* are the other fields of :class:`CreateScheduleRequest`: ``input``, ``environment``, ``image`` and
        ``post_run_action``.
        """
        body = CreateScheduleRequest.model_validate({"name": name, "agent": agent, "cron": cron, **fields})
        return _json_map_from_response(self._client.create_schedule(workspace=workspace, body=body))

    def list(self, workspace: str | None = None) -> JsonMap:
        """List schedules in *workspace*."""
        return _json_map_from_page(self._client.list_schedules(workspace=workspace))

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get a schedule by name."""
        return _json_map_from_response(self._client.get_schedule(workspace=workspace, name=name))

    def delete(self, name: str, workspace: str | None = None) -> None:
        """Delete a schedule by name. Jobs it already submitted are left as they are."""
        self._client.delete_schedule(workspace=workspace, name=name).data()

    def run(self, name: str, workspace: str | None = None) -> JsonMap:
        """Run a schedule's agent now, as the caller. Returns the job's name as ``job``."""
        return _json_map_from_response(self._client.run_schedule(workspace=workspace, name=name))

    def pause(self, name: str, workspace: str | None = None) -> JsonMap:
        """Stop a schedule's runs until it is resumed."""
        return _json_map_from_response(self._client.pause_schedule(workspace=workspace, name=name))

    def resume(self, name: str, workspace: str | None = None) -> JsonMap:
        """Resume a paused schedule. Runs missed while it was paused are skipped."""
        return _json_map_from_response(self._client.resume_schedule(workspace=workspace, name=name))


def _environment_spec_body(value: str | Mapping[str, object] | EnvironmentSpecInline) -> str | EnvironmentSpecInline:
    if isinstance(value, str):
        return value
    if isinstance(value, EnvironmentSpecInline):
        return value
    return EnvironmentSpecInline.model_validate(value)


def _compute_spec_body(value: str | Mapping[str, object] | ComputeSpecInline) -> str | ComputeSpecInline:
    if isinstance(value, str):
        return value
    if isinstance(value, ComputeSpecInline):
        return value
    return ComputeSpecInline.model_validate(value)


def _execute_job_body(
    spec: Mapping[str, object],
    name: str | None,
    description: str | None,
) -> AgentJobRequest:
    """Build the create-job request body.

    ``name`` is omitted when not supplied so the Jobs service generates a
    unique one; sending a fixed name makes the second submission collide.
    """
    payload: dict[str, object] = {"spec": _json_map(dict(spec))}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    return AgentJobRequest.model_validate(payload)


#: The workspace value that lists across every workspace the caller can read.
ALL_WORKSPACES = "-"


def qualify_agent_refs(agents: Sequence[str], *, workspace: str) -> list[str]:
    """Return *agents* as ``workspace/name`` refs, the form execute jobs record in ``spec.agent_ref``.

    A bare name is qualified with *workspace*, the workspace being listed, the same way a bare
    name is qualified when the job is created. When listing every workspace (``-``) there is no
    workspace to qualify with, so bare names are rejected.
    """
    refs: list[str] = []
    for agent in agents:
        if "/" not in agent and workspace == ALL_WORKSPACES:
            raise ValueError(
                f"Agent {agent!r} needs a workspace when listing all workspaces; pass it as 'workspace/{agent}'."
            )
        parsed = parse_entity_ref(agent, default_workspace=workspace)
        refs.append(f"{parsed.workspace}/{parsed.name}")
    return refs


def agent_refs_filter(agents: Sequence[str], *, workspace: str) -> dict[str, object]:
    """The jobs filter matching execute jobs that ran one of *agents* (see :func:`qualify_agent_refs`)."""
    return {"spec.agent_ref": {"$in": qualify_agent_refs(agents, workspace=workspace)}}


def _execute_jobs_query(agents: Sequence[str] | None, *, workspace: str) -> ListAgentJobsQueryParams:
    if not agents:
        return {}
    return {"filter": json.dumps(agent_refs_filter(agents, workspace=workspace))}


class _ExecuteJobsResource:
    """Sync ``client.agents.jobs.execute`` — the ``agents.execute`` job collection."""

    def __init__(self, client: AgentsClient) -> None:
        self._client = client

    def create(
        self,
        *,
        spec: Mapping[str, object],
        name: str | None = None,
        description: str | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Submit an execute-agent job. *spec* is an ``ExecuteAgentJobConfig``."""
        response = self._client.create_agent_job(
            workspace=workspace,
            collection="execute",
            body=_execute_job_body(spec, name, description),
        )
        return _json_map_from_response(response)

    def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get one execute-agent job by name."""
        response = self._client.get_agent_job(workspace=workspace, collection="execute", name=name)
        return _json_map_from_response(response)

    def list(self, workspace: str | None = None, *, agents: Sequence[str] | None = None) -> JsonMap:
        """List execute-agent jobs in *workspace*, optionally only runs of *agents*.

        *agents* are Agent refs, ``workspace/name`` or a bare name in *workspace*.
        A job matches when it ran one of them, including a job in *workspace*
        that ran another workspace's agent. Jobs that ran an inline agent
        definition match no ref. With *workspace* ``"-"`` (every workspace the
        caller can read), each ref must name its workspace.
        """
        resolved_workspace = self._client.resolve_workspace(workspace)
        response = self._client.list_agent_jobs(
            workspace=resolved_workspace,
            collection="execute",
            query_params=_execute_jobs_query(agents, workspace=resolved_workspace),
        )
        return _json_map_from_page(response)

    def list_results(self, name: str, workspace: str | None = None) -> JsonMap:
        """List the named results a finished execute-agent job saved."""
        response = self._client.list_agent_job_results(workspace=workspace, collection="execute", name=name)
        return _json_map_from_response(response)

    def download_result(self, name: str, *, job: str, workspace: str | None = None) -> bytes:
        """Download one of a finished execute-agent job's results.

        *name* is a result name as reported by :meth:`list_results` --
        ``output_workdir``, ``fabric_run_result`` and friends. Directory
        results (the working directories, the artifacts) arrive as a gzipped
        tarball; ``fabric_run_result`` and ``fabric_error`` arrive as JSON.

        Returns the bytes rather than writing a file, so a caller can hand them
        straight to ``tarfile``/``json`` without a temporary path.
        """
        response = self._client.download_agent_job_result(workspace=workspace, collection="execute", job=job, name=name)
        return response.read()


class _AsyncExecuteJobsResource:
    """Async ``client.agents.jobs.execute``."""

    def __init__(self, client: AsyncAgentsClient) -> None:
        self._client = client

    async def create(
        self,
        *,
        spec: Mapping[str, object],
        name: str | None = None,
        description: str | None = None,
        workspace: str | None = None,
    ) -> JsonMap:
        """Submit an execute-agent job. *spec* is an ``ExecuteAgentJobConfig``."""
        response = await self._client.create_agent_job(
            workspace=workspace,
            collection="execute",
            body=_execute_job_body(spec, name, description),
        )
        return _json_map_from_response(response)

    async def get(self, name: str, workspace: str | None = None) -> JsonMap:
        """Get one execute-agent job by name."""
        response = await self._client.get_agent_job(workspace=workspace, collection="execute", name=name)
        return _json_map_from_response(response)

    async def list(self, workspace: str | None = None, *, agents: Sequence[str] | None = None) -> JsonMap:
        """List execute-agent jobs in *workspace*, optionally only runs of *agents*. See the sync resource."""
        resolved_workspace = self._client.resolve_workspace(workspace)
        response = await self._client.list_agent_jobs(
            workspace=resolved_workspace,
            collection="execute",
            query_params=_execute_jobs_query(agents, workspace=resolved_workspace),
        )
        return _json_map_from_page(response)

    async def list_results(self, name: str, workspace: str | None = None) -> JsonMap:
        """List the named results a finished execute-agent job saved."""
        response = await self._client.list_agent_job_results(workspace=workspace, collection="execute", name=name)
        return _json_map_from_response(response)

    async def download_result(self, name: str, *, job: str, workspace: str | None = None) -> bytes:
        """Download one of a finished execute-agent job's results. See the sync resource."""
        response = await self._client.download_agent_job_result(
            workspace=workspace, collection="execute", job=job, name=name
        )
        return await response.read()


class _JobsResource:
    """Sync ``client.agents.jobs`` namespace."""

    def __init__(self, client: AgentsClient) -> None:
        self._client = client
        self._execute: _ExecuteJobsResource | None = None

    @property
    def execute(self) -> _ExecuteJobsResource:
        if self._execute is None:
            self._execute = _ExecuteJobsResource(self._client)
        return self._execute


class _AsyncJobsResource:
    """Async ``client.agents.jobs`` namespace."""

    def __init__(self, client: AsyncAgentsClient) -> None:
        self._client = client
        self._execute: _AsyncExecuteJobsResource | None = None

    @property
    def execute(self) -> _AsyncExecuteJobsResource:
        if self._execute is None:
            self._execute = _AsyncExecuteJobsResource(self._client)
        return self._execute


class AsyncAgentsResource:
    """Async SDK namespace for ``nemo.agents.*``.

    Only ``jobs`` is implemented. Agent CRUD, deployments, and ``invoke``
    remain sync-only on :class:`AgentsResource`.
    """

    def __init__(self, async_client: AsyncNemoClient) -> None:
        self._client = _async_agents_client_from_client(async_client)
        self._jobs: _AsyncJobsResource | None = None

    @property
    def jobs(self) -> _AsyncJobsResource:
        """Sub-resource for agents job collections."""
        if self._jobs is None:
            self._jobs = _AsyncJobsResource(self._client)
        return self._jobs


agents_sdk_resources = NemoPluginSDKResources[NemoClient, AgentsResource, AsyncNemoClient, AsyncAgentsResource](
    sync_resource=AgentsResource,
    async_resource=AsyncAgentsResource,
)
