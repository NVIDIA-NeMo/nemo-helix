# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo insights import``: publish standalone Compass findings."""

from pathlib import Path
from typing import Annotated, ClassVar

import click
import typer
from nemo_compass_plugin.client import CompassClient
from nemo_compass_plugin.contracts.insights import InsightsFileError
from nemo_compass_plugin.insights_import import import_insights, load_import_records
from nemo_helix_plugin.cli import NemoCLI, create_typer_app
from nemo_helix_plugin.cli_error_handling import handle_errors
from nemo_helix_plugin.cli_options import ListOutputFormatOption, WorkspaceOption
from nemo_helix_plugin.cli_output import Column, format_output
from nemo_helix_plugin.cli_state import cli_state, resolve_cli_workspace, resolve_output_format
from nemo_helix_plugin.cli_warnings import collect_warnings


class InsightsCLI(NemoCLI):
    name: ClassVar[str] = "insights"
    description: ClassVar[str] = "Import and manage agent insights."

    def get_cli(self) -> typer.Typer:
        app = create_typer_app(help=self.description)

        @app.callback()
        def _root() -> None:
            """Manage insights."""

        @app.command("import")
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

        return app
