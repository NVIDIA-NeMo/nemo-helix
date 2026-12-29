# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CLI commands for plugin discovery."""

from __future__ import annotations

import json
from typing import Annotated

import typer
from nemo_helix_plugin.cli_codegen import handle_code_generation
from nemo_helix_plugin.cli_options import EntityOutputFormatOption, WorkspaceOption
from nemo_helix_plugin.cli_state import cli_state, resolve_cli_workspace, resolve_output_format
from nemo_helix_plugin.deployable_plugins.client import DeployablePluginsClient
from nemo_helix_plugin.deployable_plugins.management import (
    EnableRequest,
    InstallationPrecondition,
    InstallRequest,
    ManifestSource,
    PluginJSONBody,
)

from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_ext.cli.core.errors import handle_errors
from nemo_helix_ext.cli.core.formatters import (
    Column,
    check_output_columns_with_format,
    format_output,
    validate_stream_output_format,
)
from nemo_helix_ext.cli.core.help_formatter import collect_warnings, create_typer_app
from nemo_helix_ext.cli.core.types import (
    ListOutputFormatOption,
    NoTruncateOption,
    OutputColumnsOption,
    StreamOutputOption,
)

app = create_typer_app(
    name="plugins",
    help="""\
Commands for plugin discovery.

Examples:
# List installed plugins.
nemo plugins list""",
)


@app.callback(invoke_without_command=True)
def plugins_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


@app.command("list")
@collect_warnings
@handle_errors
def list_plugins(
    ctx: typer.Context,
    output_format: ListOutputFormatOption = None,
    no_truncate: NoTruncateOption = None,
    columns: OutputColumnsOption = None,
    stream: StreamOutputOption = False,
) -> None:
    """List installed plugins.

    Discovers installed plugins from registered NeMo plugin entry points.

    Examples:
      nemo plugins list
      nemo plugins list -f json
    """
    state: CLIContext = ctx.obj
    columns_explicit = columns is not None and str(columns).strip() != "default"
    output_format = state.get_output_format(output_format, apply_non_tty_default=not columns_explicit)
    validate_stream_output_format(output_format, stream)

    check_output_columns_with_format(columns, output_format)

    default_columns = [
        Column("name", None),
        Column("version", None),
        Column("description", None),
    ]
    output_columns: str | list[Column] | None = columns
    if not columns_explicit:
        output_columns = default_columns

    try:
        from nemo_helix_plugin.discovery import discover_manifests

        manifests = discover_manifests()
    except ImportError:
        manifests = {}

    items = [
        {
            "name": manifest.name,
            "version": manifest.version,
            "description": manifest.description,
        }
        for manifest in sorted(manifests.values(), key=lambda manifest: manifest.name)
    ]

    format_output(
        items,
        is_list=True,
        output_format=output_format,
        output_columns=output_columns,
        no_truncate=state.get_no_truncate(no_truncate),
        timestamp_format=state.get_timestamp_format(),
        stream=stream,
    )


@app.command("preview")
@collect_warnings
@handle_errors
def preview(ctx: typer.Context, url: str, output_format: EntityOutputFormatOption = None) -> None:
    """Review a managed manifest from an approved publisher and print its consent digest."""
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    body = ManifestSource(url=url)
    if handle_code_generation(DeployablePluginsClient, "preview_manifest", {"body": body}, fmt, state):
        return
    format_output(
        state.typed_client(DeployablePluginsClient).preview_manifest(body=body), output_format=fmt, no_truncate=True
    )


@app.command("install")
@collect_warnings
@handle_errors
def install(
    ctx: typer.Context,
    url: str,
    manifest_sha256: Annotated[str, typer.Option(help="Consent digest from plugins preview.")],
    deploy: Annotated[
        bool, typer.Option("--deploy", help="Launch the reviewed API image on the configured Docker executor.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Explicitly consent to this reviewed manifest.")] = False,
    output_format: EntityOutputFormatOption = None,
) -> None:
    """Register the approved snapshot; launch it only with --deploy."""
    if not yes:
        raise typer.BadParameter("Pass --yes and the digest from plugins preview to consent")
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    body = (
        InstallRequest(url=url, manifest_sha256=manifest_sha256, consent=True, deploy=True)
        if deploy
        else InstallRequest(url=url, manifest_sha256=manifest_sha256, consent=True)
    )
    if handle_code_generation(DeployablePluginsClient, "install_plugin", {"body": body}, fmt, state):
        return
    format_output(state.typed_client(DeployablePluginsClient).install_plugin(body=body), output_format=fmt)


@app.command("get")
@collect_warnings
@handle_errors
def get_installation(ctx: typer.Context, name: str, output_format: EntityOutputFormatOption = None) -> None:
    """Show the redacted server-side installation record."""
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    if handle_code_generation(DeployablePluginsClient, "get_installation", {"name": name}, fmt, state):
        return
    format_output(state.typed_client(DeployablePluginsClient).get_installation(name=name), output_format=fmt)


RevisionOption = Annotated[str, typer.Option(help="Revision from the inspected installation (plugins get).")]


def _set_enabled(
    ctx: typer.Context, name: str, enabled: bool, if_revision: str, output_format: EntityOutputFormatOption
) -> None:
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    body = EnableRequest(enabled=enabled, if_revision=if_revision)
    if handle_code_generation(DeployablePluginsClient, "set_plugin_enabled", {"name": name, "body": body}, fmt, state):
        return
    format_output(
        state.typed_client(DeployablePluginsClient).set_plugin_enabled(name=name, body=body), output_format=fmt
    )


@app.command("call")
@collect_warnings
@handle_errors
def call(
    ctx: typer.Context,
    name: str,
    endpoint: str,
    workspace: WorkspaceOption = None,
    data: Annotated[str | None, typer.Option("--data", help="POST this JSON object instead of GET.")] = None,
    query: Annotated[
        list[str] | None, typer.Option("--query", "-q", help="Query parameter as key=value (repeatable).")
    ] = None,
    output_format: EntityOutputFormatOption = None,
) -> None:
    """Call a declared API endpoint, relative to the current workspace."""
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    ws = resolve_cli_workspace(ctx, workspace)
    params = {}
    for arg in query or []:
        key, sep, value = arg.partition("=")
        if not sep or not key or key in params:
            raise typer.BadParameter("Expected unique key=value query parameters")
        params[key] = value
    kwargs = {"name": name, "workspace": ws, "endpoint": endpoint, "query_params": params}
    if data is None:
        if handle_code_generation(DeployablePluginsClient, "read_plugin", kwargs, fmt, state):
            return
        result = state.typed_client(DeployablePluginsClient).read_plugin(
            name=name, workspace=ws, endpoint=endpoint, query_params=params
        )
    else:
        try:
            body = PluginJSONBody.model_validate(json.loads(data))
        except ValueError as exc:
            raise typer.BadParameter("Expected a JSON object") from exc
        if handle_code_generation(DeployablePluginsClient, "write_plugin", kwargs | {"body": body}, fmt, state):
            return
        result = state.typed_client(DeployablePluginsClient).write_plugin(
            name=name, workspace=ws, endpoint=endpoint, query_params=params, body=body
        )
    format_output(result, output_format=fmt)


@app.command("enable")
@collect_warnings
@handle_errors
def enable(
    ctx: typer.Context, name: str, if_revision: RevisionOption, output_format: EntityOutputFormatOption = None
) -> None:
    """Mark a registered plugin enabled (intent, not readiness)."""
    _set_enabled(ctx, name, True, if_revision, output_format)


@app.command("disable")
@collect_warnings
@handle_errors
def disable(
    ctx: typer.Context, name: str, if_revision: RevisionOption, output_format: EntityOutputFormatOption = None
) -> None:
    """Mark a registered plugin disabled."""
    _set_enabled(ctx, name, False, if_revision, output_format)


@app.command("uninstall")
@collect_warnings
@handle_errors
def uninstall(
    ctx: typer.Context, name: str, if_revision: RevisionOption, output_format: EntityOutputFormatOption = None
) -> None:
    """Remove a registry record by name."""
    fmt = resolve_output_format(ctx, output_format)
    state = cli_state(ctx)
    query = InstallationPrecondition(if_revision=if_revision)
    if handle_code_generation(
        DeployablePluginsClient, "uninstall_plugin", {"name": name, "query_params": query}, fmt, state, result="none"
    ):
        return
    state.typed_client(DeployablePluginsClient).uninstall_plugin(name=name, query_params=query)
