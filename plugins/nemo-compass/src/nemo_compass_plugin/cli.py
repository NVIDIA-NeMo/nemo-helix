# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo compass``: run the Compass analyst and manage periodic analysis."""

from importlib.metadata import entry_points
from pathlib import Path
from typing import Annotated, Any, ClassVar

import click
import typer
from nemo_compass_plugin.analyst import CompassAgentNotFoundError, CompassContext
from nemo_compass_plugin.client import CompassClient
from nemo_compass_plugin.contracts.insights import InsightsFileError
from nemo_compass_plugin.insights_import import import_insights, load_import_records
from nemo_compass_plugin.model_guidance import model_warning
from nemo_compass_plugin.schema import EnableAnalysisConfigRequest
from nemo_compass_plugin.sdk_resources.analysis_configs import _list_params as _config_list_params
from nemo_helix_plugin.agents.context_defaults import context_defaults
from nemo_helix_plugin.cli import NemoCLI, create_typer_app
from nemo_helix_plugin.cli_codegen import handle_code_generation
from nemo_helix_plugin.cli_error_handling import handle_errors
from nemo_helix_plugin.cli_options import (
    WORKSPACE_FLAGS,
    AllPagesOption,
    EntityOutputFormatOption,
    ListOutputFormat,
    ListOutputFormatOption,
    NoTruncateOption,
    OutputColumnsOption,
    WorkspaceOption,
    page_option,
    page_size_option,
    workspace_help,
)
from nemo_helix_plugin.cli_output import Column, check_output_columns_with_format, format_output
from nemo_helix_plugin.cli_pagination import PaginationType, collect_offset_pages, warn_if_more_pages
from nemo_helix_plugin.cli_state import CLIState, cli_state, resolve_cli_workspace, resolve_output_format
from nemo_helix_plugin.cli_warnings import collect_warnings

_CONFIG_COLUMNS = [
    Column("agent"),
    Column("enabled"),
    Column("default_model"),
    Column("fast_model"),
    Column("updated_at"),
]


class CompassCLI(NemoCLI):
    """``nemo compass ...`` subcommands."""

    name: ClassVar[str] = "compass"
    description: ClassVar[str] = "Analyze agent telemetry and act on insights."

    def get_cli(self) -> typer.Typer:
        app = create_typer_app(help=self.description)

        @app.callback()
        def _root() -> None:
            """Force subcommand dispatch even when only one verb is registered."""

        @app.command("import-insights")
        @collect_warnings
        @handle_errors
        def import_file(
            ctx: typer.Context,
            path: Annotated[
                Path, typer.Argument(help="Compass YAML file (list root or insights mapping).", metavar="PATH")
            ],
            agent: Annotated[str, typer.Option("--agent", help="Name of the agent these insights describe.")],
            workspace: WorkspaceOption = None,
            output_format: ListOutputFormatOption = None,
        ) -> None:
            """Upsert local findings, preserving lifecycle state and existing trace evidence."""
            state = cli_state(ctx)
            resolved_output_format = resolve_output_format(ctx, output_format)
            if resolved_output_format == "code":
                raise click.BadParameter("--output-format code is not supported for a multi-request import")
            if not agent.strip():
                raise click.BadParameter("must be non-blank", param_hint="--agent")
            try:
                records = load_import_records(path, agent=agent)
                results = import_insights(
                    state.typed_client(CompassClient),
                    workspace=resolve_cli_workspace(ctx, workspace),
                    agent=agent,
                    records=records,
                )
            except InsightsFileError as exc:
                raise click.BadParameter(str(exc), param_hint="PATH") from None
            format_output(
                results,
                is_list=True,
                output_format=resolved_output_format,
                output_columns=[Column("id"), Column("title"), Column("agent"), Column("status")],
            )

        @app.command("analyze")
        @collect_warnings
        @handle_errors
        def analyze(
            ctx: typer.Context,
            target_agent: str = typer.Argument(
                ...,
                metavar="TARGET_AGENT",
                help="Name of the agent whose telemetry to analyze.",
            ),
            workspace: str | None = typer.Option(
                None,
                *WORKSPACE_FLAGS,
                help=workspace_help("Workspace of the target agent and the Compass agent."),
            ),
            since: str | None = typer.Option(
                None,
                "--since",
                help="Analyze only telemetry from this ISO-8601 time on, e.g. 2026-11-01T00:00:00Z. "
                "Default: all of the agent's traces.",
            ),
            evaluation_id: str | None = typer.Option(
                None,
                "--evaluation-id",
                help="Analyze only the spans of this evaluation run.",
            ),
            default_model: str | None = typer.Option(
                None,
                "--default-model",
                help="Model Entity ref for analysis work. Default: the configured default model.",
            ),
            fast_model: str | None = typer.Option(
                None,
                "--fast-model",
                help="Faster Model Entity ref Compass uses for part of its analysis. Default: the configured fast model.",
            ),
            output_format: EntityOutputFormatOption = None,
        ) -> None:
            """Run the Compass analyst on an agent's telemetry.

            Submits the same job as `nemo agents execute --agent <compass agent>`
            and prints it without waiting. Watch it with `nemo jobs watch <name>`.
            """
            state = cli_state(ctx)
            resolved_output_format = resolve_output_format(ctx, output_format)
            models = _analysis_models(default_model, fast_model)
            kwargs: dict[str, Any] = {
                "workspace": resolve_cli_workspace(ctx, workspace),
                "target_agent": target_agent,
            }
            optional = {"since": since, "evaluation_id": evaluation_id, **models}
            kwargs.update({key: value for key, value in optional.items() if value is not None})
            if handle_code_generation(CompassClient, "analyze", kwargs, resolved_output_format, state):
                return
            try:
                response = state.typed_client(CompassClient).analyze(**kwargs)
            except CompassAgentNotFoundError as exc:
                raise click.ClickException(str(exc)) from None
            format_output(response, output_format=resolved_output_format)
            if name := response.data().get("name"):
                typer.echo(f"Watch it with: nemo jobs watch {name} --workspace {kwargs['workspace']}", err=True)

        analysis_app = create_typer_app(help="Manage periodic agent analysis opt-in state.")
        app.add_typer(analysis_app, name="analysis")

        @analysis_app.command("enable")
        @collect_warnings
        @handle_errors
        def enable_analysis(
            ctx: typer.Context,
            agent: str = typer.Option(
                ...,
                "--agent",
                help="Name of the agent to opt in to periodic analysis.",
            ),
            workspace: str | None = typer.Option(
                None,
                *WORKSPACE_FLAGS,
                help=workspace_help("Workspace the agent belongs to."),
            ),
            default_model: str | None = typer.Option(
                None,
                "--default-model",
                help="Model Entity ref for analysis work. Default: the configured default model.",
            ),
            fast_model: str | None = typer.Option(
                None,
                "--fast-model",
                help="Faster Model Entity ref Compass uses for part of its analysis. Default: the configured fast model.",
            ),
            output_format: EntityOutputFormatOption = None,
        ) -> None:
            """Enable periodic analysis for an agent."""
            state = cli_state(ctx)
            resolved_output_format = resolve_output_format(ctx, output_format)
            models = _analysis_models(default_model, fast_model)
            # Each periodic run is submitted with these, so the pair is stored in full.
            body = EnableAnalysisConfigRequest(
                default_model=models["default_model"], fast_model=models.get("fast_model", models["default_model"])
            )
            kwargs = {"workspace": resolve_cli_workspace(ctx, workspace), "agent": agent, "body": body}
            if handle_code_generation(CompassClient, "enable_analysis_config", kwargs, resolved_output_format, state):
                return
            response = state.typed_client(CompassClient).enable_analysis_config(**kwargs)
            format_output(response, output_format=resolved_output_format)

        @analysis_app.command("disable")
        @collect_warnings
        @handle_errors
        def disable_analysis(
            ctx: typer.Context,
            agent: str = typer.Option(
                ...,
                "--agent",
                help="Name of the agent to opt out of periodic analysis.",
            ),
            workspace: str | None = typer.Option(
                None,
                *WORKSPACE_FLAGS,
                help=workspace_help("Workspace the agent belongs to."),
            ),
            output_format: EntityOutputFormatOption = None,
        ) -> None:
            """Disable periodic analysis for an agent."""
            state = cli_state(ctx)
            resolved_output_format = resolve_output_format(ctx, output_format)
            kwargs = {"workspace": resolve_cli_workspace(ctx, workspace), "agent": agent}
            if handle_code_generation(CompassClient, "disable_analysis_config", kwargs, resolved_output_format, state):
                return
            response = state.typed_client(CompassClient).disable_analysis_config(**kwargs)
            format_output(response, output_format=resolved_output_format)

        @analysis_app.command("status")
        @collect_warnings
        @handle_errors
        def analysis_status(
            ctx: typer.Context,
            agent: str | None = typer.Option(
                None,
                "--agent",
                help="Optional agent name. Omit to list all analysis configs.",
            ),
            workspace: str | None = typer.Option(
                None,
                *WORKSPACE_FLAGS,
                help=workspace_help("Workspace to inspect."),
            ),
            page: Annotated[int, page_option(note="Ignored with --agent.")] = 1,
            page_size: Annotated[int, page_size_option(note="Ignored with --agent.")] = 100,
            all_pages: AllPagesOption = False,
            output_format: ListOutputFormatOption = None,
            no_truncate: NoTruncateOption = None,
            columns: OutputColumnsOption = None,
        ) -> None:
            """Show periodic analysis opt-in state."""
            state = cli_state(ctx)
            resolved_output_format = resolve_output_format(ctx, output_format)
            workspace = resolve_cli_workspace(ctx, workspace)
            if agent:
                kwargs: dict[str, Any] = {"workspace": workspace, "agent": agent}
                if handle_code_generation(CompassClient, "get_analysis_config", kwargs, resolved_output_format, state):
                    return
                response = state.typed_client(CompassClient).get_analysis_config(**kwargs)
                format_output(response, output_format=resolved_output_format)
                return

            check_output_columns_with_format(columns, resolved_output_format)
            kwargs = {
                "workspace": workspace,
                "query_params": _config_list_params(page=page, page_size=page_size, sort="-created_at", enabled=None),
            }
            if handle_code_generation(
                CompassClient,
                "list_analysis_configs",
                kwargs,
                resolved_output_format,
                state,
                result="all-pages" if all_pages else "list",
            ):
                return
            response = state.typed_client(CompassClient).list_analysis_configs(**kwargs)
            _print_list(
                state,
                collect_offset_pages(response, all_pages=all_pages),
                output_format=resolved_output_format,
                columns=columns,
                default_columns=_CONFIG_COLUMNS,
                no_truncate=no_truncate,
                all_pages=all_pages,
            )

        for entry_point in sorted(entry_points(group="nemo.compass.commands"), key=lambda item: item.name):
            app.add_typer(entry_point.load()(), name=entry_point.name)
        return app


def _print_list(
    state: CLIState,
    result: Any,
    *,
    output_format: ListOutputFormat,
    columns: str | None,
    default_columns: list[Column],
    no_truncate: bool | None,
    all_pages: bool,
) -> None:
    """Render one page (or all pages) of a list command, then warn if more pages remain."""
    output_columns: str | list[Column] = default_columns
    if columns is not None and columns.strip() != "default":
        output_columns = columns
    format_output(
        result,
        is_list=True,
        output_format=output_format,
        output_columns=output_columns,
        no_truncate=state.get_no_truncate(no_truncate),
        timestamp_format=state.get_timestamp_format(),
    )
    if not all_pages:
        warn_if_more_pages(result, PaginationType.PAGE_NUMBER)


def _analysis_models(default_model: str | None, fast_model: str | None) -> dict[str, str]:
    """Fill the models of a Compass run from the CLI config, as ``nemo agents execute`` does.

    The Platform and the SDK never read the operator's CLI config, so the CLI
    passes the models explicitly. Returns ``default_model``, and ``fast_model``
    when one is given or configured.
    """
    models = {"default_model": default_model, "fast_model": fast_model}
    given = {key: value for key, value in models.items() if value}
    for default in context_defaults(CompassContext.model_json_schema(), given):
        typer.echo(default.notice, err=True)
        models[default.key] = default.value
    if not models["default_model"]:
        raise click.ClickException(
            "No default model is configured. Run `nemo setup` and select agent models, or pass --default-model."
        )
    filled = {key: value for key, value in models.items() if value}
    for model in dict.fromkeys(filled.values()):
        if warning := model_warning(model):
            typer.echo(f"Warning: {warning}", err=True)
    return filled
