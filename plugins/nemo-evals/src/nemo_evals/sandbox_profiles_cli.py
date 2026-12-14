# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo evals runs sandbox-profiles``: the sandbox profiles a Kubernetes taskset run may name.

``list`` shows each profile's network rules and resource ceilings, so a user can choose one for
``runs submit --sandbox-profile`` without asking the operator.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Annotated, Optional

import click
import typer
from nemo_evals.api.sandbox_profile_schemas import HarborSandboxProfile
from nemo_evals.sdk.resources import Evaluator
from nemo_helix_plugin.cli import create_typer_app
from nemo_helix_plugin.cli_error_handling import handle_errors
from nemo_helix_plugin.cli_options import OUTPUT_FORMAT_FLAGS, NoTruncateOption, OutputFormat, WorkspaceOption
from nemo_helix_plugin.cli_output import Column, format_output
from nemo_helix_plugin.cli_state import cli_state, resolve_cli_workspace, resolve_output_format
from nemo_helix_plugin.cli_warnings import collect_warnings
from nemo_helix_plugin.client.client import NemoClient

RUNS_OFF = "Kubernetes taskset runs aren't configured in this deployment, so it offers no sandbox profiles."

# The shared list option without ``code``: the listing is an SDK resource method, not a typed client
# method the snippet generator can name.
_OutputFormatOption = Annotated[
    Optional[OutputFormat],
    typer.Option(
        *OUTPUT_FORMAT_FLAGS,
        show_choices=True,
        help="Output format for the list of results.",
        rich_help_panel="Output Options",
    ),
]

_COLUMNS = [
    Column("name", "NAME"),
    Column("default", "DEFAULT"),
    Column("access", "ACCESS"),
    # Its own short column, ahead of the hosts: the table clips a long NETWORK cell.
    Column("egress_check", "EGRESS CHECK"),
    Column("network", "NETWORK"),
    Column("max_cpus", "MAX CPUS"),
    Column("max_memory", "MAX MEMORY"),
    Column("max_storage", "MAX STORAGE"),
    Column("max_gpus", "MAX GPUS"),
]
_TABLE_FORMATS = frozenset({"table", "markdown", "csv"})


def network_cell(profile: HarborSandboxProfile) -> str:
    """The NETWORK cell: the profile's configured ``egress_allow`` hosts, the rule for public tasks, or ``none``."""
    return ", ".join(profile.egress_allow) or "none"


def access_cell(profile: HarborSandboxProfile) -> str:
    """The ACCESS cell: ``open`` for a profile anyone may use, else whether the caller was granted it."""
    if not profile.restricted:
        return "open"
    return "restricted (granted)" if profile.can_use else "restricted (no access)"


def gpus_cell(profile: HarborSandboxProfile) -> str:
    """The MAX GPUS cell: the GPU ceiling, then the types the profile offers when it lists any."""
    if not profile.max_gpus or not profile.gpu_types:
        return str(profile.max_gpus)
    return f"{profile.max_gpus} ({', '.join(profile.gpu_types)})"


def _megabytes(value: int | None) -> str:
    return "-" if value is None else f"{value} MB"


def table_rows(profiles: Sequence[HarborSandboxProfile]) -> list[dict[str, str]]:
    """One row per profile for the table, markdown and CSV outputs; an unset ceiling is ``-``.

    No cell is empty: the table prints an empty cell as ``-`` with ``--no-truncate`` and as blank without.
    """
    return [
        {
            "name": profile.name,
            "default": "yes" if profile.is_default else "no",
            "access": access_cell(profile),
            "egress_check": profile.egress_verification,
            "network": network_cell(profile),
            "max_cpus": "-" if profile.max_cpus is None else str(profile.max_cpus),
            "max_memory": _megabytes(profile.max_memory_mb),
            "max_storage": _megabytes(profile.max_storage_mb),
            "max_gpus": gpus_cell(profile),
        }
        for profile in profiles
    ]


def add_sandbox_profiles_commands(runs: typer.Typer, client_factory: Callable[[], NemoClient]) -> None:
    """Register ``sandbox-profiles list`` under the ``runs`` group."""
    profiles_app = create_typer_app(help="Sandbox profiles for Harbor taskset runs on Kubernetes.")
    runs.add_typer(profiles_app, name="sandbox-profiles")

    @profiles_app.command("list")
    @collect_warnings
    @handle_errors
    def list_(
        ctx: typer.Context,
        workspace: WorkspaceOption = None,
        output_format: _OutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
    ) -> None:
        """List the deployment's sandbox profiles: their network rules and resource ceilings.

        Pass a NAME to `nemo evals runs submit --sandbox-profile <PROFILE_NAME>`; a run that names none
        gets the DEFAULT profile.

        ACCESS is open for a profile any caller who can submit runs may use. A restricted profile
        needs a grant from a workspace admin: "restricted (granted)" means you may submit with it
        in this workspace, "restricted (no access)" means a submit with it is refused with 403
        restricted_sandbox_profile. Ask a workspace admin for the EvalsRestrictedSandbox role.

        NETWORK is the profile's configured rule for tasks with public network access: the hosts their
        sandbox is allowed to reach, with everything else denied. It is not every host a sandbox can
        reach: a no-network task is allowed the profile's agent channel hosts instead, and an allowlist
        task its own hosts plus the agent channel. The JSON and YAML outputs list the agent channel.
        A task's own network policy can narrow a profile's rules, never widen them.

        EGRESS CHECK is how those rules are checked on each sandbox. strict and default_action read
        the sandbox's policy back, and a trial fails if it can't be read or doesn't deny by default.
        strict also fails a trial if a requested rule is missing or the sandbox allows a host that
        wasn't requested; extra deny rules are accepted. default_action only logs those. off: the
        rules are still sent to the sandbox, but its policy is never read back, so nothing confirms
        the sandbox enforces them. Treat such a profile's rules as unenforced.

        MAX STORAGE is the most a run may request with --storage-mb. A ceiling shown as - is not set.
        MAX GPUS is the most GPUs a task's sandbox may ask for, with the GPU types the profile offers;
        0 means the profile refuses GPU tasks.

        The JSON and YAML outputs also list the hosts the profile configures for agent setup
        (agent_setup_egress) and how long a sandbox may live (max_sandbox_lifetime_s). The setup
        hosts are opened only while an agent installs itself in the sandbox: not when the agent is
        already installed on the task's image, and not when EGRESS CHECK is off.
        """
        state = cli_state(ctx)
        resolved_output_format = resolve_output_format(ctx, output_format)
        if resolved_output_format == "code":
            raise click.UsageError("runs sandbox-profiles list has no code output; pass --output-format json or yaml.")
        evaluator = Evaluator.from_client(client_factory())
        profiles = evaluator.taskset_runs.sandbox_profiles.list(workspace=resolve_cli_workspace(ctx, workspace))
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
