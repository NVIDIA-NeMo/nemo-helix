# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo evals sandbox-profiles``: the sandbox profiles a Kubernetes taskset run may name.

``list`` shows each profile's network rules and resource ceilings, so a user can choose one for
``runs submit --sandbox-profile`` without asking the operator.
"""

from __future__ import annotations

from collections.abc import Sequence

import click
import typer
from nemo_evals.api.sandbox_profile_schemas import SandboxProfile
from nemo_evals.sdk.resources import Evaluator
from nemo_helix_plugin.cli import create_typer_app
from nemo_helix_plugin.cli_error_handling import handle_errors
from nemo_helix_plugin.cli_options import ListOutputFormatOption, NoTruncateOption, WorkspaceOption
from nemo_helix_plugin.cli_output import Column, format_output
from nemo_helix_plugin.cli_state import cli_state, resolve_cli_workspace, resolve_output_format
from nemo_helix_plugin.cli_warnings import collect_warnings
from nemo_helix_plugin.client.client import NemoClient

RUNS_OFF = "Kubernetes taskset runs aren't configured in this deployment, so it offers no sandbox profiles."

_COLUMNS = [
    Column("name", "NAME"),
    Column("default", "DEFAULT"),
    Column("network", "NETWORK"),
    Column("max_cpus", "MAX CPUS"),
    Column("max_memory", "MAX MEMORY"),
    Column("max_storage", "MAX STORAGE"),
]
_TABLE_FORMATS = frozenset({"table", "markdown", "csv"})


def network_cell(profile: SandboxProfile) -> str:
    """The NETWORK cell: what a ``public`` task's sandbox may reach, the profile's ``egress_allow``.

    Hosts that are also in ``agent_channel`` (the platform API, which agents call their model through) are
    shown together as ``API``; the JSON and YAML outputs carry the hostnames.
    """
    channel = set(profile.agent_channel)
    others = [host for host in profile.egress_allow if host not in channel]
    if len(others) == len(profile.egress_allow):
        return ", ".join(others) or "none"
    return ", ".join(["API", *others]) if others else "API only"


def _megabytes(value: int | None) -> str:
    return "-" if value is None else f"{value} MB"


def table_rows(profiles: Sequence[SandboxProfile]) -> list[dict[str, str]]:
    """One row per profile for the table, markdown and CSV outputs; an unset ceiling is ``-``."""
    return [
        {
            "name": profile.name,
            "default": "yes" if profile.is_default else "",
            "network": network_cell(profile),
            "max_cpus": "-" if profile.max_cpus is None else str(profile.max_cpus),
            "max_memory": _megabytes(profile.max_memory_mb),
            "max_storage": _megabytes(profile.max_storage_mb),
        }
        for profile in profiles
    ]


def add_sandbox_profiles_commands(app: typer.Typer) -> None:
    """Register ``sandbox-profiles list`` under ``app``."""
    profiles_app = create_typer_app(help="Sandbox profiles for Harbor taskset runs on Kubernetes.")
    app.add_typer(profiles_app, name="sandbox-profiles")

    @profiles_app.command("list")
    @collect_warnings
    @handle_errors
    def list_(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: ListOutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
    ) -> None:
        """List the deployment's sandbox profiles: their network rules and resource ceilings.

        Pass a NAME to `nemo evals runs submit --sandbox-profile`; a run that names none gets the DEFAULT
        profile. NETWORK is what the sandbox of a task with public network access may reach, where API
        stands for the platform API hosts an agent calls its model through; everything else is denied.
        A task's own network policy can narrow that further. The JSON and YAML outputs carry every
        hostname. A ceiling shown as - is not set.
        """
        state = cli_state(ctx)
        resolved_output_format = resolve_output_format(ctx, output_format)
        if resolved_output_format == "code":
            raise click.UsageError("sandbox-profiles list has no --output-format code; use json or yaml.")
        evaluator = Evaluator.from_client(state.typed_client(NemoClient))
        profiles = evaluator.sandbox_profiles.list(workspace=resolve_cli_workspace(ctx, workspace))
        if resolved_output_format not in _TABLE_FORMATS:
            format_output(profiles, is_list=True, output_format=resolved_output_format)
            return
        if not profiles:
            typer.echo(RUNS_OFF, err=True)
            return
        format_output(
            table_rows(profiles),
            is_list=True,
            output_format=resolved_output_format,
            output_columns=_COLUMNS,
            no_truncate=state.get_no_truncate(no_truncate),
        )
