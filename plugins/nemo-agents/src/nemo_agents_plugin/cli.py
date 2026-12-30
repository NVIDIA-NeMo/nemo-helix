# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agents CLI — ``nemo agents`` command group.

Registered under the ``nemo.cli`` entry-point group.  The platform
discovers this class and mounts it as ``nemo agents <command>``.

**Local commands:**

These run against a local agent config and work without a running NeMo Helix
instance.

- ``invoke``   — single invocation
- ``run``      — start a persistent local FastAPI server

Job commands such as ``evaluate`` are auto-generated from the ``agents.*``
jobs registered under the ``nemo.jobs`` entry-point group — the platform
injects them into this CLI group at startup. ``optimize`` is not one of them:
it is a command group contributed through the ``nemo.cli.agents`` entry-point
group by ``nemo-agent-optimization-plugin``, which dispatches
``run-strategy`` to whichever optimization strategy plugins are installed.

**Agent Resources commands (require a running cluster):**

- ``register``     — register an agent config on the platform
- ``types``        — list installed plugin-managed agent types
- ``create``       — create this workspace's agent of a plugin-managed agent type
- ``list``         — list agents
- ``get``          — get an agent by name
- ``delete``       — delete an agent
- ``deploy``       — create a deployment for an agent (waits for ``running`` by default)
- ``chat``         — open an interactive new or existing deployed-agent session
- ``sessions``     — sub-group: list / get / close persisted sessions
- ``undeploy``     — stop and remove a deployment
- ``logs``         — print or tail the local deployment log file
- ``deployments``  — sub-group: list / get / delete deployments
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from pkgutil import resolve_name
from subprocess import run as run_command
from time import monotonic, sleep
from typing import Annotated, Any, ClassVar, Literal, Optional, TypeVar, cast
from uuid import uuid4

import click
import httpx
import typer
import yaml
from nemo_agents_plugin.agent_config import AgentRegistration
from nemo_agents_plugin.agent_config_formats import AgentConfigFormatError, resolve_agent_config_format
from nemo_agents_plugin.cli_context_defaults import fill_context_defaults_on_submit
from nemo_agents_plugin.cli_redeploy_lock import RedeployLease, RedeployLockLost, lease_timestamp
from nemo_agents_plugin.deployment_routing import is_deployment_routable
from nemo_agents_plugin.entities import (
    AGENT_SPEC_FILENAME,
    CONTAINER_DEPLOYMENT_MODES,
    ETHOS_FILENAME,
    ETHOS_LOCAL_ROOT,
    MAX_ETHOS_STAGED_BYTES,
    MAX_ETHOS_STAGED_FILES,
    NAT_WORKFLOW_CONFIG_FORMAT,
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    AgentDeployment,
    AgentSession,
    SessionStatus,
    ethos_fileset_name,
    supports_image_entrypoint,
)
from nemo_agents_plugin.sdk import agent_refs_filter, qualify_agent_refs
from nemo_agents_plugin.session_lifecycle import session_expiration_is_due
from nemo_agents_plugin.session_protocol import SESSION_ID_HEADER
from nemo_helix_ext.cli.chat_tui import ExitAction, StreamingResponse, run_chat_tui
from nemo_helix_ext.cli.core.help_formatter import NhxGroup
from nemo_helix_ext.ui.prompts import is_interactive
from nemo_helix_plugin.agents.client import AgentsClient, AsyncAgentsClient
from nemo_helix_plugin.agents.types import (
    AgentDeployment as ClientAgentDeployment,
)
from nemo_helix_plugin.agents.types import (
    AgentEnvironmentInline,
    CreateComputeSpecRequest,
    CreateDeploymentRequest,
    CreateEnvironmentRequest,
    CreateEnvironmentSpecRequest,
    CreateScheduleRequest,
    CreateSessionRequest,
    CreateSkillRequest,
    DeploymentModeList,
    Labels,
    ListAgentsQueryParams,
    ListSchedulesQueryParams,
    ListSessionsQueryParams,
    PluginManagedAgentSpec,
    PluginManagedAgentTypeInfo,
    RedeployLockQueryParams,
    RegisterAgentRequest,
)
from nemo_helix_plugin.cli import NemoCLI
from nemo_helix_plugin.cli_codegen import handle_code_generation
from nemo_helix_plugin.cli_confirm import confirm_destructive
from nemo_helix_plugin.cli_error_handling import handle_errors
from nemo_helix_plugin.cli_errors import print_http_request_error, print_http_status_error
from nemo_helix_plugin.cli_list_jobs import (
    LIST_JOBS_COMMAND,
    JobFilterNameOption,
    JobFilterOption,
    JobFilterProjectOption,
    JobFilterStatusOption,
    JobSortOption,
    PageOption,
    PageSizeOption,
    build_job_filter,
    resolve_job_types,
    run_list_jobs,
    select_job_types,
)
from nemo_helix_plugin.cli_options import (
    AllPagesOption,
    EntityOutputFormat,
    EntityOutputFormatOption,
    ListOutputFormat,
    ListOutputFormatOption,
    NoTruncateOption,
    OutputColumnsOption,
    WorkspaceOption,
    YesOption,
)
from nemo_helix_plugin.cli_output import Column, check_output_columns_with_format, format_output, is_tty
from nemo_helix_plugin.cli_pagination import PaginationType, collect_offset_pages, warn_if_more_pages
from nemo_helix_plugin.cli_progress import request_progress
from nemo_helix_plugin.cli_state import DEFAULT_BASE_URL as _DEFAULT_BASE_URL
from nemo_helix_plugin.cli_state import (
    cli_state,
    resolve_cli_workspace,
    resolve_output_format,
    shared_cli_client,
    shared_cli_client_context,
)
from nemo_helix_plugin.cli_state import resolve_base_url as _resolve_base_url
from nemo_helix_plugin.cli_warnings import collect_warnings
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import (
    NemoClientError,
    NemoHTTPError,
    NemoTransportError,
)
from nemo_helix_plugin.client.errors import (
    NotFoundError as PluginNotFoundError,
)
from nemo_helix_plugin.client.response import NemoPaginatedResponse, NemoResponse
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.dependency_help import missing_dependency_message
from nemo_helix_plugin.discovery import AGENT_CLI_GROUP, discover_entry_points
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.refs import FilesetRef, parse_entity_ref
from pydantic import BaseModel, TypeAdapter, ValidationError
from typer.main import get_command as _typer_get_command

logger = logging.getLogger(__name__)

_DEFAULT_WORKSPACE = "default"
_DEPLOYMENT_RESOLUTION_PAGE_SIZE = 100
_LABELS_ADAPTER: TypeAdapter[dict[str, str]] = TypeAdapter(Labels)
_T = TypeVar("_T")

AgentConfigFormatOption = Annotated[
    str | None,
    typer.Option(
        "--config-format",
        help="Defaults to the YAML config_format or nemo-agents-spec-v1 (Fabric). Use nat-workflow-v1 for a raw NAT workflow.",
    ),
]

GatewayReadTimeoutOption = Annotated[
    int | None,
    typer.Option(
        "--gateway-read-timeout-seconds", min=1, help="Maximum seconds the gateway waits between reads from the agent."
    ),
]

_AGENT_LIST_COLUMNS = [
    Column("name"),
    Column("workspace"),
    Column("description"),
    Column("config_format"),
    Column("plugin_managed_agent.type", header="type"),
    Column("created_at"),
]
_PLUGIN_MANAGED_AGENT_TYPE_COLUMNS = [
    Column("type"),
    Column("title"),
    Column("run_arguments", header="run arguments"),
    Column("agent", header="agent here"),
]
_DEPLOYMENT_LIST_COLUMNS = [
    Column("name"),
    Column("agent"),
    Column("workspace"),
    Column("status"),
    Column("endpoint"),
    Column("created_at"),
]
_SESSION_LIST_COLUMNS = [
    Column("name"),
    Column("status"),
    Column("deployment_id"),
    Column("last_active_at"),
    Column("expires_at"),
    Column("created_at"),
]
_POST_RUN_ACTION_LIST_COLUMNS = [
    Column("kind"),
    Column("title"),
    Column("description"),
]
_ENVIRONMENT_LIST_COLUMNS = [
    Column("name"),
    Column("workspace"),
    Column("environment_spec"),
    Column("compute_spec"),
    Column("description"),
    Column("created_at"),
]
_ENVIRONMENT_SPEC_LIST_COLUMNS = [
    Column("name"),
    Column("workspace"),
    Column("provider"),
    Column("description"),
    Column("created_at"),
]
_COMPUTE_SPEC_LIST_COLUMNS = [
    Column("name"),
    Column("workspace"),
    Column("description"),
    Column("created_at"),
]
_SCHEDULE_LIST_COLUMNS = [
    Column("name"),
    Column("agent"),
    Column("cron"),
    Column("paused"),
    Column("next_run_at"),
    Column("last_run_at"),
    Column("last_job"),
    Column("last_error"),
]
_SKILL_LIST_COLUMNS = [
    Column("name"),
    Column("workspace"),
    Column("source"),
    Column("description"),
    Column("created_at"),
]


_AGENT_CLI_PANEL = "Additional commands from plugins"


@dataclass(frozen=True)
class _LazyAgentCliEntry:
    """Metadata-only stand-in for a not-yet-imported agent CLI extension.

    ``help`` is a generic placeholder (entry-point metadata carries no
    description) — same trade-off the top-level ``nemo`` CLI already makes
    for lazily-loaded plugin commands (see ``functional_plugin_entry`` in
    ``nemo_helix_ext.cli.manifest``).
    """

    import_path: str
    help: str
    panel: str = _AGENT_CLI_PANEL
    hidden: bool = False


class _LazyAgentCliGroup(NhxGroup):
    """Group that defers importing plugin agent-CLI extensions until needed.

    ``discover_agent_cli()`` (``nemo_helix_plugin.discovery``) fully imports
    every ``nemo.cli.agents`` entry point up front, which makes plain ``nemo
    agents -h`` pay the import cost of every contributing plugin (e.g. the
    nemo-compass analysis stack) even though none of them is being invoked.
    This group instead lists subcommand names from cheap entry-point metadata
    and only imports/builds a given plugin's Typer app when that specific
    subcommand name is resolved by Click — including when rendering its own
    one-line help, which ``NhxGroup.format_commands`` reads from
    ``_lazy_entries`` instead of calling ``get_command`` for every row.
    Mirrors ``ManifestBackedNhxGroup`` (top-level lazy loading in
    ``nemo_helix_ext.cli.core.lazy_load``) one level down.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        callback = getattr(self, "callback", None)
        self._lazy_entries: dict[str, _LazyAgentCliEntry] = getattr(callback, "__nhx_lazy_agent_cli__", {})

    def list_commands(self, ctx: click.Context) -> list[str]:
        names = list(self.commands)
        for name in self._lazy_entries:
            if name not in self.commands:
                names.append(name)
        return names

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        command = super().get_command(ctx, cmd_name)
        if command is not None:
            return command

        entry = self._lazy_entries.get(cmd_name)
        if entry is None:
            return None

        try:
            cli_cls = resolve_name(entry.import_path)
            cli = cli_cls().get_cli()
        except Exception:
            logger.warning("Failed to load agent CLI extension %r; skipping", cmd_name, exc_info=True)
            return None

        loaded = self._patch_command(_typer_get_command(cli))
        loaded.name = cmd_name
        loaded.hidden = loaded.hidden or entry.hidden
        panel = getattr(loaded, "rich_help_panel", None)
        if panel is None or type(panel).__name__ == "DefaultPlaceholder":
            setattr(loaded, "rich_help_panel", entry.panel)
        self.commands[cmd_name] = loaded
        return loaded


class AgentsCLI(NemoCLI):
    """CLI commands for the Agents plugin."""

    name: ClassVar[str] = "agents"
    description: ClassVar[str] = "Agent lifecycle management — local execution and platform-managed deployments."

    def get_cli(self) -> typer.Typer:
        app = typer.Typer(
            name="agents",
            help=self.description,
            no_args_is_help=False,
            cls=_LazyAgentCliGroup,
        )

        @app.callback(invoke_without_command=True)
        def agents_callback(ctx: typer.Context) -> None:
            if ctx.invoked_subcommand is None:
                typer.echo(ctx.get_help())
                raise typer.Exit(0)

        # Metadata-only discovery: reads entry-point names without importing
        # the plugin modules they point at. Actual imports happen lazily in
        # ``_LazyAgentCliGroup.get_command`` only for the subcommand resolved.
        setattr(
            agents_callback,
            "__nhx_lazy_agent_cli__",
            {
                name: _LazyAgentCliEntry(
                    import_path=entry_point.value,
                    help=f"Agent CLI commands contributed by the {name!r} plugin.",
                )
                for name, entry_point in discover_entry_points(AGENT_CLI_GROUP).items()
            },
        )

        _register_local_commands(app)
        _register_platform_commands(app)
        _register_environment_commands(app)
        _register_skill_commands(app)
        _register_schedule_commands(app)
        _register_post_run_action_commands(app)
        _register_plugin_managed_agent_commands(app)
        _register_job_commands(app)
        return app

    def update_job_cli(self, job_cls: type[NemoJob], group: typer.Typer) -> None:
        # ``nemo agents execute`` fills a plugin-managed agent's hinted context
        # defaults (e.g. models) from the CLI's configuration.
        if job_cls.__module__ == "nemo_agents_plugin.jobs.execute" and job_cls.name == _EXECUTE_JOB_TYPE:
            fill_context_defaults_on_submit(group)


# ---------------------------------------------------------------------------
# Local commands — no platform required
# ---------------------------------------------------------------------------


def _register_local_commands(app: typer.Typer) -> None:
    """Register local agent commands onto *app*."""

    @app.command(rich_help_panel="Local commands")
    def invoke(
        typer_ctx: typer.Context,
        agent_config: Optional[Path] = typer.Option(
            None,
            "--agent-config",
            "-c",
            help="Path to an agent YAML config file.",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        config_format: AgentConfigFormatOption = None,
        input: Optional[str] = typer.Option(
            None,
            "--input",
            "-i",
            help="Input query string for local invocation.",
        ),
        input_file: Optional[Path] = typer.Option(
            None,
            "--input-file",
            help="JSON file containing a list of input queries for batch invocation.",
            exists=True,
        ),
        agent: Optional[str] = typer.Option(
            None,
            "--agent",
            "-a",
            help="Name of a platform-deployed agent to invoke (platform required).",
        ),
        agent_deployment: Optional[str] = typer.Option(
            None,
            "--agent-deployment",
            "-d",
            help="Name of a specific deployment to invoke (platform required).",
        ),
        workspace: WorkspaceOption = None,
        timeout: float = typer.Option(
            300,
            "--timeout",
            "-t",
            envvar="NEMO_AGENTS_INVOKE_TIMEOUT",
            help="Request timeout in seconds for platform invocation.",
        ),
        no_progress: bool = typer.Option(
            False,
            "--no-progress",
            help="Suppress the stderr spinner while waiting for the response.",
        ),
    ) -> None:
        """Invoke an agent — locally (with --agent-config) or via the platform (with --agent or --agent-deployment)."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        if agent_config:
            _local_invoke(
                agent_config, input, input_file, workspace=workspace, base_url=base_url, config_format=config_format
            )
        elif config_format is not None:
            raise typer.BadParameter("--config-format requires --agent-config.")
        elif agent or agent_deployment:
            _platform_invoke(
                base_url,
                workspace,
                agent,
                agent_deployment,
                input,
                input_file,
                timeout=timeout,
                no_progress=no_progress,
            )
        else:
            typer.echo(
                "Error: provide --agent-config for local execution or --agent/--agent-deployment for platform invocation.",
                err=True,
            )
            raise typer.Exit(code=1)

    @app.command(rich_help_panel="Local commands")
    def run(
        agent_config: Path = typer.Option(
            ...,
            "--agent-config",
            "-c",
            help="Path to an agent YAML config file.",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        config_format: AgentConfigFormatOption = None,
        host: str = typer.Option("0.0.0.0", "--host"),
        port: int = typer.Option(8080, "--port", "-p"),
    ) -> None:
        """Run an agent locally as a persistent FastAPI server."""
        _, config_format = _load_agent_config(agent_config, config_format)
        if config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
            cmd = [
                sys.executable,
                "-m",
                "nemo_agents_plugin.fabric.server",
                "--agent-config",
                agent_config.name,
                "--host",
                host,
                "--port",
                str(port),
            ]
        else:
            cmd = ["nat", "start", "fastapi", "--config_file", agent_config.name, "--host", host, "--port", str(port)]

        typer.echo(f"Starting agent server: {' '.join(cmd)}")
        try:
            run_command(cmd, check=True, cwd=agent_config.parent)
        except subprocess.CalledProcessError as exc:
            typer.echo(f"Agent server exited with code {exc.returncode}.", err=True)
            raise typer.Exit(code=exc.returncode)
        except FileNotFoundError:
            if config_format == NAT_WORKFLOW_CONFIG_FORMAT:
                typer.echo("Error: 'nat' command not found.  Install nvidia-nat-core.", err=True)
            else:
                typer.echo(f"Error: server command {cmd[0]!r} was not found.", err=True)
            raise typer.Exit(code=1)

    @app.command(rich_help_panel="Local commands")
    def package(
        agent: Path = typer.Option(
            ...,
            "--agent",
            "-c",
            help="Path to an agent YAML file. Defaults to Fabric. For a raw NAT workflow, pass --config-format nat-workflow-v1.",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        config_format: AgentConfigFormatOption = None,
        pyproject: Optional[Path] = typer.Option(
            None,
            "--pyproject",
            help="Path to pyproject.toml (enables project mode).",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        no_build: bool = typer.Option(
            False,
            "--no-build",
            help="Stop after render — emit Dockerfile + .dockerignore only (no image built).",
        ),
        publish: bool = typer.Option(
            False,
            "--publish",
            help="After building, tag and push to --registry.",
        ),
        format: str = typer.Option(
            "docker",
            "--format",
            help="Packaging format: 'docker' (Jinja2 Dockerfile). 'whl' is reserved for future wheel-based builds and is currently rejected.",
        ),
        dockerfile: Optional[Path] = typer.Option(
            None,
            "--dockerfile",
            help="Use an existing Dockerfile instead of rendering (skips render stage).",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        tag: Optional[str] = typer.Option(
            None,
            "--tag",
            "-t",
            help="Image tag.  Defaults to '<agent-name>-<agent-id>:<agent-version>'.",
        ),
        platform: Optional[list[str]] = typer.Option(
            None,
            "--platform",
            help=(
                "Target platform (e.g. 'linux/amd64' or 'linux/arm64'). "
                "When omitted, defaults to the local daemon's native "
                "platform. Multi-arch builds via buildx are not yet "
                "implemented; pass at most one value."
            ),
        ),
        registry: Optional[str] = typer.Option(
            None,
            "--registry",
            "-r",
            help="Registry to push to, without a URL scheme, e.g. nvcr.io/my-org (required when --publish is set).",
        ),
        push_tag: Optional[str] = typer.Option(
            None,
            "--push-tag",
            help=(
                "Fully-qualified remote tag.  Defaults to '<registry>/<tag>', with a UTC timestamp "
                "to the second appended to the tag when --tag is also omitted."
            ),
        ),
        nemo_version: Optional[str] = typer.Option(
            None,
            "--nemo-version",
            help=(
                "Published nemo-helix release the image pins, e.g. the one the target platform runs "
                "(shown by `nemo cluster-info`). Defaults to this CLI's installed version. Fabric agents only."
            ),
        ),
        output: Optional[Path] = typer.Option(
            None,
            "--output",
            "-o",
            help="Output path for rendered Dockerfile (only used with --no-build). "
            "Defaults to 'Dockerfile' next to --pyproject when given (project root, "
            "so COPY statements resolve), otherwise next to the agent config.",
        ),
        base_image_url: Optional[str] = typer.Option(None, "--base-image-url", envvar="NEMO_AGENTS_BASE_IMAGE_URL"),
        base_image_tag: Optional[str] = typer.Option(None, "--base-image-tag", envvar="NEMO_AGENTS_BASE_IMAGE_TAG"),
        python_version: Optional[str] = typer.Option(None, "--python-version", envvar="NEMO_AGENTS_PYTHON_VERSION"),
        nat_version: Optional[str] = typer.Option(
            None,
            "--nat-version",
            help=(
                "NAT release to install (e.g. '1.7.0').  NAT workflow configs only; "
                "rejected for Fabric agent specs.  Strongly recommended: "
                "pin explicitly so image tags/labels/deps are reproducible.  "
                "When omitted, a baked-in default is used and a warning is printed."
            ),
        ),
        uv_version: Optional[str] = typer.Option(None, "--uv-version", envvar="NEMO_AGENTS_UV_VERSION"),
        allow_root: bool = typer.Option(
            False, "--allow-root", help="Disable non-root USER hardening in the rendered Dockerfile."
        ),
        sandbox_runtime: Optional[str] = typer.Option(
            None,
            "--sandbox-runtime",
            help=(
                "Render an image compatible with a sandbox runtime (e.g. 'openshell'). "
                "Discovers the runtime's image profile and bakes in its required apt "
                "packages + users so the image can run inside that sandbox supervisor."
            ),
        ),
        generate_ignore: bool = typer.Option(
            True, "--ignore/--no-ignore", help="Generate a .dockerignore file alongside the Dockerfile."
        ),
        skip_validation: bool = typer.Option(
            False, "--skip-validation", help="Bypass agent config validation before build."
        ),
        agent_version: Optional[str] = typer.Option(None, "--agent-version", help="Override agent version OCI label."),
        agent_author: Optional[str] = typer.Option(None, "--agent-author", help="Override agent author OCI label."),
        template: Optional[str] = typer.Option(
            None, "--template", help="Path to an external Jinja2 Dockerfile template."
        ),
    ) -> None:
        """Package a Fabric or NAT agent -- render -> validate -> build -> publish.

        \b
        Progressive pipeline controlled by flags:
          --no-build                    emit Dockerfile + .dockerignore (no image)
          (default)                     render + validate + build
          --publish --registry ...      render + validate + build + push

        \b
        Platform behavior:
          - no --platform     image built for the local daemon's native platform
          - one --platform    image built for that platform (cross-arch via buildx)
          - multi --platform  rejected -- multi-arch builds via buildx are not
                              yet wired up; build per-arch and combine with
                              ``docker buildx imagetools create`` until then.
        """
        _validate_package_flags(
            no_build=no_build,
            publish=publish,
            registry=registry,
            format=format,
            template=template,
            platform=platform,
        )

        from nemo_agents_plugin.container.builder import detect_agent_config_format

        try:
            config_format = detect_agent_config_format(agent, config_format=config_format)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1)

        if config_format == NAT_WORKFLOW_CONFIG_FORMAT:
            _warn_if_nat_version_unpinned(nat_version)
        elif config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT and nat_version is not None:
            typer.echo(
                "Error: --nat-version is only valid for NAT workflow packaging; "
                "Fabric agent packaging does not use NAT_VERSION.",
                err=True,
            )
            raise typer.Exit(code=1)
        if config_format == NAT_WORKFLOW_CONFIG_FORMAT and nemo_version is not None:
            typer.echo("Error: --nemo-version is only valid for Fabric agent packaging.", err=True)
            raise typer.Exit(code=1)
        if dockerfile is not None and nemo_version is not None:
            typer.echo(
                "Error: --nemo-version pins the generated Dockerfile; a custom --dockerfile installs its own nemo-helix.",
                err=True,
            )
            raise typer.Exit(code=1)
        contract_version = nemo_version.removeprefix("v") if nemo_version else None

        if no_build:
            _package_render_only(
                agent_config=agent,
                config_format=config_format,
                pyproject=pyproject,
                output=output,
                format=format,
                template=template,
                allow_root=allow_root,
                sandbox_runtime=sandbox_runtime,
                agent_version=agent_version,
                agent_author=agent_author,
                generate_ignore=generate_ignore,
                base_image_url=base_image_url,
                base_image_tag=base_image_tag,
                python_version=python_version,
                nat_version=nat_version,
                uv_version=uv_version,
                contract_version=contract_version,
            )
            return

        if publish:
            from nemo_agents_plugin.container.registry import registry_has_credentials, registry_login_hint

            assert registry is not None  # guaranteed by _validate_package_flags
            destination = push_tag or registry
            has_credentials = registry_has_credentials(destination)
            if has_credentials is False:
                typer.echo(
                    f"Warning: Docker has no credentials for {destination}; the push will fail unless the "
                    f"registry accepts anonymous pushes. {registry_login_hint(destination)}",
                    err=True,
                )
            elif has_credentials is None:
                typer.echo(f"Warning: could not read Docker's credential store to check {destination}.", err=True)

        from nemo_agents_plugin.container.builder import build_fabric_agent_image, build_nat_agent_image
        from nemo_agents_plugin.container.errors import AgentPackagingError

        try:
            if config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
                result_tag = build_fabric_agent_image(
                    agent,
                    pyproject=pyproject,
                    dockerfile=dockerfile,
                    tag=tag,
                    base_image_url=base_image_url,
                    base_image_tag=base_image_tag,
                    python_version=python_version,
                    uv_version=uv_version,
                    allow_root=allow_root,
                    sandbox_runtime=sandbox_runtime,
                    agent_version=agent_version,
                    agent_author=agent_author,
                    template_path=template,
                    skip_validation=skip_validation,
                    generate_ignore=generate_ignore,
                    platforms=platform,
                    on_progress=typer.echo,
                    contract_version=contract_version,
                )
            else:
                result_tag = build_nat_agent_image(
                    agent,
                    pyproject=pyproject,
                    dockerfile=dockerfile,
                    tag=tag,
                    nat_version=nat_version,
                    base_image_url=base_image_url,
                    base_image_tag=base_image_tag,
                    python_version=python_version,
                    uv_version=uv_version,
                    allow_root=allow_root,
                    sandbox_runtime=sandbox_runtime,
                    agent_version=agent_version,
                    agent_author=agent_author,
                    template_path=template,
                    skip_validation=skip_validation,
                    generate_ignore=generate_ignore,
                    platforms=platform,
                    on_progress=typer.echo,
                )
        except (ValueError, AgentPackagingError) as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1)

        typer.echo(f"Image ready: {result_tag}")

        if not publish:
            return

        from nemo_agents_plugin.container.publisher import docker_push
        from nemo_agents_plugin.container.registry import registry_login_hint

        assert registry is not None  # guaranteed by _validate_package_flags
        if push_tag is None and tag is None:
            repository, _, version_tag = result_tag.rpartition(":")
            if not repository or "/" in version_tag:
                repository, version_tag = result_tag, "latest"
            suffix = f"-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
            push_tag = f"{registry.rstrip('/')}/{repository}:{version_tag[: 128 - len(suffix)]}{suffix}"
        try:
            remote = docker_push(local_tag=result_tag, registry=registry, push_tag=push_tag, on_progress=typer.echo)
        except AgentPackagingError as exc:
            typer.echo(f"Error: {exc}\n{registry_login_hint(push_tag or registry)}", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Published: {remote}")


# Note: job commands such as ``evaluate`` are auto-generated from ``agents.*``
# ``nemo.jobs`` entry points. ``optimize`` is a sibling plugin's ``nemo.cli.agents``
# contribution, mounted alongside the other ``nemo.cli.agents`` entries in ``AgentsCLI.get_cli``.


def _validate_package_flags(
    *,
    no_build: bool,
    publish: bool,
    registry: Optional[str],
    format: str,
    template: Optional[str],
    platform: Optional[list[str]] = None,
) -> None:
    """Fail fast on flag combinations that cannot be satisfied."""
    if no_build and publish:
        typer.echo(
            "Error: --no-build and --publish are mutually exclusive.  "
            "--no-build emits a Dockerfile without building, so there is nothing to publish.",
            err=True,
        )
        raise typer.Exit(code=1)

    if publish and not registry:
        typer.echo(
            "Error: --publish requires --registry (e.g. --registry nvcr.io/my-org).",
            err=True,
        )
        raise typer.Exit(code=1)

    if registry:
        from nemo_agents_plugin.container.registry import registry_scheme_error

        scheme_error = registry_scheme_error(registry)
        if scheme_error:
            typer.echo(f"Error: {scheme_error}", err=True)
            raise typer.Exit(code=1)

    if format not in {"docker", "whl"}:
        typer.echo(f"Error: --format must be 'docker' or 'whl' (got '{format}').", err=True)
        raise typer.Exit(code=1)

    # ``whl`` was scaffolded in the original CLI surface but never wired
    # into the build path — reject up front so we don't silently ignore
    # the flag in a build invocation. ``--agent-whl`` was removed entirely;
    # when wheel packaging actually lands, re-add the flag together with
    # the validator branch that checks for it.
    if format == "whl":
        typer.echo(
            "Error: --format whl is not yet implemented. "
            "Use --format docker (the default) until wheel packaging lands.",
            err=True,
        )
        raise typer.Exit(code=1)

    if template is not None and not Path(template).is_file():
        typer.echo(f"Error: --template file not found: {template}", err=True)
        raise typer.Exit(code=1)

    # Multi-arch builds require a buildx-backed pipeline that this PR does
    # not implement.  Rejecting the flag prevents the earlier behavior of
    # printing a fake "Multi-arch manifest pushed via buildx" success while
    # actually building (and pushing) only a single-arch image.
    if platform and len(platform) > 1:
        typer.echo(
            "Error: multi-arch --platform is not yet implemented. "
            "Pass at most one --platform; for multi-arch images, build each "
            "platform separately and combine with `docker buildx imagetools create`.",
            err=True,
        )
        raise typer.Exit(code=1)


def _warn_if_nat_version_unpinned(nat_version: Optional[str]) -> None:
    """Emit a soft warning when ``--nat-version`` falls through to the default.

    Reproducibility hinges on callers pinning ``nvidia-nat`` explicitly (via
    ``--nat-version`` or the ``NAT_VERSION`` env var) — otherwise the OCI
    labels, image tags, and installed plugin set are implicitly tied to
    whatever default happens to be baked into the plugin.  The warning goes
    to stderr so it does not corrupt piped Dockerfile output in ``--no-build``
    renders.
    """
    from nemo_agents_plugin.container.template import resolve_value_with_source

    resolved, source = resolve_value_with_source("nat_version", nat_version)
    if source == "default":
        typer.echo(
            f"warning: --nat-version not provided; defaulting to '{resolved}'. "
            "Pass --nat-version or set NAT_VERSION to pin explicitly.",
            err=True,
        )


def _package_render_only(
    *,
    agent_config: Path,
    config_format: str,
    pyproject: Optional[Path],
    output: Optional[Path],
    format: str,
    template: Optional[str],
    allow_root: bool,
    sandbox_runtime: Optional[str],
    agent_version: Optional[str],
    agent_author: Optional[str],
    generate_ignore: bool,
    base_image_url: Optional[str],
    base_image_tag: Optional[str],
    python_version: Optional[str],
    nat_version: Optional[str],
    uv_version: Optional[str],
    contract_version: Optional[str] = None,
) -> None:
    """Implements the ``--no-build`` path: render files and exit."""
    # ``--format whl`` is rejected globally by ``_validate_package_flags``
    # before we get here; assert for the developer who deletes that guard.
    assert format == "docker", f"unreachable: format={format!r}"

    from nemo_agents_plugin.container.template import (
        render_dockerignore,
        render_fabric_dockerfile,
        render_nat_dockerfile,
    )

    try:
        if config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
            content = render_fabric_dockerfile(
                agent_config,
                pyproject,
                base_image_url=base_image_url,
                base_image_tag=base_image_tag,
                python_version=python_version,
                uv_version=uv_version,
                allow_root=allow_root,
                sandbox_runtime=sandbox_runtime,
                agent_version=agent_version,
                agent_author=agent_author,
                template_path=template,
                contract_version=contract_version,
            )
        else:
            content = render_nat_dockerfile(
                agent_config,
                pyproject,
                base_image_url=base_image_url,
                base_image_tag=base_image_tag,
                python_version=python_version,
                nat_version=nat_version,
                uv_version=uv_version,
                allow_root=allow_root,
                sandbox_runtime=sandbox_runtime,
                agent_version=agent_version,
                agent_author=agent_author,
                template_path=template,
            )
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    user_chose_output = output is not None
    if output is None:
        # In --pyproject (project) mode the Dockerfile MUST live at the project
        # root so ``COPY pyproject.toml .``, ``COPY uv.lock* .`` and ``COPY . .``
        # resolve against the correct build context.  In config-only mode there
        # is no project root, so fall back to the config's directory.
        if pyproject is not None:
            output = pyproject.parent / "Dockerfile"
        else:
            output = agent_config.parent / "Dockerfile"

    # Refuse to clobber a pre-existing Dockerfile when we picked the path
    # ourselves — silently overwriting a hand-tuned Dockerfile is the kind
    # of data loss CI runs are too coarse to catch.  A file we wrote on a
    # previous run (identified by the plugin's sentinel header) is safe to
    # regenerate.  When the user passes ``--output`` explicitly we treat
    # that as informed consent and overwrite unconditionally.
    from nemo_agents_plugin.container.template import is_plugin_managed

    if not user_chose_output and output.exists() and not is_plugin_managed(output):
        typer.echo(
            f"Error: refusing to overwrite existing file {output}. "
            "Pass --output to choose a different path (or to overwrite "
            "explicitly).",
            err=True,
        )
        raise typer.Exit(code=1)

    # Filesystem writes can fail for reasons completely unrelated to the
    # render logic (read-only mount, missing parent dir, disk full,
    # ENOSPC, EACCES).  Convert those into the same ``Error: ...`` +
    # ``typer.Exit(1)`` shape as the ``ValueError`` branch above so the
    # operator sees a clean CLI error instead of a Python traceback, and
    # so success-path stdout is never partially printed before a crash.
    try:
        output.write_text(content, encoding="utf-8")
    except OSError as exc:
        typer.echo(f"Error: failed to write Dockerfile to {output}: {exc}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Dockerfile written to {output}")

    if generate_ignore:
        # ``render_dockerignore`` returns ``None`` when a user-owned
        # ``.dockerignore`` is preserved (first-line sentinel check).  Be
        # explicit about which outcome happened so the user knows whether
        # their file was touched.
        try:
            ignore_path = render_dockerignore(output.parent)
        except OSError as exc:
            typer.echo(
                f"Error: failed to write .dockerignore to {output.parent / '.dockerignore'}: {exc}",
                err=True,
            )
            raise typer.Exit(code=1)
        if ignore_path is None:
            typer.echo(
                f"Preserved existing .dockerignore at {output.parent / '.dockerignore'} (not generated by this plugin)."
            )
        else:
            typer.echo(f".dockerignore written to {ignore_path}")


# ---------------------------------------------------------------------------
# Agent Resources commands — require a running cluster
# ---------------------------------------------------------------------------


def _register_platform_commands(app: typer.Typer) -> None:
    """Register Agent Resources commands (require a running cluster) onto *app*."""

    @app.command(rich_help_panel="Deployed agent interaction")
    def chat(
        typer_ctx: typer.Context,
        input: Optional[str] = typer.Option(
            None,
            "--input",
            "-i",
            help="Optional first message to send before prompting for the next turn.",
        ),
        agent_deployment: Optional[str] = typer.Option(
            None,
            "--agent-deployment",
            "-d",
            help="Deployment to start a new persisted session against.",
        ),
        session: Optional[str] = typer.Option(
            None,
            "--session",
            "-s",
            help="Name of an existing persisted session to resume.",
        ),
        session_name: Optional[str] = typer.Option(
            None,
            "--session-name",
            help="Name for a new session; valid only with --agent-deployment.",
        ),
        workspace: WorkspaceOption = None,
        timeout: float = typer.Option(
            300,
            "--timeout",
            "-t",
            min=0.001,
            envvar="NEMO_AGENTS_INVOKE_TIMEOUT",
            help="Request timeout in seconds for each streamed agent turn.",
        ),
    ) -> None:
        """Chat interactively with a new or existing deployed-agent session."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        _validate_session_chat_options(
            agent_deployment=agent_deployment,
            session=session,
            session_name=session_name,
            input=input,
        )
        if not _is_interactive_session_chat():
            typer.echo(
                "Error: Agent chat requires an interactive terminal. "
                "Use `nemo agents invoke` for one-shot or scripted input.",
                err=True,
            )
            raise typer.Exit(code=2)

        _platform_session_chat(
            base_url=_resolve_base_url(),
            workspace=workspace,
            agent_deployment=agent_deployment,
            session=session,
            session_name=session_name,
            input=input,
            timeout=timeout,
        )

    sessions_app = typer.Typer(
        name="sessions",
        help="Discover and manage persisted deployed-agent sessions.",
        no_args_is_help=True,
    )
    app.add_typer(sessions_app, rich_help_panel="Deployed agent interaction")

    @sessions_app.command(name="list")
    @collect_warnings
    def sessions_list(
        ctx: typer.Context,
        agent_deployment: Optional[str] = typer.Option(
            None,
            "--agent-deployment",
            "-d",
            help="Limit results to sessions bound to this deployment.",
        ),
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List persisted sessions, newest first."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        query_params: ListSessionsQueryParams | None = None
        if agent_deployment is not None:
            if not agent_deployment.strip():
                typer.echo("Error: --agent-deployment must not be empty.", err=True)
                raise typer.Exit(code=2)
            if resolve_output_format(ctx, output_format) == "code":
                # The filter needs the deployment's ID, which only an API call can resolve.
                typer.echo("Error: --agent-deployment cannot be combined with --output-format code.", err=True)
                raise typer.Exit(code=2)
            deployment = _run_sdk(
                "GET agent API",
                lambda: _json_from_response(client.get_deployment(workspace=workspace, name=agent_deployment)),
            )
            deployment_id = _require_deployment_id(deployment, agent_deployment)
            query_params = {"filter[deployment_id]": deployment_id}

        _print_list(
            ctx,
            client,
            "list_sessions",
            {"workspace": workspace, "query_params": query_params},
            default_columns=_SESSION_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @sessions_app.command(name="get")
    def sessions_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Session name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get a persisted session by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_session", {"workspace": workspace, "name": name}, output_format)

    @sessions_app.command(name="close")
    def sessions_close(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Session name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Close a session and release its deployed runtime."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Close session '{name}'? It cannot be resumed after it is closed.", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "POST agent API",
            lambda: _json_from_response(client.close_session(workspace=workspace, name=name)),
        )
        typer.echo(f"Session '{name}' closed.")

    @app.command(rich_help_panel="Agent Resources")
    def register(
        typer_ctx: typer.Context,
        name: str = typer.Option(..., "--name", "-n", help="Agent name."),
        agent_config: Path | None = typer.Option(
            None,
            "--agent-config",
            "-c",
            help="Optional path to an agent YAML config file.",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        config_format: AgentConfigFormatOption = None,
        description: str = typer.Option("", "--description"),
        label: list[str] = typer.Option(
            [],
            "--label",
            "-l",
            help="Agent label as KEY=VALUE, e.g. team=search. Repeatable.",
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Register an agent on the platform."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        registration, artifacts = _validate_agent_config_for_register(
            agent_config, name=name, config_format=config_format
        )
        labels = _parse_labels(label)
        resp = _register_agent_from_validated_config(
            description=description,
            labels=labels,
            registration=registration,
            artifacts=artifacts,
            workspace=workspace,
            client=_agents_client(base_url, workspace),
        )
        typer.echo(json.dumps(resp, indent=2))

    @app.command(name="list", rich_help_panel="Agent Resources")
    @collect_warnings
    def list_agents(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
        label: list[str] = typer.Option(
            [],
            "--label",
            "-l",
            help="Only list agents with this label, as KEY=VALUE. Repeat to require several labels.",
        ),
    ) -> None:
        """List agents on the platform."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        query_params: ListAgentsQueryParams = {}
        if labels := _parse_labels(label):
            query_params["filter"] = json.dumps({f"labels.{key}": value for key, value in labels.items()})
        _print_list(
            ctx,
            client,
            "list_agents",
            {"workspace": workspace, "query_params": query_params},
            default_columns=_AGENT_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @app.command(rich_help_panel="Agent Resources")
    def get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Agent name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get an agent by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_agent", {"workspace": workspace, "name": name}, output_format)

    @app.command(rich_help_panel="Agent Resources")
    def delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Agent name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete an agent from the platform."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete agent '{name}'?", yes=yes)
        _delete_agent_entity(agent_name=name, workspace=workspace, client=_agents_client(base_url, workspace))
        typer.echo(f"Agent '{name}' deleted.")

    @app.command(rich_help_panel="Agent Resources")
    def deploy(
        typer_ctx: typer.Context,
        agent: str = typer.Option(..., "--agent", "-a", help="Name of the agent to deploy."),
        name: Optional[str] = typer.Option(None, "--name", "-n", help="Deployment name (auto-generated if omitted)."),
        mode: Optional[str] = typer.Option(
            None,
            "--mode",
            help=(
                "Runtime backend: subprocess, docker, k8s, openshell, or opensandbox. Defaults to subprocess when the "
                "platform allows it, otherwise to the first enabled mode that needs no --image."
            ),
        ),
        image: Optional[str] = typer.Option(
            None,
            "--image",
            "-i",
            help=(
                "Container image for docker/k8s/openshell/opensandbox modes. Falls back to the agent's "
                "reference.container_image, then deployments.default_image."
            ),
        ),
        use_image_entrypoint: bool = typer.Option(
            False,
            "--use-image-entrypoint",
            help=(
                "For docker/k8s modes, preserve the image ENTRYPOINT/CMD instead of "
                "injecting the platform-owned agent server command."
            ),
        ),
        environment: Optional[str] = typer.Option(
            None,
            "--environment",
            "-e",
            help=(
                "AgentEnvironment to deploy under, as a 'workspace/name' ref "
                "(e.g. 'default/repo-research-ben'). Its EnvironmentSpec is merged "
                "into the agent config and its ComputeSpec/secret refs are "
                "snapshotted onto the deployment at create time."
            ),
        ),
        gateway_read_timeout_seconds: GatewayReadTimeoutOption = None,
        wait: bool = typer.Option(
            True,
            "--wait/--no-wait",
            help=(
                "Wait for the deployment to reach a terminal status (running or failed) "
                "before returning.  Exits 0 only on running; exits 1 with the failure "
                "reason if runtime startup fails or readiness times out. "
                "Pass --no-wait for fire-and-forget behaviour (the original "
                "default — returns the pending deployment immediately as JSON)."
            ),
        ),
        timeout: int = typer.Option(
            300,
            "--timeout",
            "-t",
            help="Maximum seconds to wait for a terminal status (only with --wait).",
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Deploy an agent on the platform.

        Blocks until the deployment is ``running`` (exit 0) or ``failed`` /
        timed out (exit 1) by default, so the exit code reflects the actual
        outcome of runtime startup instead of merely the API call.  Use
        ``--no-wait`` to keep the previous fire-and-forget behaviour for
        scripted pipelines that prefer to poll separately via ``nemo agents
        deployments wait``.

        Container modes (``--mode docker|k8s|openshell|opensandbox``) compile to the nemo-deployments
        plugin. Requires a configured deployments executor (``deployments.executors``
        / ``agents.deployments.docker_executor``, ``k8s_executor``, ``openshell_executor``, or ``opensandbox_executor``). Container
        endpoint gateway routing and the full k8s runtime contract (in-cluster
        inference gateway, wheel staging) are still evolving — docker mode is the
        supported local path today.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        valid_modes: tuple[str, ...] = ("subprocess", *sorted(CONTAINER_DEPLOYMENT_MODES))
        if mode is not None and mode not in valid_modes:
            typer.echo(f"Invalid --mode {mode!r}; expected {', '.join(valid_modes)}.", err=True)
            raise typer.Exit(code=2)
        if image and mode in (None, "subprocess"):
            typer.echo("--image requires --mode docker, k8s, openshell, or opensandbox.", err=True)
            raise typer.Exit(code=2)
        if use_image_entrypoint and (mode is None or not supports_image_entrypoint(mode)):
            typer.echo(_USE_IMAGE_ENTRYPOINT_MODE_ERROR, err=True)
            raise typer.Exit(code=2)

        base_url = _resolve_base_url()
        if environment is not None and not environment.strip():
            typer.echo("--environment must not be empty.", err=True)
            raise typer.Exit(code=2)
        client = _agents_client(base_url, workspace)
        if mode is None:
            mode = _default_deployment_mode(_list_deployment_modes(client, workspace))
        payload: dict[str, Any] = {"agent": agent, "deployment_mode": mode}
        if name:
            payload["name"] = name
        if image:
            payload["image"] = image
        if use_image_entrypoint:
            payload["use_image_entrypoint"] = True
        if environment is not None:
            payload["environment"] = environment
        if gateway_read_timeout_seconds is not None:
            payload["gateway_read_timeout_seconds"] = gateway_read_timeout_seconds
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(
                client.create_deployment(workspace=workspace, body=CreateDeploymentRequest.model_validate(payload))
            ),
        )
        if not wait:
            typer.echo(json.dumps(resp, indent=2))
            return

        # The API returns the pending entity; wait for it to settle before exiting.
        deployment_name = resp.get("name") if isinstance(resp, dict) else None
        if not deployment_name:
            # Defensive: should never happen if the API contract holds.
            typer.echo(json.dumps(resp, indent=2))
            typer.echo(
                "Warning: deployment created but its name was missing from the response; "
                "skipping --wait. Use `nemo agents deployments list` to find it.",
                err=True,
            )
            return

        success = _wait_for_deployment(client, workspace, deployment_name, timeout=timeout)
        raise typer.Exit(code=0 if success else 1)

    @app.command(rich_help_panel="Agent Resources")
    def redeploy(
        typer_ctx: typer.Context,
        agent: str = typer.Option(..., "--agent", "-a", help="Name of the deployed agent to rebuild."),
        agent_config: Path = typer.Option(
            ...,
            "--agent-config",
            "-c",
            help="Path to the new agent YAML config file to redeploy from.",
            exists=True,
            file_okay=True,
            dir_okay=False,
        ),
        config_format: AgentConfigFormatOption = None,
        description: str = typer.Option("", "--description", help="Agent description (as on register)."),
        label: list[str] = typer.Option(
            [],
            "--label",
            "-l",
            help="Agent label as KEY=VALUE. Repeatable. Replaces the agent's labels; omit to keep them.",
        ),
        clear_labels: bool = typer.Option(
            False, "--clear-labels", help="Recreate the agent with no labels. Cannot be combined with --label."
        ),
        name: Optional[str] = typer.Option(
            None, "--name", "-n", help="Deployment name for the new deployment (auto-generated if omitted)."
        ),
        mode: Optional[str] = typer.Option(
            None,
            "--mode",
            help=(
                "Runtime backend: subprocess, docker, k8s, openshell, or opensandbox. "
                "Auto-detected from the existing deployment when omitted."
            ),
        ),
        image: Optional[str] = typer.Option(
            None,
            "--image",
            "-i",
            help=(
                "Container image for docker/k8s/openshell/opensandbox modes. "
                "Auto-detected from the existing deployment when omitted."
            ),
        ),
        use_image_entrypoint: Optional[bool] = typer.Option(
            None,
            "--use-image-entrypoint/--no-use-image-entrypoint",
            help=(
                "For docker/k8s modes, preserve the image ENTRYPOINT/CMD instead of "
                "injecting the platform-owned agent server command. Auto-detected "
                "from the existing deployment when omitted."
            ),
        ),
        environment: Optional[str] = typer.Option(
            None,
            "--environment",
            "-e",
            help=(
                "Environment as a 'workspace/name' ref or inline JSON object. "
                "Omit to keep the existing environment or pass an empty string to clear it."
            ),
        ),
        gateway_read_timeout_seconds: GatewayReadTimeoutOption = None,
        wait: bool = typer.Option(
            True,
            "--wait/--no-wait",
            help=(
                "Wait for the new deployment to reach a terminal status (running or "
                "failed) before returning. Exits 0 only on running; exits 1 on "
                "failure or timeout. Pass --no-wait to return the pending deployment "
                "immediately as JSON."
            ),
        ),
        timeout: int = typer.Option(
            300,
            "--timeout",
            "-t",
            help="Maximum seconds to wait for deletion of a reused name and, separately, for startup with --wait.",
        ),
        yes: YesOption = False,
        workspace: WorkspaceOption = None,
    ) -> None:
        """Redeploy an agent from a new config, in one command.

        Wraps the four steps you would otherwise run by hand to push a changed
        agent config to a running agent: ``undeploy`` → ``delete`` → ``register``
        → ``deploy`` (the agent entity is immutable by name, so it must be torn
        down and rebuilt). The new config is validated before any teardown, so a
        bad config is a safe no-op; once teardown starts the operation is not
        atomic but each step is check-first, so it is safe to re-run. Omitted
        runtime flags are auto-detected from the existing deployment. See the
        Deploy Agents docs for the full contract.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()

        # 1. Fail-fast: validate the new config client-side, before any teardown.
        #    A bad config aborts here with zero side effects.
        registration, artifacts = _validate_agent_config_for_register(
            agent_config, name=agent, config_format=config_format
        )

        reference = registration.reference
        if reference is not None and reference.fileset is not None:
            ref = parse_entity_ref(reference.fileset, default_workspace=workspace)
            files_client = shared_cli_client(FilesClient)
            _run_sdk(
                "GET referenced fileset",
                lambda: files_client.get_fileset(workspace=ref.workspace, name=ref.name).data(),
            )
            reference.fileset = FilesetRef(f"{ref.workspace}/{ref.name}")
        if clear_labels and label:
            typer.echo("Error: --clear-labels cannot be combined with --label.", err=True)
            raise typer.Exit(code=2)
        labels = _parse_labels(label)

        client = _agents_client(base_url, workspace)

        available_modes = _list_deployment_modes(client, workspace)
        with _redeploy_lock(client, workspace, agent, supported=available_modes.supports_redeploy_locks) as lock_params:
            # Recreating the agent would otherwise drop its labels, so carry them over
            # unless the caller passed --label, which replaces them, or --clear-labels.
            if not label and not clear_labels:
                labels = _run_sdk("GET agent API", lambda: _existing_agent_labels(client, agent, workspace))

            # 2. Auto-detect runtime args from the agent's existing deployment(s).
            #    Explicit flags always win; omitted flags are filled from the
            #    existing deployment, erroring if multiple deployments disagree.
            deployments = _run_sdk("GET agent API", lambda: _list_deployment_maps(client, workspace))
            named_deployment = next((dep for dep in deployments if dep["name"] == name), None)
            if named_deployment is not None and named_deployment["agent"] != agent:
                raise click.ClickException(
                    f"Deployment {name!r} belongs to another agent, {named_deployment['agent']!r}."
                )
            existing = [dep for dep in deployments if dep["agent"] == agent]

            def _detect(field: str, explicit: Any, *, default: Any) -> Any:
                if explicit is not None:
                    return explicit
                # De-dupe existing deployments' values for this field. Values are not
                # necessarily hashable — ``environment`` can be an inline dict — so key
                # the de-dupe on a stable JSON serialization rather than putting raw
                # values in a set. Treat an unset value (None / "") as a distinct
                # "absent" state so an absent-vs-named disagreement is not silently
                # collapsed onto the named value.
                by_key: dict[str, Any] = {}
                for dep in existing:
                    raw = dep.get(field)
                    key = "\0absent" if raw in (None, "") else json.dumps(raw, sort_keys=True, default=str)
                    by_key.setdefault(key, raw)
                if len(by_key) > 1:
                    typer.echo(
                        f"Error: agent {agent!r} has multiple deployments that disagree on "
                        f"{field!r}; pass the corresponding flag explicitly to disambiguate.",
                        err=True,
                    )
                    raise typer.Exit(code=2)
                if by_key:
                    only = next(iter(by_key.values()))
                    if only not in (None, ""):
                        return only
                return default

            resolved_mode = _detect("deployment_mode", mode, default=None)
            if resolved_mode is None:
                resolved_mode = _default_deployment_mode(available_modes)
            resolved_image = _detect("image", image, default=None)
            resolved_use_entrypoint = bool(_detect("use_image_entrypoint", use_image_entrypoint, default=False))
            explicit_environment = (
                _run_sdk("Validate --environment", lambda: AgentEnvironmentInline.model_validate_json(environment))
                if environment and environment.lstrip().startswith("{")
                else environment
            )
            resolved_environment = _detect("environment", explicit_environment, default=None)
            resolved_read_timeout = _detect("gateway_read_timeout_seconds", gateway_read_timeout_seconds, default=None)

            valid_modes: tuple[str, ...] = ("subprocess", *sorted(CONTAINER_DEPLOYMENT_MODES))
            if resolved_mode not in valid_modes:
                typer.echo(f"Invalid --mode {resolved_mode!r}; expected {', '.join(valid_modes)}.", err=True)
                raise typer.Exit(code=2)
            enabled_modes = [availability.mode for availability in available_modes.data if availability.enabled]
            if resolved_mode not in enabled_modes:
                typer.echo(
                    f"Error: deployment mode {resolved_mode!r} is disabled on this platform; "
                    f"pass --mode with one of: {', '.join(enabled_modes)}.",
                    err=True,
                )
                raise typer.Exit(code=2)
            resolved_availability = next(a for a in available_modes.data if a.mode == resolved_mode)
            if resolved_availability.requires_image and not resolved_image:
                typer.echo(
                    f"Error: deployment mode {resolved_mode!r} has no default image on this platform; pass --image.",
                    err=True,
                )
                raise typer.Exit(code=2)
            if resolved_image and resolved_mode == "subprocess":
                typer.echo("--image requires --mode docker, k8s, openshell, or opensandbox.", err=True)
                raise typer.Exit(code=2)
            if resolved_use_entrypoint and not supports_image_entrypoint(resolved_mode):
                typer.echo(_USE_IMAGE_ENTRYPOINT_MODE_ERROR, err=True)
                raise typer.Exit(code=2)
            if resolved_environment is not None and not str(resolved_environment).strip():
                resolved_environment = None

            payload: dict[str, Any] = {"agent": agent, "deployment_mode": resolved_mode}
            if name:
                payload["name"] = name
            if resolved_image:
                payload["image"] = resolved_image
            if resolved_use_entrypoint:
                payload["use_image_entrypoint"] = True
            if resolved_environment is not None:
                payload["environment"] = resolved_environment
            if resolved_read_timeout is not None:
                payload["gateway_read_timeout_seconds"] = resolved_read_timeout
            deployment_request = _run_sdk(
                "Validate deployment", lambda: CreateDeploymentRequest.model_validate(payload)
            )

            agents_command = ["nemo"]
            if context_name := typer_ctx.find_root().params.get("context_name"):
                agents_command += ["--context", context_name]
            agents_command += ["--base-url", base_url, "agents"]

            def recovery_command() -> str:
                args = [*agents_command, "redeploy", "--agent", agent, "--agent-config", str(agent_config)]
                if config_format is not None:
                    args += ["--config-format", config_format]
                args += ["--workspace", workspace, "--mode", deployment_request.deployment_mode]
                if name:
                    args += ["--name", name]
                if deployment_request.image or image is not None:
                    args += ["--image", deployment_request.image]
                if deployment_request.use_image_entrypoint:
                    args.append("--use-image-entrypoint")
                elif use_image_entrypoint is False:
                    args.append("--no-use-image-entrypoint")
                env = deployment_request.environment
                if isinstance(env, AgentEnvironmentInline):
                    env = env.model_dump_json(exclude_unset=True)
                if env is not None or environment is not None:
                    args += ["--environment", env or ""]
                if deployment_request.gateway_read_timeout_seconds is not None:
                    args += ["--gateway-read-timeout-seconds", str(deployment_request.gateway_read_timeout_seconds)]
                if description:
                    args += ["--description", description]
                for key, value in labels.items():
                    args += ["--label", f"{key}={value}"]
                if clear_labels:
                    args.append("--clear-labels")
                if not wait:
                    args.append("--no-wait")
                args += ["--timeout", str(timeout)]
                return shlex.join(args)

            if named_deployment is not None and named_deployment["status"] == "failed":
                hint = _failed_deployment_hint(agents_command, workspace, named_deployment["name"])
                typer.echo(f"Error: {hint}\n  {recovery_command()}", err=True)
                raise typer.Exit(code=1)

            live = [dep for dep in existing if dep.get("status") in _LIVE_DEPLOYMENT_STATUSES]

            # 3. Confirm once, before any destructive step (unless --yes).
            summary = f"Redeploy agent '{agent}' from '{agent_config}'? This tears down and recreates it"
            if live:
                summary += f" (undeploying {len(live)} live deployment(s))"
            confirm_destructive(f"{summary}.", yes=yes)

            # 4. Mark live deployments for deletion and wait if reusing a name.
            try:
                if live:
                    if named_deployment is not None:
                        # The deletion poll needs deployment READ, which LIST and DELETE do not grant.
                        _run_sdk(
                            "GET agent API",
                            lambda: client.get_deployment(workspace=workspace, name=named_deployment["name"]).data(),
                        )
                    for dep in live:
                        dep_name = dep["name"]
                        _run_sdk(
                            "DELETE agent API",
                            lambda dep_name=dep_name: client.delete_deployment(
                                workspace=workspace, name=dep_name, query_params=lock_params
                            ).data(),
                        )
                    typer.echo(f"Undeployed {len(live)} deployment(s) for agent '{agent}'.")
                else:
                    typer.echo(f"No live deployments to undeploy for agent '{agent}'.")

                if named_deployment is not None:
                    async_client = cli_state(typer_ctx).async_typed_client(AsyncAgentsClient)
                    _run_sdk(
                        "GET agent API",
                        lambda: asyncio.run(
                            _wait_for_deployment_deletion(
                                async_client,
                                workspace,
                                named_deployment["name"],
                                timeout=timeout,
                                agents_command=agents_command,
                            )
                        ),
                    )
            except (typer.Exit, RedeployLockLost):
                typer.echo(
                    f"Redeploy stopped before deleting the agent. Check deployment status before retrying:\n  {recovery_command()}",
                    err=True,
                )
                raise

            stage = "delete"
            try:
                # 5. Delete the agent entity, preserving its ethos fileset.
                if _run_sdk(
                    "DELETE agent API",
                    lambda: _delete_agent_entity_if_present(
                        client, agent_name=agent, workspace=workspace, lock_params=lock_params
                    ),
                ):
                    typer.echo(f"Deleted agent entity '{agent}'.")
                else:
                    typer.echo(f"Agent entity '{agent}' already absent; skipping delete.")

                # 6. Recreate the agent from the new config.
                stage = "recreate"
                _register_agent_from_validated_config(
                    description=description,
                    labels=labels,
                    registration=registration,
                    artifacts=artifacts,
                    workspace=workspace,
                    client=client,
                    lock_params=lock_params,
                )
                typer.echo(f"Recreated agent '{agent}'.")

                # 7. Deploy the recreated agent.
                stage = "deploy"
                resp = _run_sdk(
                    "POST agent API",
                    lambda: _json_from_response(
                        client.create_deployment(workspace=workspace, body=deployment_request, query_params=lock_params)
                    ),
                )
            except (typer.Exit, RedeployLockLost):
                typer.echo(
                    f"Redeploy of agent {agent!r} failed during {stage}. "
                    f"Check whether another redeploy finished before retrying:\n  {recovery_command()}",
                    err=True,
                )
                raise

            if not wait:
                typer.echo(json.dumps(resp, indent=2))
                return

            deployment_name = resp.get("name") if isinstance(resp, dict) else None
            if not deployment_name:
                typer.echo(json.dumps(resp, indent=2))
                typer.echo(
                    "Warning: deployment created but its name was missing from the response; "
                    "skipping --wait. Use `nemo agents deployments list` to find it.",
                    err=True,
                )
                return

            if not _wait_for_deployment(client, workspace, deployment_name, timeout=timeout):
                raise typer.Exit(code=1)

    @app.command(rich_help_panel="Agent Resources")
    def logs(
        typer_ctx: typer.Context,
        name: Optional[str] = typer.Argument(
            None,
            help=(
                "Deployment name to print logs for. If omitted, pass --agent to look up "
                "the most recent deployment for that agent."
            ),
        ),
        agent: Optional[str] = typer.Option(
            None,
            "--agent",
            "-a",
            help=(
                "Resolve the most recent deployment for this agent (by ``created_at``), "
                "including failed ones — handy for post-mortem on a deploy that just died."
            ),
        ),
        follow: bool = typer.Option(
            False, "--follow", "-f", help="Tail the log file and stream new output as it is written."
        ),
        tail: Optional[int] = typer.Option(
            None,
            "--tail",
            "-n",
            help="Print only the last N lines before exiting (or before following). Default: print full log.",
        ),
        path_only: bool = typer.Option(
            False,
            "--path",
            help="Print only the absolute log file path and exit (useful for scripting).",
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Show logs for an agent deployment.

        Reads the log file written by the local in-memory runner backend.
        NAT subprocess deployments write process output there; Fabric-backed
        deployments write validation/preparation entries there. The log file
        location is the same convention the backend uses internally:
        ``nhx_user_data_dir() / 'agents' / 'system' / <deployment-name>.log``
        by default. This command is therefore only meaningful when the CLI runs
        on the same host as the platform — once a remote backend lands, log
        retrieval should move to a server-side endpoint.

        With ``--follow`` (``-f``), this command behaves like ``tail -f`` and
        streams new output until interrupted with Ctrl-C.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        if tail is not None and tail <= 0:
            typer.echo("Error: --tail must be a positive integer.", err=True)
            raise typer.Exit(code=1)

        if not name and not agent:
            typer.echo("Error: provide a deployment name or --agent.", err=True)
            raise typer.Exit(code=1)

        if agent and not name:
            base_url = _resolve_base_url()
            client = _agents_client(base_url, workspace)
            candidates = [
                d
                for d in _run_sdk(
                    "GET agent API",
                    lambda: _list_deployment_maps(client, workspace),
                )
                if d.get("agent") == agent and d.get("status") not in ("deleting",)
            ]
            if not candidates:
                typer.echo(f"Error: no deployment found for agent '{agent}'.", err=True)
                raise typer.Exit(code=1)
            # Pick the most recent by creation time so failed-and-immediately-
            # superseded deployments don't shadow the user's intent.  The
            # API serialises ``created_at`` as an ISO-8601 string; parse it
            # explicitly so the ordering is chronological even if Pydantic's
            # serialiser ever stops emitting zero-padded components.
            candidates.sort(key=_deployment_created_at_key)
            name = candidates[-1]["name"]

        # ``name`` is guaranteed non-None by the checks above; cast() narrows
        # the type without runtime overhead and survives ``python -O``.
        log_path = _agent_log_path_for(workspace, cast(str, name))
        if path_only:
            typer.echo(str(log_path))
            return

        if not log_path.exists():
            typer.echo(
                f"Error: log file does not exist on disk: {log_path}\n"
                "(The deployment may not have been spawned yet, the platform may be "
                "running on a different host, or the file was cleaned up.)",
                err=True,
            )
            raise typer.Exit(code=1)

        _print_log(log_path, tail=tail, follow=follow)

    @app.command(rich_help_panel="Agent Resources")
    def undeploy(
        typer_ctx: typer.Context,
        name: Optional[str] = typer.Argument(None, help="Deployment name to remove."),
        agent: Optional[str] = typer.Option(
            None, "--agent", "--all", "-a", help="Remove all deployments for this agent."
        ),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Stop and remove a deployment (or all deployments for an agent)."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        if name:
            confirm_destructive(f"Undeploy '{name}'?", yes=yes)
            _run_sdk(
                "DELETE agent API",
                lambda: client.delete_deployment(workspace=workspace, name=name).data(),
            )
            typer.echo(f"Deployment '{name}' marked for deletion.")
        elif agent:
            deps = _run_sdk(
                "GET agent API",
                lambda: list(client.list_deployments(workspace=workspace).items()),
            )
            removed = [deployment for deployment in deps if deployment.agent == agent]
            confirm_destructive(f"Undeploy {len(removed)} deployment(s) for agent '{agent}'?", yes=yes)
            for deployment in removed:
                _run_sdk(
                    "DELETE agent API",
                    lambda deployment_name=deployment.name: client.delete_deployment(
                        workspace=workspace,
                        name=deployment_name,
                    ).data(),
                )
            typer.echo(f"Marked {len(removed)} deployment(s) for agent '{agent}' for deletion.")
        else:
            typer.echo("Error: provide a deployment name or --agent.", err=True)
            raise typer.Exit(code=1)

    # deployments sub-group
    deps_app = typer.Typer(name="deployments", help="Manage agent deployments.", no_args_is_help=True)
    app.add_typer(deps_app, rich_help_panel="Agent Resources")

    @deps_app.command(name="list")
    @collect_warnings
    def deployments_list(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List deployments."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_list(
            ctx,
            client,
            "list_deployments",
            {"workspace": workspace},
            default_columns=_DEPLOYMENT_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
            project_display_rows=_project_deployment_display_endpoints,
        )

    @deps_app.command(name="get")
    def deployments_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Deployment name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get a deployment by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_deployment", {"workspace": workspace, "name": name}, output_format)

    @deps_app.command(name="delete")
    def deployments_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Deployment name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete a deployment by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete deployment '{name}'?", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "DELETE agent API",
            lambda: client.delete_deployment(workspace=workspace, name=name).data(),
        )
        typer.echo(f"Deployment '{name}' marked for deletion.")

    @deps_app.command(name="wait")
    def deployments_wait(
        typer_ctx: typer.Context,
        name: Optional[str] = typer.Argument(None, help="Deployment name to wait for."),
        agent: Optional[str] = typer.Option(
            None,
            "--agent",
            "-a",
            help="Wait for the latest active deployment of this agent (alternative to passing a name directly).",
        ),
        timeout: int = typer.Option(300, "--timeout", "-t", help="Maximum seconds to wait."),
        interval: float = typer.Option(2.0, "--interval", help="Poll interval in seconds."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Wait for a deployment to reach 'running' or 'failed' status.

        Polls the deployment until it is running (exit 0) or failed / timed out (exit 1).
        Prints a status line each time the status changes.

        Provide either a deployment name directly or --agent to resolve the
        latest active deployment for that agent automatically.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        if not name and not agent:
            typer.echo("Error: provide a deployment name or --agent.", err=True)
            raise typer.Exit(code=1)

        if agent and not name:
            client = _agents_client(base_url, workspace)
            active = [
                d
                for d in _run_sdk(
                    "GET agent API",
                    lambda: _list_deployment_maps(client, workspace),
                )
                if d.get("agent") == agent and d.get("status") not in ("failed", "deleting")
            ]
            if not active:
                typer.echo(f"Error: no active deployment found for agent '{agent}'.", err=True)
                raise typer.Exit(code=1)
            active.sort(key=_deployment_created_at_key)
            name = active[-1]["name"]

        assert name  # guaranteed by the checks above
        client = _agents_client(base_url, workspace)
        success = _wait_for_deployment(client, workspace, name, timeout=timeout, interval=interval)
        raise typer.Exit(code=0 if success else 1)


# ---------------------------------------------------------------------------
# Environment / EnvironmentSpec / ComputeSpec commands
# ---------------------------------------------------------------------------


def _spec_body_from_inputs(
    *,
    name: str,
    spec_file: Optional[Path],
    spec_json: Optional[str],
) -> dict:
    """Build a create-request body from a ``--spec-file`` or ``--spec`` input.

    Exactly one of *spec_file* / *spec_json* may be given. The resulting mapping
    is merged under ``{"name": name, ...}`` (the caller's ``name`` wins). Returns
    just ``{"name": name}`` when neither is provided (an empty inline spec).
    """
    if spec_file is not None and spec_json is not None:
        typer.echo("Error: pass only one of --spec-file or --spec.", err=True)
        raise typer.Exit(code=2)

    body: dict = {}
    if spec_file is not None:
        try:
            loaded = _load_yaml(spec_file)  # YAML is a superset of JSON
        except (OSError, yaml.YAMLError) as exc:
            typer.echo(f"Error: could not read spec file {spec_file}: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        if not isinstance(loaded, dict):
            typer.echo(f"Error: spec file {spec_file} must contain a mapping.", err=True)
            raise typer.Exit(code=2)
        body = loaded
    elif spec_json is not None:
        try:
            loaded = json.loads(spec_json)
        except json.JSONDecodeError as exc:
            typer.echo(f"Error: --spec is not valid JSON: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        if not isinstance(loaded, dict):
            typer.echo("Error: --spec must be a JSON object.", err=True)
            raise typer.Exit(code=2)
        body = loaded

    return {**body, "name": name}


def _register_post_run_action_commands(app: typer.Typer) -> None:
    """Register the ``post-run-actions`` sub-group.

    Lists the kinds the *platform* has installed, which is what ``agents.execute``
    validates ``post_run_action.kind`` against; the CLI's own plugins are not
    consulted.
    """
    actions_app = typer.Typer(
        name="post-run-actions",
        help="Discover the post-run actions an execute-agent job can run after the agent.",
        no_args_is_help=True,
    )
    app.add_typer(actions_app, rich_help_panel="Agent Resources")

    @actions_app.command(name="list")
    @collect_warnings
    def post_run_action_list(
        ctx: typer.Context,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
    ) -> None:
        """List the post-run actions installed on the platform.

        Set one on `nemo agents execute` with `--post-run-action.kind`.
        """
        resolved_output_format = resolve_output_format(ctx, output_format)
        check_output_columns_with_format(columns, resolved_output_format)
        if resolved_output_format == "code":
            handle_code_generation(AgentsClient, "list_post_run_actions", {}, resolved_output_format, cli_state(ctx))
            return
        client = _agents_client(_resolve_base_url(), "")
        actions = _run_sdk("GET agent API", lambda: client.list_post_run_actions().data())
        format_output(
            [action.model_dump(mode="json") for action in actions],
            is_list=True,
            output_format=resolved_output_format,
            output_columns=columns
            if columns is not None and columns.strip() != "default"
            else _POST_RUN_ACTION_LIST_COLUMNS,
            no_truncate=_resolve_no_truncate(ctx, no_truncate),
            timestamp_format=_resolve_timestamp_format(ctx),
        )


#: The agents job type whose jobs record the agent they ran, in ``spec.agent_ref``.
_EXECUTE_JOB_TYPE = "execute"


def _register_plugin_managed_agent_commands(app: typer.Typer) -> None:
    """Register ``types`` and ``create``, for agents of plugin-managed agent types."""

    @app.command(name="types", rich_help_panel="Agent Resources")
    @collect_warnings
    def list_types(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
    ) -> None:
        """List the plugin-managed agent types installed on the platform.

        Each row shows the context a run takes (optional keys in brackets) and
        this workspace's agent of the type, if it has one. Create one with
        `nemo agents create <type>`, then run it with `nemo agents execute --agent <name>`.
        """
        workspace = resolve_cli_workspace(ctx, workspace)
        resolved_output_format = resolve_output_format(ctx, output_format)
        check_output_columns_with_format(columns, resolved_output_format)
        if resolved_output_format == "code":
            handle_code_generation(
                AgentsClient,
                "list_plugin_managed_agent_types",
                {"workspace": workspace},
                resolved_output_format,
                cli_state(ctx),
            )
            return
        client = _agents_client(_resolve_base_url(), workspace)
        types = _run_sdk("GET agent API", lambda: client.list_plugin_managed_agent_types(workspace=workspace).data())
        rows = [type_info.model_dump(mode="json") for type_info in types]
        if resolved_output_format in ("table", "markdown", "csv"):
            # A readable summary of each type's context, for the formats that show columns.
            rows = [{**row, "run_arguments": _run_arguments(type_info)} for row, type_info in zip(rows, types)]
        format_output(
            rows,
            is_list=True,
            output_format=resolved_output_format,
            output_columns=columns
            if columns is not None and columns.strip() != "default"
            else _PLUGIN_MANAGED_AGENT_TYPE_COLUMNS,
            no_truncate=_resolve_no_truncate(ctx, no_truncate),
            timestamp_format=_resolve_timestamp_format(ctx),
        )

    @app.command(name="create", rich_help_panel="Agent Resources")
    def create(
        typer_ctx: typer.Context,
        agent_type: str = typer.Argument(
            ...,
            metavar="TYPE",
            help="Plugin-managed agent type ID. List the installed types with `nemo agents types`.",
        ),
        name: str | None = typer.Option(None, "--name", "-n", help="Agent name. Defaults to the type's default name."),
        description: str = typer.Option("", "--description"),
        label: list[str] = typer.Option(
            [],
            "--label",
            "-l",
            help="Agent label as KEY=VALUE, e.g. team=search. Repeatable.",
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create this workspace's agent of a plugin-managed agent type.

        The type supplies the agent's config, so there is nothing to write: a
        workspace holds at most one agent of each type, and it stays current as
        the plugin is upgraded.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        if name is None:
            types = _run_sdk(
                "GET agent API", lambda: client.list_plugin_managed_agent_types(workspace=workspace).data()
            )
            type_info = next((info for info in types if info.type == agent_type), None)
            if type_info is None:
                installed = ", ".join(info.type for info in types) or "none"
                typer.echo(
                    f"Error: unknown plugin-managed agent type {agent_type!r}. Installed types: {installed}.",
                    err=True,
                )
                raise typer.Exit(code=1)
            name = type_info.default_name
        try:
            fields: dict[str, Any] = {"name": name}
            if description:
                fields["description"] = description
            if labels := _parse_labels(label):
                fields["labels"] = labels
            body = RegisterAgentRequest(**fields, plugin_managed_agent=PluginManagedAgentSpec(type=agent_type))
        except ValidationError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(client.register_agent(workspace=workspace, body=body)),
        )
        typer.echo(json.dumps(resp, indent=2))


def _run_arguments(type_info: PluginManagedAgentTypeInfo) -> str:
    """Summarize a type's context: its keys, with optional ones in brackets."""
    properties = type_info.context_schema.get("properties")
    if not isinstance(properties, dict):
        return ""
    required = set(type_info.context_schema.get("required") or [])
    return ", ".join(key if key in required else f"[{key}]" for key in properties)


def _register_job_commands(app: typer.Typer) -> None:
    """Register ``list-jobs``, replacing the generated one to add ``--agent``."""

    @app.command(name=LIST_JOBS_COMMAND, rich_help_panel="Jobs")
    @collect_warnings
    @handle_errors
    def list_jobs(
        ctx: typer.Context,
        job_type: Annotated[
            list[str] | None,
            typer.Option(
                "--type",
                "-t",
                metavar="TYPE",
                help="Only list jobs of this type, e.g. evaluate, execute or package-agent. Repeat for several. "
                "Default: all.",
            ),
        ] = None,
        agent: Annotated[
            list[str] | None,
            typer.Option(
                "--agent",
                "-a",
                metavar="AGENT",
                help="Only list runs of this agent: NAME in the listing workspace, or WORKSPACE/NAME. Repeat for "
                "several. Lists execute jobs, the only jobs that record their agent. With --workspace -, "
                "use WORKSPACE/NAME.",
            ),
        ] = None,
        workspace: WorkspaceOption = None,
        filter_json: JobFilterOption = None,
        filter_name: JobFilterNameOption = None,
        filter_project: JobFilterProjectOption = None,
        filter_status: JobFilterStatusOption = None,
        sort: JobSortOption = None,
        page: PageOption = None,
        page_size: PageSizeOption = None,
        all_pages: AllPagesOption = False,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
    ) -> None:
        """List agent jobs (evaluations, executions, packaging), newest first.

        `--agent` lists an agent's runs: `nemo agents list-jobs --agent calc`.
        """
        collections = select_job_types(resolve_job_types(["agents"]), job_type)
        agent_filter: dict[str, object] | None = None
        if agent:
            if any(collection.name != _EXECUTE_JOB_TYPE for collection in collections) and job_type:
                raise click.BadParameter(
                    f"only {_EXECUTE_JOB_TYPE} jobs record their agent; use --type {_EXECUTE_JOB_TYPE} or drop --type.",
                    param_hint="'--agent'",
                )
            collections = [c for c in collections if c.name == _EXECUTE_JOB_TYPE]
            try:
                agent_filter = agent_refs_filter(agent, workspace=resolve_cli_workspace(ctx, workspace))
            except ValueError as exc:
                raise click.BadParameter(str(exc), param_hint="'--agent'") from exc
        run_list_jobs(
            ctx,
            collections,
            workspace=workspace,
            query_filter=build_job_filter(
                filter_json, name=filter_name, project=filter_project, status=filter_status, extra=agent_filter
            ),
            sort=sort,
            page=page,
            page_size=page_size,
            all_pages=all_pages,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
        )


def _register_environment_commands(app: typer.Typer) -> None:
    """Register ``environment-specs``, ``environments``, and ``compute-specs`` sub-groups.

    These are the request/fulfill entities an AgentDeployment or ``agents.execute``
    job references via its ``environment`` field: an EnvironmentSpec fulfills the
    dependencies an Agent declares (endpoints, plaintext env, secret refs); a
    ComputeSpec supplies k8s-style resources; an AgentEnvironment composes the two.
    Bodies are the ``*Inline`` shapes (see ``entities.py``); create takes a
    ``--spec-file`` (JSON/YAML) or an inline ``--spec`` JSON string.
    """
    _PANEL = "Agent Resources"

    # -- environment-specs ---------------------------------------------------
    espec_app = typer.Typer(name="environment-specs", help="Manage agent environment specs.", no_args_is_help=True)
    app.add_typer(espec_app, rich_help_panel=_PANEL)

    @espec_app.command(name="create")
    def environment_spec_create(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Unique environment-spec name."),
        spec_file: Optional[Path] = typer.Option(
            None, "--spec-file", "-f", help="Path to a JSON/YAML EnvironmentSpec body (without 'name')."
        ),
        spec: Optional[str] = typer.Option(None, "--spec", help="Inline EnvironmentSpec body as a JSON object string."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create an environment spec from a file or inline JSON."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        body = _spec_body_from_inputs(name=name, spec_file=spec_file, spec_json=spec)
        client = _agents_client(base_url, workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(
                client.create_environment_spec(
                    workspace=workspace,
                    body=CreateEnvironmentSpecRequest.model_validate(body),
                )
            ),
        )
        typer.echo(json.dumps(resp, indent=2))

    @espec_app.command(name="list")
    @collect_warnings
    def environment_spec_list(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List environment specs."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_list(
            ctx,
            client,
            "list_environment_specs",
            {"workspace": workspace},
            default_columns=_ENVIRONMENT_SPEC_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @espec_app.command(name="get")
    def environment_spec_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Environment-spec name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get an environment spec by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_environment_spec", {"workspace": workspace, "name": name}, output_format)

    @espec_app.command(name="delete")
    def environment_spec_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Environment-spec name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete an environment spec by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete environment-spec '{name}'?", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "DELETE agent API",
            lambda: client.delete_environment_spec(workspace=workspace, name=name).data(),
        )
        typer.echo(f"Environment-spec '{name}' deleted.")

    # -- environments --------------------------------------------------------
    env_app = typer.Typer(name="environments", help="Manage agent environments.", no_args_is_help=True)
    app.add_typer(env_app, rich_help_panel=_PANEL)

    @env_app.command(name="create")
    def environment_create(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Unique environment name."),
        environment_spec: Optional[str] = typer.Option(
            None, "--environment-spec", help="'workspace/name' ref to a stored AgentEnvironmentSpec."
        ),
        compute_spec: Optional[str] = typer.Option(
            None, "--compute-spec", help="'workspace/name' ref to a stored AgentComputeSpec."
        ),
        spec_file: Optional[Path] = typer.Option(
            None, "--spec-file", "-f", help="Path to a JSON/YAML AgentEnvironment body (without 'name')."
        ),
        spec: Optional[str] = typer.Option(
            None, "--spec", help="Inline AgentEnvironment body as a JSON object string."
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create an AgentEnvironment.

        Use --environment-spec / --compute-spec for the common ref case, or
        --spec-file / --spec for a fully inline body. The ref flags override the
        matching keys from a file/inline body.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        body = _spec_body_from_inputs(name=name, spec_file=spec_file, spec_json=spec)
        if environment_spec is not None:
            body["environment_spec"] = environment_spec
        if compute_spec is not None:
            body["compute_spec"] = compute_spec
        client = _agents_client(base_url, workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(
                client.create_environment(
                    workspace=workspace,
                    body=CreateEnvironmentRequest.model_validate(body),
                )
            ),
        )
        typer.echo(json.dumps(resp, indent=2))

    @env_app.command(name="list")
    @collect_warnings
    def environment_list(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List environments."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_list(
            ctx,
            client,
            "list_environments",
            {"workspace": workspace},
            default_columns=_ENVIRONMENT_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @env_app.command(name="get")
    def environment_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Environment name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get an environment by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_environment", {"workspace": workspace, "name": name}, output_format)

    @env_app.command(name="delete")
    def environment_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Environment name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete an environment by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete environment '{name}'?", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "DELETE agent API",
            lambda: client.delete_environment(workspace=workspace, name=name).data(),
        )
        typer.echo(f"Environment '{name}' deleted.")

    # -- compute-specs -------------------------------------------------------
    cspec_app = typer.Typer(name="compute-specs", help="Manage agent compute specs.", no_args_is_help=True)
    app.add_typer(cspec_app, rich_help_panel=_PANEL)

    @cspec_app.command(name="create")
    def compute_spec_create(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Unique compute-spec name."),
        spec_file: Optional[Path] = typer.Option(
            None, "--spec-file", "-f", help="Path to a JSON/YAML ComputeSpec body (without 'name')."
        ),
        spec: Optional[str] = typer.Option(None, "--spec", help="Inline ComputeSpec body as a JSON object string."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create a compute spec from a file or inline JSON."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        body = _spec_body_from_inputs(name=name, spec_file=spec_file, spec_json=spec)
        client = _agents_client(base_url, workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(
                client.create_compute_spec(
                    workspace=workspace,
                    body=CreateComputeSpecRequest.model_validate(body),
                )
            ),
        )
        typer.echo(json.dumps(resp, indent=2))

    @cspec_app.command(name="list")
    @collect_warnings
    def compute_spec_list(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List compute specs."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_list(
            ctx,
            client,
            "list_compute_specs",
            {"workspace": workspace},
            default_columns=_COMPUTE_SPEC_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @cspec_app.command(name="get")
    def compute_spec_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Compute-spec name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get a compute spec by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_compute_spec", {"workspace": workspace, "name": name}, output_format)

    @cspec_app.command(name="delete")
    def compute_spec_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Compute-spec name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete a compute spec by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete compute-spec '{name}'?", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "DELETE agent API",
            lambda: client.delete_compute_spec(workspace=workspace, name=name).data(),
        )
        typer.echo(f"Compute-spec '{name}' deleted.")


def _register_skill_commands(app: typer.Typer) -> None:
    """Register the ``skills`` sub-group.

    A Skill names where an agent skill's files live: a folder of a FileSet that holds a ``SKILL.md``.
    A run that names the skill copies the files from there when it is submitted.
    """
    skill_app = typer.Typer(name="skills", help="Manage agent skills.", no_args_is_help=True)
    app.add_typer(skill_app, rich_help_panel="Agent Resources")

    @skill_app.command(name="create")
    def skill_create(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Unique skill name. It is the folder an agent finds the skill under."),
        fileset: str = typer.Option(
            ..., "--fileset", help="FileSet that holds the skill, as 'workspace/name', or 'name' in the workspace."
        ),
        path: Optional[str] = typer.Option(
            None, "--path", help="Folder of the FileSet that holds the skill's SKILL.md. Default: the whole FileSet."
        ),
        description: str = typer.Option("", "--description", help="Human-readable description of the skill."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create a skill that points at a folder of a FileSet.

        The files need not exist yet: a run that names the skill checks them when it is submitted. Upload them
        with, for example, `nemo files upload ./code-review/ review-skills`.
        """
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        body = {"name": name, "description": description, "source": {"fileset": fileset, "path": path}}
        client = _agents_client(base_url, workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(
                client.create_skill(workspace=workspace, body=CreateSkillRequest.model_validate(body))
            ),
        )
        typer.echo(json.dumps(resp, indent=2))

    @skill_app.command(name="list")
    @collect_warnings
    def skill_list(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List skills."""
        workspace = resolve_cli_workspace(ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_list(
            ctx,
            client,
            "list_skills",
            {"workspace": workspace},
            default_columns=_SKILL_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @skill_app.command(name="get")
    def skill_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Skill name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get a skill by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        client = _agents_client(base_url, workspace)
        _print_entity(typer_ctx, client, "get_skill", {"workspace": workspace, "name": name}, output_format)

    @skill_app.command(name="delete")
    def skill_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Skill name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete a skill by name. The files its source names are left as they are."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        base_url = _resolve_base_url()
        confirm_destructive(f"Delete skill '{name}'?", yes=yes)
        client = _agents_client(base_url, workspace)
        _run_sdk(
            "DELETE agent API",
            lambda: client.delete_skill(workspace=workspace, name=name).data(),
        )
        typer.echo(f"Skill '{name}' deleted.")


def _register_schedule_commands(app: typer.Typer) -> None:
    """Register the ``schedules`` sub-group."""
    schedule_app = typer.Typer(name="schedules", help="Run agents on a schedule.", no_args_is_help=True)
    app.add_typer(schedule_app, rich_help_panel="Agent Resources")

    @schedule_app.command(name="create")
    def schedule_create(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Unique schedule name. Each run's job is named after it."),
        agent: str = typer.Option(..., "--agent", help="Agent to run, as 'workspace/name' or 'name'."),
        cron: str = typer.Option(
            ..., "--cron", help="Five-field cron expression in UTC, such as '0 9 * * 1-5', or an alias such as @daily."
        ),
        agent_input: Optional[str] = typer.Option(
            None, "--input", help="Prompt for each run. Default: the agent's default_input."
        ),
        environment: Optional[str] = typer.Option(None, "--environment", help="AgentEnvironment each run uses."),
        image: str = typer.Option("", "--image", help="Container image for each run. Default: the platform's."),
        action_kind: Optional[str] = typer.Option(
            None, "--post-run-action.kind", help="Action each run performs after the agent succeeds."
        ),
        action_config: Optional[str] = typer.Option(
            None, "--post-run-action.config", help="JSON configuration for the post-run action."
        ),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Create a schedule that runs an agent as you.

        Each run is an `agents.execute` job. Example:

            nemo agents schedules create daily-report --agent reporter --cron "0 9 * * *" --input "Summarize yesterday."
        """
        if action_config is not None and action_kind is None:
            raise typer.BadParameter("--post-run-action.config needs --post-run-action.kind.")
        body: dict[str, Any] = {
            "name": name,
            "agent": agent,
            "cron": cron,
            "input": agent_input,
            "environment": environment,
            "image": image,
        }
        try:
            if action_kind is not None:
                body["post_run_action"] = {"kind": action_kind, "config": json.loads(action_config or "{}")}
            request = CreateScheduleRequest.model_validate(body)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(client.create_schedule(workspace=workspace, body=request)),
        )
        typer.echo(json.dumps(resp, indent=2))

    @schedule_app.command(name="list")
    @collect_warnings
    def schedule_list(
        ctx: typer.Context,
        agent: Annotated[
            list[str] | None,
            typer.Option(
                "--agent",
                "-a",
                metavar="AGENT",
                help="Only list schedules that run this agent: NAME in the listing workspace, or WORKSPACE/NAME. "
                "Repeat for several. With --workspace -, use WORKSPACE/NAME.",
            ),
        ] = None,
        workspace: WorkspaceOption = None,
        filter_json: Annotated[
            str | None,
            typer.Option(
                "--filter",
                metavar="FILTER_JSON",
                help="Filter by name, agent, paused, created_at, next_run_at or last_run_at, as a JSON object (e.g. "
                '\'{"name": {"$like": "report"}}\') or a filter expression. '
                "--agent and the field options below are merged into a JSON filter and take precedence.",
                rich_help_panel="Filter Options",
            ),
        ] = None,
        filter_name: JobFilterNameOption = None,
        filter_status: Annotated[
            Literal["active", "paused"] | None,
            typer.Option(
                "--filter.status", help="Only active or only paused schedules.", rich_help_panel="Filter Options"
            ),
        ] = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
        columns: OutputColumnsOption = None,
        all_pages: AllPagesOption = False,
    ) -> None:
        """List schedules, with each one's next run and latest job.

        Example:

            nemo agents schedules list --agent reporter --filter.status active
        """
        workspace = resolve_cli_workspace(ctx, workspace)
        extra: dict[str, object] = {}
        if agent:
            try:
                extra["agent"] = {"$in": qualify_agent_refs(agent, workspace=workspace)}
            except ValueError as exc:
                raise click.BadParameter(str(exc), param_hint="'--agent'") from exc
        if filter_status:
            extra["paused"] = filter_status == "paused"
        query_params: ListSchedulesQueryParams = {}
        if query_filter := build_job_filter(filter_json, name=filter_name, extra=extra):
            query_params["filter"] = query_filter
        client = _agents_client(_resolve_base_url(), workspace)
        _print_list(
            ctx,
            client,
            "list_schedules",
            {"workspace": workspace, "query_params": query_params},
            default_columns=_SCHEDULE_LIST_COLUMNS,
            output_format=output_format,
            no_truncate=no_truncate,
            columns=columns,
            all_pages=all_pages,
        )

    @schedule_app.command(name="get")
    def schedule_get(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Schedule name."),
        workspace: WorkspaceOption = None,
        output_format: EntityOutputFormatOption = None,
    ) -> None:
        """Get a schedule by name."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        _print_entity(typer_ctx, client, "get_schedule", {"workspace": workspace, "name": name}, output_format)

    @schedule_app.command(name="delete")
    def schedule_delete(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Schedule name."),
        workspace: WorkspaceOption = None,
        yes: YesOption = False,
    ) -> None:
        """Delete a schedule by name. Jobs it already submitted are left as they are."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        confirm_destructive(f"Delete schedule '{name}'?", yes=yes)
        client = _agents_client(_resolve_base_url(), workspace)
        _run_sdk("DELETE agent API", lambda: client.delete_schedule(workspace=workspace, name=name).data())
        typer.echo(f"Schedule '{name}' deleted.")

    @schedule_app.command(name="run")
    def schedule_run(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Schedule name."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Run a schedule's agent now, as you. Its next scheduled run stays as it is."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        resp = _run_sdk(
            "POST agent API",
            lambda: _json_from_response(client.run_schedule(workspace=workspace, name=name)),
        )
        typer.echo(json.dumps(resp, indent=2))

    @schedule_app.command(name="pause")
    def schedule_pause(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Schedule name."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Pause a schedule's runs until you resume it. Jobs it already submitted are left as they are."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        _run_sdk("POST agent API", lambda: client.pause_schedule(workspace=workspace, name=name).data())
        typer.echo(f"Schedule '{name}' paused.")

    @schedule_app.command(name="resume")
    def schedule_resume(
        typer_ctx: typer.Context,
        name: str = typer.Argument(..., help="Schedule name."),
        workspace: WorkspaceOption = None,
    ) -> None:
        """Resume a paused schedule from its next due time. Runs missed while it was paused are skipped."""
        workspace = resolve_cli_workspace(typer_ctx, workspace)
        client = _agents_client(_resolve_base_url(), workspace)
        schedule = _run_sdk("POST agent API", lambda: client.resume_schedule(workspace=workspace, name=name).data())
        typer.echo(f"Schedule '{name}' is active. Next run: {schedule.next_run_at:%Y-%m-%d %H:%M} UTC.")


# ---------------------------------------------------------------------------
# Deployment wait helper
# ---------------------------------------------------------------------------

_TERMINAL_STATUSES = {"running", "failed"}
_TABULAR_LIST_FORMATS = frozenset({"table", "markdown", "csv"})
_HTTP_ENDPOINT_PROTOCOLS = frozenset({"http", "https"})


def _deployment_address(dep: dict[str, Any]) -> str:
    """Address shown for a deployment: scalar endpoint, else a projected URL.

    Container modes leave ``endpoint`` empty and store the routable address in
    ``endpoints``. Prefer the first HTTP(S) URL, then any URL, so displayed
    output matches the address invoke would use.
    """
    endpoint = dep.get("endpoint")
    if isinstance(endpoint, str) and endpoint:
        return endpoint
    fallback = ""
    for ep in dep.get("endpoints") or []:
        if not isinstance(ep, dict):
            continue
        url = ep.get("url")
        if not isinstance(url, str) or not url:
            continue
        if ep.get("protocol") in _HTTP_ENDPOINT_PROTOCOLS:
            return url
        if not fallback:
            fallback = url
    return fallback


def _project_deployment_display_endpoints(response: Any) -> None:
    """Copy a display URL onto in-memory list rows. Does not persist the entity."""
    items = response.get("data") if isinstance(response, dict) else getattr(response, "data", None)
    if not isinstance(items, list):
        return
    for item in items:
        if isinstance(item, dict):
            address = _deployment_address(item)
            if address:
                item["endpoint"] = address
        elif isinstance(item, BaseModel):
            address = _deployment_address(item.model_dump(mode="json"))
            if address:
                item.endpoint = address


def _failed_deployment_hint(agents_command: list[str], workspace: str, name: str) -> str:
    command = shlex.join([*agents_command, "undeploy", name, "--workspace", workspace])
    return f"Deployment {name!r} has failed. Run `{command}` before retrying redeploy."


@contextmanager
def _redeploy_lock(
    client: AgentsClient, workspace: str, agent: str, *, supported: bool
) -> Generator[RedeployLockQueryParams | None, None, None]:
    """Release the lease before Click closes the command context so cleanup errors can propagate."""
    if not supported:
        typer.echo(
            "Warning: this server cannot prevent concurrent redeploys. Run one redeploy per agent at a time.",
            err=True,
        )
        yield None
        return

    lock_id = str(uuid4())
    started = lease_timestamp()
    _run_sdk(
        "Acquire redeploy lock",
        lambda: client.acquire_redeploy_lock(workspace=workspace, name=agent, lock_id=lock_id).data(),
    )
    lease = RedeployLease(client, workspace, agent, lock_id, started)

    def stop_and_release() -> None:
        lease.stop()
        _run_sdk(
            "Release redeploy lock",
            lambda: client.release_redeploy_lock(workspace=workspace, name=agent, lock_id=lock_id).data(),
        )

    try:
        yield {"redeploy_lock_id": lock_id}
        lease.check()
    except BaseException:
        # A failed release must not replace the error that stopped the command.
        with suppress(Exception):
            stop_and_release()
        raise
    else:
        stop_and_release()


async def _wait_for_deployment_deletion(
    client: AsyncAgentsClient, workspace: str, name: str, *, timeout: int, agents_command: list[str]
) -> None:
    """Wait at most timeout seconds for the controller to release the name."""
    typer.echo(f"Waiting for deployment '{name}' to be deleted...")
    deadline = monotonic() + timeout
    try:
        async with asyncio.timeout(timeout):
            while (remaining := deadline - monotonic()) > 0:
                poll = client.with_options(timeout=remaining, retry=RetryPolicy(max_retries=0))
                try:
                    deployment = (await poll.get_deployment(workspace=workspace, name=name)).data()
                except PluginNotFoundError:
                    if monotonic() < deadline:
                        return
                    break
                if deployment.status == "failed":
                    typer.echo(_failed_deployment_hint(agents_command, workspace, name), err=True)
                    raise typer.Exit(code=1)
                await asyncio.sleep(2)
    except TimeoutError:
        pass
    except NemoTransportError as exc:
        if not isinstance(exc.error, httpx.TimeoutException):
            raise
    typer.echo(f"Timed out waiting for deployment {name!r} to be deleted.", err=True)
    raise typer.Exit(code=1)


def _wait_for_deployment(
    client: AgentsClient,
    workspace: str,
    name: str,
    *,
    timeout: int = 300,
    interval: float = 2.0,
) -> bool:
    """Poll a deployment until it reaches a terminal status.

    Args:
        base_url: Platform base URL.
        workspace: Workspace the deployment belongs to.
        name: Deployment name.
        timeout: Maximum seconds to wait before giving up.
        interval: Seconds between polls.

    Returns:
        ``True`` if the deployment reached ``running``, ``False`` if it
        reached ``failed`` or the timeout expired.
    """
    start = monotonic()
    last_status = ""

    typer.echo(f"Waiting for deployment '{name}' (timeout={timeout}s)...")

    while monotonic() - start < timeout:
        dep = _run_sdk(
            "GET agent API",
            lambda: _json_from_response(client.get_deployment(workspace=workspace, name=name)),
        )
        status = dep.get("status", "")
        elapsed = int(monotonic() - start)

        if status != last_status:
            line = f"  [{elapsed:>4}s] status: {status}"
            if status == "failed" and dep.get("error"):
                line += f" — {dep['error']}"
            typer.echo(line)
            last_status = status

        if status == "running":
            typer.echo(f"Deployment '{name}' is running at {_deployment_address(dep) or '?'}")
            return True

        if status == "failed":
            typer.echo(f"Deployment '{name}' failed.", err=True)
            return False

        sleep(interval)

    elapsed = int(monotonic() - start)
    typer.echo(f"Timeout after {elapsed}s. Last status: {last_status}", err=True)
    return False


# ---------------------------------------------------------------------------
# Log printing / tailing helper
# ---------------------------------------------------------------------------


def _agent_log_path_for(workspace: str, deployment_name: str) -> Path:
    """Return the absolute log-file path the runner backend uses for a deployment.

    Imports the convention from the runner module so the CLI and the running
    platform agree on layout without round-tripping a host-bound path
    through the public API surface.  Correct only for the in-memory backend
    on the same host as the CLI invoker.

    The path is workspace-namespaced (``<system_dir>/<workspace>/<name>.log``)
    so two workspaces with same-named deployments don't share a file.
    """
    from nemo_agents_plugin.runner.in_memory import log_path_for_deployment

    return log_path_for_deployment(workspace, deployment_name)


def _deployment_created_at_key(dep: dict[str, Any]) -> datetime:
    """Sort key for deployments — parses the API's ISO-8601 ``created_at``.

    Falls back to ``datetime.min`` when the field is missing or unparseable
    so a malformed entry sorts to the start (and the most recent valid
    deployment wins ``[-1]``).  ``datetime.fromisoformat`` accepts the
    Pydantic default serialisation (``2026-05-18T17:36:26.639200``).
    """
    raw = dep.get("created_at")
    if not isinstance(raw, str):
        return datetime.min
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return datetime.min


def _print_log(log_path: Path, *, tail: Optional[int] = None, follow: bool = False) -> None:
    """Print *log_path* to stdout, optionally tailing the last N lines or following.

    Implemented in pure Python (rather than shelling out to ``tail``) so the
    behaviour is identical on every host the platform may run on.  In
    ``follow`` mode the same file handle is reused across the read and the
    poll loop, so lines written between the two would not be lost.  The
    poll interval is 0.5s — plenty responsive for log review.
    """
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            if tail is not None and tail > 0:
                # Read whole file and emit only the trailing N lines.  Files
                # are typically small (single-process subprocess logs); a
                # streaming "real tail" would be premature optimisation.
                lines = fh.readlines()
                for line in lines[-tail:]:
                    typer.echo(line, nl=False)
            else:
                for line in fh:
                    typer.echo(line, nl=False)

            if not follow:
                return

            # Continue from EOF on the same handle so writes between the
            # initial read and the poll loop aren't dropped.
            fh.seek(0, os.SEEK_END)
            try:
                while True:
                    chunk = fh.read()
                    if chunk:
                        typer.echo(chunk, nl=False)
                    else:
                        sleep(0.5)
            except KeyboardInterrupt:
                return
    except BrokenPipeError:
        # Consumer (e.g. ``| head -20``) closed the pipe early.  Exit
        # quietly instead of raising a traceback at the user.
        return


# ---------------------------------------------------------------------------
# Local execution helpers
# ---------------------------------------------------------------------------


def _local_invoke(
    agent_config: Path,
    input: Optional[str],
    input_file: Optional[Path],
    workspace: str = _DEFAULT_WORKSPACE,
    base_url: str = _DEFAULT_BASE_URL,
    config_format: str | None = None,
) -> None:
    """Invoke a local agent config once and print the result.

    NAT workflow configs delegate to ``nat run``. Platform-owned
    ``nemo-agents-spec-v1`` configs translate to an in-memory ``FabricConfig``
    and use Fabric's one-shot runtime lifecycle.
    """
    from nemo_agents_plugin.utils import temp_injected_config

    if input_file:
        queries = json.loads(input_file.read_text(encoding="utf-8"))
        if not isinstance(queries, list):
            queries = [queries]
    elif input:
        queries = [input]
    else:
        typer.echo("Error: provide --input or --input-file.", err=True)
        raise typer.Exit(code=1)

    config_dict, config_format = _load_agent_config(agent_config, config_format)
    if config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
        _local_fabric_invoke(config_dict, queries, base_dir=agent_config.parent)
        return

    with temp_injected_config(agent_config, workspace, base_url=base_url) as injected_path:
        for query in queries:
            cmd = ["nat", "run", "--config_file", injected_path.name, "--input", query]
            try:
                run_command(cmd, check=True, cwd=injected_path.parent)
            except subprocess.CalledProcessError as exc:
                typer.echo(f"Error: nat run exited with code {exc.returncode}.", err=True)
                raise typer.Exit(code=exc.returncode)
            except FileNotFoundError:
                typer.echo("Error: 'nat' command not found.  Install nvidia-nat-core.", err=True)
                raise typer.Exit(code=1)


def _local_fabric_invoke(config: dict[str, Any], inputs: list[Any], *, base_dir: Path) -> None:
    """Invoke a Platform-owned agent config through Fabric and print results."""
    from nemo_agents_plugin.agent_config import AgentConfig
    from nemo_agents_plugin.fabric.invocation import invoke_agent_config_once
    from nemo_agents_plugin.fabric.runtime import FabricRuntimeExecutionError
    from nemo_agents_plugin.fabric.translator import FabricTranslationError

    try:
        agent_config = AgentConfig.model_validate(config)
        results = asyncio.run(invoke_agent_config_once(agent_config, inputs, base_dir=base_dir))
    except ModuleNotFoundError as error:
        typer.echo(f"Error: {missing_dependency_message(error)}", err=True)
        raise typer.Exit(code=1) from error
    except FabricRuntimeExecutionError as error:
        if error.missing_module is not None:
            typer.echo(f"Error: {missing_dependency_message(error)}", err=True)
        else:
            typer.echo(f"Error: Fabric invocation failed: {error}", err=True)
        raise typer.Exit(code=1) from error
    except (FabricTranslationError, ValidationError) as error:
        typer.echo(f"Error: Fabric invocation failed: {error}", err=True)
        raise typer.Exit(code=1) from error

    failed = False
    for result in results:
        typer.echo(json.dumps(asdict(result), indent=2))
        if result.status != "succeeded":
            failed = True
    if failed:
        raise typer.Exit(code=1)


def _platform_invoke(
    base_url: str,
    workspace: str,
    agent: Optional[str],
    deployment: Optional[str],
    input: Optional[str],
    input_file: Optional[Path],
    *,
    timeout: float = 300,
    no_progress: bool = False,
) -> None:
    """Invoke an agent through the platform gateway."""
    if input_file:
        queries = json.loads(input_file.read_text(encoding="utf-8"))
        if not isinstance(queries, list):
            queries = [queries]
    elif input:
        queries = [input]
    else:
        typer.echo("Error: provide --input or --input-file.", err=True)
        raise typer.Exit(code=1)

    if agent:
        path = f"/apis/agents/v2/workspaces/{workspace}/agents/{agent}/-/v1/chat/completions"
    else:
        path = f"/apis/agents/v2/workspaces/{workspace}/deployments/{deployment}/-/v1/chat/completions"

    url = base_url.rstrip("/") + path
    target_label = agent or deployment
    for query in queries:
        payload = {"messages": [{"role": "user", "content": query}], "stream": False}
        try:
            with request_progress(f"Waiting for agent '{target_label}'...", disabled=no_progress):
                with shared_cli_client_context(NemoClient) as platform:
                    resp = platform.http_client.post(
                        url,
                        json=payload,
                        headers=platform.request_headers(url=url),
                        timeout=timeout,
                    )
                    resp.raise_for_status()
                    body = resp.json()
                typer.echo(json.dumps(body, indent=2))
        except httpx.TimeoutException as exc:
            typer.echo(
                f"Error: invoke agent timed out after {timeout:.0f}s. "
                "Use --timeout to increase or set NEMO_AGENTS_INVOKE_TIMEOUT.",
                err=True,
            )
            raise typer.Exit(code=1) from exc
        except httpx.HTTPStatusError as exc:
            print_http_status_error(exc, action="invoke agent")
            raise typer.Exit(code=1)
        except httpx.RequestError as exc:
            print_http_request_error(exc, action="invoke agent")
            raise typer.Exit(code=1)


def _is_interactive_session_chat() -> bool:
    """Return whether the process can safely run the agent chat TUI."""
    return is_interactive() and is_tty()


def _validate_session_chat_options(
    *,
    agent_deployment: str | None,
    session: str | None,
    session_name: str | None,
    input: str | None,
) -> None:
    """Validate the mutually exclusive new-session and resume selectors."""
    if agent_deployment is not None and not agent_deployment.strip():
        typer.echo("Error: --agent-deployment must not be empty.", err=True)
        raise typer.Exit(code=2)
    if session is not None and not session.strip():
        typer.echo("Error: --session must not be empty.", err=True)
        raise typer.Exit(code=2)
    if session_name is not None and not session_name.strip():
        typer.echo("Error: --session-name must not be empty.", err=True)
        raise typer.Exit(code=2)
    if input is not None and not input.strip():
        typer.echo("Error: --input must not be empty.", err=True)
        raise typer.Exit(code=2)

    if (agent_deployment is None) == (session is None):
        typer.echo("Error: Provide exactly one of --agent-deployment or --session.", err=True)
        raise typer.Exit(code=2)
    if session_name is not None and agent_deployment is None:
        typer.echo("Error: --session-name can only be used with --agent-deployment.", err=True)
        raise typer.Exit(code=2)


def _platform_session_chat(
    *,
    base_url: str,
    workspace: str,
    agent_deployment: str | None,
    session: str | None,
    session_name: str | None,
    input: str | None,
    timeout: float,
) -> None:
    """Resolve a new or existing persisted session, then enter its chat transport."""
    if agent_deployment is not None:
        deployment, created_session, session_id = _create_session_for_deployment(
            base_url=base_url,
            workspace=workspace,
            deployment_name=agent_deployment,
            session_name=session_name,
        )
        typer.echo(
            f"Session '{created_session.name}' created. Resume with:\n"
            f"  nemo --base-url {base_url} agents chat --session {created_session.name} --workspace {workspace}"
        )
        _run_resolved_session_chat(
            base_url=base_url,
            workspace=workspace,
            deployment=deployment,
            session=created_session,
            session_id=session_id,
            input=input,
            timeout=timeout,
        )
        return

    assert session is not None
    deployment, resolved_session, session_id = _resolve_existing_session(
        base_url=base_url,
        workspace=workspace,
        session_name=session,
    )
    typer.echo("Resuming runtime context; prior messages are not redisplayed.")
    _run_resolved_session_chat(
        base_url=base_url,
        workspace=workspace,
        deployment=deployment,
        session=resolved_session,
        session_id=session_id,
        input=input,
        timeout=timeout,
    )


class _HttpxStreamingResponse:
    """Adapt an already-sent streaming ``httpx.Response`` to the chat TUI's ``StreamingResponse``."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def http_response(self) -> httpx.Response:
        return self._response

    @contextmanager
    def stream(self) -> Generator[Iterator[bytes], None, None]:
        try:
            yield self._response.iter_bytes()
        finally:
            self._response.close()


def _run_resolved_session_chat(
    *,
    base_url: str,
    workspace: str,
    deployment: AgentDeployment,
    session: AgentSession,
    session_id: str,
    input: str | None,
    timeout: float,
) -> None:
    """Run the shared TUI for an already-resolved session."""
    url = (
        f"{base_url.rstrip('/')}/apis/agents/v2/workspaces/{workspace}"
        f"/deployments/{deployment.name}/-/v1/chat/completions"
    )
    display_info = {
        "Deployment": deployment.name,
        "Session": session.name,
        "Status": session.status.value,
    }
    if session.expires_at is not None:
        display_info["Expires"] = session.expires_at.isoformat()

    try:
        with shared_cli_client_context(NemoClient) as platform:
            client = platform.http_client
            headers = platform.request_headers({SESSION_ID_HEADER: session_id}, url=url) or {
                SESSION_ID_HEADER: session_id
            }

            def send_turn(user_input: str) -> StreamingResponse:
                request = client.build_request(
                    "POST",
                    url,
                    headers=headers,
                    json={"messages": [{"role": "user", "content": user_input}], "stream": True},
                    timeout=timeout,
                )
                response = client.send(request, stream=True)
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError:
                    response.read()
                    response.close()
                    raise
                return _HttpxStreamingResponse(response)

            run_chat_tui(
                send_turn=send_turn,
                display_info=display_info,
                initial_message=input,
                exit_action=ExitAction.DETACH,
            )
    except httpx.TimeoutException as exc:
        typer.echo(
            f"Error: session chat request timed out after {timeout:.0f}s. Use --timeout to increase it.",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    except httpx.HTTPStatusError as exc:
        print_http_status_error(exc, action="chat with deployed agent")
        raise typer.Exit(code=1)
    except httpx.RequestError as exc:
        print_http_request_error(exc, action="chat with deployed agent")
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Platform API helpers
# ---------------------------------------------------------------------------


def _require_deployment_id(response: Any, deployment_name: str) -> str:
    """Return a valid deployment ID or exit with the standard response error."""
    try:
        deployment_id = response["id"]
        if not isinstance(deployment_id, str) or not deployment_id:
            raise ValueError
        return deployment_id
    except (KeyError, TypeError, ValueError):
        typer.echo(f"Error: Deployment '{deployment_name}' returned an invalid response.", err=True)
        raise typer.Exit(code=1)


def _create_session_for_deployment(
    *,
    base_url: str,
    workspace: str,
    deployment_name: str,
    session_name: str | None,
) -> tuple[AgentDeployment, AgentSession, str]:
    """Validate a Fabric deployment and create its persisted Platform session."""
    client = _agents_client(base_url, workspace)
    deployment_response = _run_sdk(
        "GET agent API",
        lambda: _json_from_response(client.get_deployment(workspace=workspace, name=deployment_name)),
    )
    deployment_id = _require_deployment_id(deployment_response, deployment_name)
    try:
        deployment = AgentDeployment.model_validate(deployment_response)
    except (KeyError, TypeError, ValueError):
        typer.echo(f"Error: Deployment '{deployment_name}' returned an invalid response.", err=True)
        raise typer.Exit(code=1)

    config_format = deployment.config.get("config_format")
    if config_format != NEMO_AGENTS_SPEC_CONFIG_FORMAT:
        typer.echo(
            f"Error: Deployment '{deployment.name}' is not Fabric-backed (config_format={config_format!r}).",
            err=True,
        )
        raise typer.Exit(code=1)
    if not is_deployment_routable(deployment):
        typer.echo(
            f"Error: Deployment '{deployment.name}' is not routable "
            f"(mode='{deployment.deployment_mode}', status='{deployment.status}').",
            err=True,
        )
        raise typer.Exit(code=1)

    payload = {"deployment_id": deployment_id}
    if session_name is not None:
        payload["name"] = session_name
    response = _run_sdk(
        "POST agent API",
        lambda: _json_from_response(
            client.create_session(workspace=workspace, body=CreateSessionRequest.model_validate(payload))
        ),
    )
    try:
        session_id = response.get("session_uuid") or response["id"]
        if not isinstance(session_id, str) or not session_id:
            raise ValueError
        created_session = AgentSession.model_validate(response)
    except (KeyError, TypeError, ValueError):
        typer.echo("Error: Session creation returned an invalid response.", err=True)
        raise typer.Exit(code=1)

    return deployment, created_session, session_id


def _resolve_existing_session(
    *,
    base_url: str,
    workspace: str,
    session_name: str,
) -> tuple[AgentDeployment, AgentSession, str]:
    """Resolve a resumable persisted session and its bound deployment."""
    client = _agents_client(base_url, workspace)
    response = _run_sdk(
        "GET agent API",
        lambda: _json_from_response(client.get_session(workspace=workspace, name=session_name)),
    )
    try:
        session_id = response.get("session_uuid") or response["id"]
        if not isinstance(session_id, str) or not session_id:
            raise ValueError
        resolved_session = AgentSession.model_validate(response)
    except (KeyError, TypeError, ValueError):
        typer.echo(f"Error: Session '{session_name}' returned an invalid response.", err=True)
        raise typer.Exit(code=1)
    if resolved_session.status is not SessionStatus.ACTIVE:
        typer.echo(
            f"Error: Session '{session_name}' is {resolved_session.status.value} and cannot be resumed.",
            err=True,
        )
        raise typer.Exit(code=1)
    if session_expiration_is_due(resolved_session, at=datetime.now(UTC)):
        typer.echo(f"Error: Session '{session_name}' is expired and cannot be resumed.", err=True)
        raise typer.Exit(code=1)

    deployment = _resolve_deployment_by_id(
        client=client,
        workspace=workspace,
        deployment_id=resolved_session.deployment_id,
        session_name=session_name,
    )
    return deployment, resolved_session, session_id


def _resolve_deployment_by_id(
    *,
    client: AgentsClient,
    workspace: str,
    deployment_id: str,
    session_name: str,
) -> AgentDeployment:
    """Find a session's bound deployment through the paginated list API."""
    page = 1
    while True:
        response = _run_sdk(
            "GET agent API",
            lambda: _json_from_page(
                client.list_deployments(
                    workspace=workspace,
                    query_params={"page": page, "page_size": _DEPLOYMENT_RESOLUTION_PAGE_SIZE},
                )
            ),
        )
        for candidate in _unwrap_list(response):
            if candidate.get("id") != deployment_id:
                continue
            try:
                deployment = AgentDeployment.model_validate(candidate)
            except ValidationError:
                typer.echo(
                    f"Error: Deployment ID '{deployment_id}' for session '{session_name}' "
                    "returned an invalid response.",
                    err=True,
                )
                raise typer.Exit(code=1)
            return deployment

        pagination = response.get("pagination") if isinstance(response, dict) else None
        total_pages = pagination.get("total_pages") if isinstance(pagination, dict) else None
        if not isinstance(total_pages, int) or page >= total_pages:
            break
        page += 1

    typer.echo(
        f"Error: Session '{session_name}' references deployment ID '{deployment_id}', "
        f"but no matching deployment exists in workspace '{workspace}'.",
        err=True,
    )
    raise typer.Exit(code=1)


def _unwrap_list(resp: Any) -> list[dict[str, Any]]:
    """Extract the item list from a paginated or raw API response."""
    items = resp.get("data", resp) if isinstance(resp, dict) else resp
    return [d for d in items if isinstance(d, dict)]


def _list_deployment_maps(client: AgentsClient, workspace: str) -> list[dict[str, Any]]:
    """Return every deployment page in the serialized mapping shape used by CLI filters."""
    return [_deployment_map(deployment) for deployment in client.list_deployments(workspace=workspace).items()]


def _deployment_map(deployment: ClientAgentDeployment) -> dict[str, Any]:
    return deployment.model_dump(mode="json")


def _print_list(
    ctx: typer.Context,
    client: AgentsClient,
    method: str,
    kwargs: dict[str, Any],
    *,
    default_columns: list[Column],
    output_format: ListOutputFormat | None,
    no_truncate: bool | None,
    columns: str | None,
    all_pages: bool,
    project_display_rows: Callable[[Any], None] | None = None,
) -> None:
    """Run one ``AgentsClient`` list *method* and render it like every other ``nemo`` list command.

    *project_display_rows*, when given, rewrites the collected rows in memory before
    table, markdown, or CSV rendering; JSON and YAML output keep the server's rows.
    """
    resolved_output_format = resolve_output_format(ctx, output_format)
    check_output_columns_with_format(columns, resolved_output_format)
    if resolved_output_format == "code":
        handle_code_generation(
            AgentsClient,
            method,
            kwargs,
            resolved_output_format,
            cli_state(ctx),
            result="all-pages" if all_pages else "list",
        )
        return
    result = _run_sdk(
        "GET agent API",
        lambda: collect_offset_pages(getattr(client, method)(**kwargs), all_pages=all_pages),
    )
    if project_display_rows is not None and resolved_output_format in _TABULAR_LIST_FORMATS:
        project_display_rows(result)
    format_output(
        result,
        is_list=True,
        output_format=resolved_output_format,
        output_columns=columns if columns is not None and columns.strip() != "default" else default_columns,
        no_truncate=_resolve_no_truncate(ctx, no_truncate),
        timestamp_format=_resolve_timestamp_format(ctx),
    )
    if not all_pages:
        warn_if_more_pages(result, PaginationType.PAGE_NUMBER)


def _print_entity(
    ctx: typer.Context,
    client: AgentsClient,
    method: str,
    kwargs: dict[str, Any],
    output_format: EntityOutputFormat | None,
) -> None:
    """Run one ``AgentsClient`` read *method* and print the server's response in the requested format."""
    resolved_output_format = resolve_output_format(ctx, output_format)
    if resolved_output_format == "code":
        handle_code_generation(AgentsClient, method, kwargs, resolved_output_format, cli_state(ctx))
        return
    resp = _run_sdk("GET agent API", lambda: _json_from_response(getattr(client, method)(**kwargs)))
    format_output(resp, output_format=resolved_output_format)


def _agents_client(_base_url: str, _workspace: str) -> AgentsClient:
    return shared_cli_client(AgentsClient)


def _list_deployment_modes(client: AgentsClient, workspace: str) -> DeploymentModeList:
    return _run_sdk("GET agent API", lambda: client.list_deployment_modes(workspace=workspace).data())


def _default_deployment_mode(modes: DeploymentModeList) -> str:
    mode = modes.default_mode()
    if mode is None:
        typer.echo(
            "No deployment mode on this platform can run without an image. Pass --mode with --image.",
            err=True,
        )
        raise typer.Exit(code=1)
    return mode


def _json_from_response(response: NemoResponse[Any]) -> Any:
    response.data()
    return _json_from_http_response(response.http_response)


def _json_from_page(response: NemoPaginatedResponse[Any, Any]) -> Any:
    response.page()
    return _json_from_http_response(response.http_response)


def _json_from_http_response(response: httpx.Response) -> Any:
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def _resolve_no_truncate(ctx: typer.Context, no_truncate: bool | None) -> bool | None:
    """Resolve command-level truncation, falling back to the global CLI preference."""
    if no_truncate is not None:
        return no_truncate

    state = ctx.obj
    if state is not None and hasattr(state, "get_no_truncate"):
        try:
            return state.get_no_truncate()
        except Exception:
            logger.debug("Failed to resolve global truncation preference for agents list", exc_info=True)
    return None


def _resolve_timestamp_format(ctx: typer.Context) -> str | None:
    """Resolve the global timestamp preference when the plugin is mounted under ``nemo``."""
    state = ctx.obj
    if state is not None and hasattr(state, "get_timestamp_format"):
        try:
            return state.get_timestamp_format()
        except Exception:
            logger.debug("Failed to resolve global timestamp format for agents list", exc_info=True)
    return None


def _run_sdk(action: str, call: Callable[[], _T]) -> _T:
    """Invoke an SDK *call*, translating HTTP errors to CLI-friendly output.

    Typed client errors and the gateway helpers' raw ``httpx`` errors are
    translated to the same Rich messages.
    """
    try:
        return call()
    except NemoHTTPError as exc:
        print_http_status_error(
            httpx.HTTPStatusError(str(exc), request=_client_error_request(exc), response=exc.http_response),
            action=action,
        )
        raise typer.Exit(code=1)
    except NemoTransportError as exc:
        print_http_request_error(exc.error, action=action)
        raise typer.Exit(code=1)
    except ValidationError as exc:
        typer.echo(f"Error: {action} validation failed: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except NemoClientError as exc:
        typer.echo(f"Error: {action} failed: {exc}", err=True)
        raise typer.Exit(code=1)
    except httpx.HTTPStatusError as exc:
        print_http_status_error(exc, action=action)
        raise typer.Exit(code=1)
    except httpx.RequestError as exc:
        print_http_request_error(exc, action=action)
        raise typer.Exit(code=1)


def _client_error_request(exc: NemoHTTPError) -> httpx.Request:
    try:
        return exc.http_response.request
    except RuntimeError:
        url = str(exc.http_response.url) if exc.http_response.url else "http://nemo-helix"
        return httpx.Request("GET", url)


def _collect_text_agent_artifacts(
    agent_root: Path,
    *,
    ignored: Callable[[Path], bool] | None = None,
) -> list[tuple[Path, bytes]]:
    """Return the UTF-8 files that can be delivered as Fabric config files.

    Container deployments carry agent artifacts as text-only ``ConfigFile``
    values. Binary neighbors such as ``__pycache__/*.pyc`` and wheels are not
    agent configuration, so omit them from the fileset instead of making agent
    creation fail later during container staging.

    Symlinks are rejected rather than skipped: the upload enumerates them and
    would otherwise ship target content from outside *agent_root*.
    """
    excluded_paths = {Path(ETHOS_FILENAME), Path(AGENT_SPEC_FILENAME)}
    total_bytes = 0
    file_count = 0
    artifacts: list[tuple[Path, bytes]] = []
    for path in sorted(agent_root.rglob("*")):
        relative_path = path.relative_to(agent_root)
        if path.is_symlink():
            raise ValueError(
                f"agent directory {str(agent_root)!r} contains symlink "
                f"{relative_path.as_posix()!r}; the fileset upload follows "
                "symlinks, which would stage content from outside the agent directory. "
                "Replace it with a regular file or move the target inside the agent directory"
            )
        if not path.is_file() or relative_path in excluded_paths or (ignored and ignored(relative_path)):
            continue
        try:
            content = path.read_bytes()
            content.decode("utf-8")
        except UnicodeDecodeError:
            typer.echo(
                f"Warning: skipping non-UTF-8 agent artifact {relative_path.as_posix()!r}; "
                "Fabric fileset staging supports text files only.",
                err=True,
            )
            continue
        file_count += 1
        total_bytes += len(content)
        if file_count > MAX_ETHOS_STAGED_FILES:
            raise ValueError(
                f"agent directory {str(agent_root)!r} holds more than "
                f"{MAX_ETHOS_STAGED_FILES} files; point --agent-config at a "
                "directory containing only the agent's own artifacts"
            )
        if total_bytes > MAX_ETHOS_STAGED_BYTES:
            raise ValueError(
                f"agent directory {str(agent_root)!r} exceeds the "
                f"{MAX_ETHOS_STAGED_BYTES} byte limit for container config delivery; "
                "point --agent-config at a directory containing only the agent's own artifacts"
            )
        artifacts.append((relative_path, content))
    return artifacts


def _clear_existing_ethos_artifacts(
    *,
    client: NemoClient,
    fileset: str,
    workspace: str,
) -> None:
    """Remove the previous executable snapshot while preserving durable Ethos."""

    preserved = {ETHOS_FILENAME}
    files_client = FilesClient.from_client(client)

    try:
        existing = files_client.list_files(name=fileset, workspace=workspace).data().data
    except (FileNotFoundError, PluginNotFoundError):
        return

    for artifact in existing:
        remote_path = artifact.path
        if remote_path in preserved:
            continue
        try:
            files_client.delete_file(name=fileset, path=remote_path, workspace=workspace)
        except (FileNotFoundError, PluginNotFoundError):
            # Another client may have removed the same stale file after the list.
            continue


_LIVE_DEPLOYMENT_STATUSES = frozenset({"pending", "starting", "running"})
"""Deployment statuses that represent a live deployment worth undeploying."""

_USE_IMAGE_ENTRYPOINT_MODE_ERROR = (
    "--use-image-entrypoint requires --mode docker or k8s. The openshell sandbox does not run "
    "the image ENTRYPOINT/CMD, so --mode openshell needs the platform-injected serve command. "
    "The same applies to --mode opensandbox."
)


def _load_agent_config(path: Path, config_format: str | None) -> tuple[dict[str, Any], str]:
    config = _load_yaml(path)
    if not isinstance(config, dict):
        typer.echo(f"Error: agent config {path} root must be a YAML mapping.", err=True)
        raise typer.Exit(code=1)
    try:
        return config, resolve_agent_config_format(config, config_format)
    except AgentConfigFormatError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _validate_agent_config_for_register(
    agent_config: Path | None, *, name: str, config_format: str | None = None
) -> tuple[RegisterAgentRequest, list[tuple[Path, bytes]] | None]:
    """Prepare the request and local Fabric files before registration or redeploy teardown."""
    from nemo_agents_plugin.utils import contains_default_model_placeholder, inject_default_model

    if agent_config is None:
        if config_format is not None:
            raise typer.BadParameter("--config-format requires --agent-config.")
        return RegisterAgentRequest(name=name), None

    config_dict, resolved_format = _load_agent_config(agent_config, config_format)
    # The registration block becomes the agent's own fields, never part of its stored config.
    try:
        registration = AgentRegistration.model_validate(config_dict.pop("helix_registration", None) or {})
    except ValidationError as error:
        typer.echo(f"Error: invalid registration in agent config {agent_config}: {error}", err=True)
        raise typer.Exit(code=1) from error
    payload: dict[str, Any] = {
        "name": name,
        "config": config_dict,
        "config_format": resolved_format,
        **registration.model_dump(mode="json", exclude_none=True),
    }
    try:
        request = RegisterAgentRequest.model_validate(payload)
    except ValidationError as error:
        typer.echo(f"Error: invalid agent config {agent_config}: {error}", err=True)
        raise typer.Exit(code=1) from error
    defaulted_format = config_format is None and "config_format" not in config_dict
    config_dict, config_format = request.config, request.config_format
    if config_dict.keys() <= {"name", "description", "config_format"}:
        request.config = {}
        return request, None
    # Resolve ${NEMO_DEFAULT_MODEL} client-side — the agents service has
    # no user context at deploy time.
    config_dict = inject_default_model(config_dict)
    if contains_default_model_placeholder(config_dict):
        typer.echo(
            "Error: agent config references ${NEMO_DEFAULT_MODEL} but no "
            "default model is selected. Run `nemo setup` to pick one, or "
            "replace the placeholder in the config with an explicit model name.",
            err=True,
        )
        raise typer.Exit(code=1)
    artifacts = None
    if config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
        config_dict, artifacts = _prepare_fabric_upload(
            config_dict, base_dir=agent_config.parent, defaulted_format=defaulted_format
        )
        for line in _spec_package_warning(name, agent_config):
            typer.echo(line, err=True)
    request.config = config_dict
    return request, artifacts


def _parse_labels(values: list[str]) -> dict[str, str]:
    """Parse repeated ``KEY=VALUE`` options into validated agent labels, or exit 2."""
    labels: dict[str, str] = {}
    for value in values:
        key, separator, label_value = value.partition("=")
        if not separator:
            typer.echo(f"Error: --label {value!r} must be KEY=VALUE.", err=True)
            raise typer.Exit(code=2)
        labels[key] = label_value
    try:
        return _LABELS_ADAPTER.validate_python(labels)
    except ValidationError as exc:
        typer.echo(f"Error: invalid --label: {exc.errors()[0]['msg']}", err=True)
        raise typer.Exit(code=2) from exc


def _register_agent_from_validated_config(
    *,
    description: str,
    labels: dict[str, str],
    registration: RegisterAgentRequest,
    artifacts: list[tuple[Path, bytes]] | None,
    workspace: str,
    client: AgentsClient,
    lock_params: RedeployLockQueryParams | None = None,
) -> Any:
    """Register the agent entity and (for spec agents) upload its Ethos fileset.

    Returns the created-agent API response. Mirrors the second half of the
    ``register`` command: on a fileset-upload failure it rolls the entity back so a
    half-created agent is not left behind. Shared by ``register`` and ``redeploy``.
    """
    name = registration.name
    if description:
        registration.description = description
    if labels:
        registration.labels = labels
    resp = _run_sdk(
        "POST agent API",
        lambda: _json_from_response(
            client.register_agent(workspace=workspace, body=registration, query_params=lock_params)
        ),
    )
    if artifacts is not None:
        try:
            _upload_ethos_fileset(agent_name=name, workspace=workspace, artifacts=artifacts)
        except RedeployLockLost:
            raise
        except Exception as exc:
            typer.echo(
                f"Error: failed to upload Ethos fileset for {name!r}: {exc}",
                err=True,
            )
            try:
                _delete_agent_entity(
                    agent_name=name,
                    workspace=workspace,
                    client=client,
                    lock_params=lock_params,
                )
            # ``typer.Exit`` subclasses ``Exception``, so this also covers
            # the exit raised by ``_run_sdk`` on an HTTP error.
            except RedeployLockLost:
                raise
            except Exception:
                logger.exception(
                    "Failed to roll back agent %r after fileset upload failure",
                    name,
                )
                typer.echo(
                    f"Error: failed to roll back agent {name!r}; it may still exist on the "
                    f"platform. Remove it with `nemo agents delete {name}`.",
                    err=True,
                )
            raise typer.Exit(code=1) from exc
    return resp


def _spec_package_warning(agent: str, agent_config: Path) -> tuple[str, ...]:
    """Return migration guidance when *agent_config* lives in a spec package."""
    if not agent or agent in {".", ".."} or "\0" in agent:
        return ()
    if "/" in agent or "\\" in agent or Path(agent).is_absolute() or Path(agent).name != agent:
        return ()
    package = Path(ETHOS_LOCAL_ROOT) / f"{agent}-spec"
    if agent_config.parent.resolve() != package.resolve():
        return ()
    if not (package / AGENT_SPEC_FILENAME).is_file():
        return ()
    return (
        f"Warning: This package uses {AGENT_SPEC_FILENAME}.",
        f"Provide an existing {ETHOS_FILENAME}, then delete the {agent}-spec package.",
    )


def _upload_ethos_fileset(
    *,
    agent_name: str,
    workspace: str,
    artifacts: list[tuple[Path, bytes]],
) -> None:
    """Replace the executable snapshot in the conventional fileset, preserving durable Ethos."""
    from nemo_agents_plugin.jobs.fileset_io import upload_to_fileset

    fileset = ethos_fileset_name(agent_name)
    sdk = shared_cli_client(NemoClient)
    with tempfile.TemporaryDirectory(prefix=f".{agent_name}-ethos-upload-") as directory:
        # The upload uses directory contents, not its basename. A fixed child
        # also keeps relative roots like '.' and '..' inside the temp directory.
        staged = Path(directory) / "agent"
        staged.mkdir()
        for relative_path, content in artifacts:
            destination = staged / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)

        # Validate and stage the complete replacement before touching the remote
        # fileset. The durable Ethos contract survives even when it is absent
        # from this executable snapshot.
        _clear_existing_ethos_artifacts(
            client=sdk,
            fileset=fileset,
            workspace=workspace,
        )
        upload_to_fileset(
            staged,
            fileset=fileset,
            workspace=workspace,
            sdk=sdk,
        )


def _delete_agent_entity(
    *, agent_name: str, workspace: str, client: AgentsClient, lock_params: RedeployLockQueryParams | None = None
) -> None:
    """Delete the agent entity, leaving the ``{agent}-ethos`` fileset in place.

    The fileset outlives the agent on purpose: it is the canonical home of
    ``ETHOS.md`` (see ``ethos_file_ref``), which may be supplied
    before the agent exists and Analyst reads during analysis.
    Deleting the fileset here would destroy that durable contract, so the
    executable artifacts it also carries are left behind instead.
    """
    _run_sdk(
        "DELETE agent API",
        lambda: client.delete_agent(workspace=workspace, name=agent_name, query_params=lock_params).data(),
    )


def _delete_agent_entity_if_present(
    client: AgentsClient, *, agent_name: str, workspace: str, lock_params: RedeployLockQueryParams | None = None
) -> bool:
    """Delete the agent entity, treating an already-absent entity as success.

    Idempotent by catching ONLY a not-found (404) — every other failure
    (403/409/500/transport) propagates, so ``redeploy`` never mistakes a real
    delete failure for "already gone" and marches on to a misleading recreate.
    Catching inside the call (before ``_run_sdk`` collapses the status into a
    generic ``typer.Exit``) also closes the check-then-delete race a separate
    existence pre-check would leave open. Returns True if it deleted, False if
    the entity was already absent.
    """
    try:
        client.delete_agent(workspace=workspace, name=agent_name, query_params=lock_params).data()
    except PluginNotFoundError:
        return False
    return True


def _existing_agent_labels(client: AgentsClient, agent_name: str, workspace: str) -> dict[str, str]:
    """Return the agent entity's labels, or none if it is already absent (e.g. a re-run after teardown)."""
    try:
        agent = _json_from_response(client.get_agent(workspace=workspace, name=agent_name))
    except PluginNotFoundError:
        return {}
    return dict(agent.get("labels") or {})


def _load_yaml(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except yaml.YAMLError as error:
        problem = getattr(error, "problem", None) or "could not parse YAML"
        mark = getattr(error, "problem_mark", None)
        location = ""
        if mark is not None:
            location = f" at line {mark.line + 1}, column {mark.column + 1}"
        typer.echo(f"Error: invalid YAML in agent config {path}{location}: {problem}", err=True)
        raise typer.Exit(code=1) from error


def _prepare_fabric_upload(
    config: dict[str, Any], *, base_dir: Path, defaulted_format: bool = False
) -> tuple[dict[str, Any], list[tuple[Path, bytes]]]:
    from nemo_agents_plugin.fabric.validation import FabricValidationError, validate_platform_agent_config
    from nemo_agents_plugin.helixignore import load_helixignore

    try:
        validation_result = asyncio.run(validate_platform_agent_config(config, base_dir=base_dir))
    except FabricValidationError as error:
        typer.echo(f"Error: {error}", err=True)
        if defaulted_format:
            typer.echo(
                "Registration defaults to Fabric. For a legacy NAT workflow, pass --config-format nat-workflow-v1.",
                err=True,
            )
        raise typer.Exit(code=1) from error

    try:
        ignored = load_helixignore(base_dir, validation_result.fabric_config)
        artifacts = _collect_text_agent_artifacts(base_dir, ignored=ignored)
    except (OSError, ValueError) as error:
        typer.echo(f"Error preparing agent files: {error}", err=True)
        raise typer.Exit(code=1) from error
    return validation_result.agent_config.model_dump(exclude_none=True), artifacts
