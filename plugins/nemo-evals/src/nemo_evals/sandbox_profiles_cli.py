# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo evals runs sandbox-profiles``: the sandbox profiles a Kubernetes taskset run may name.

``list`` shows each profile's network rules and resource ceilings, so a user can choose one for
``runs submit --sandbox-profile`` without asking the operator. ``network`` shows what each task of a
taskset would reach under one profile.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Annotated, Optional

import click
import typer
from nemo_evals.api.sandbox_profile_schemas import (
    HarborSandboxProfile,
    SandboxNetworkPreview,
    TaskSandbox,
    TaskSandboxNetwork,
)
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
    Column("runs_on", "RUNS ON"),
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
    """The NETWORK cell: the hosts a public task may reach, ``none``, or ``platform rules``.

    A profile on its platform's network rules has no hosts of its own to show, so it says whose rules apply.
    """
    if profile.platform_egress:
        return "platform rules"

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
            "runs_on": profile.backend or "opensandbox",
            "egress_check": profile.egress_verification or "-",
            "network": network_cell(profile),
            "max_cpus": "-" if profile.max_cpus is None else str(profile.max_cpus),
            "max_memory": _megabytes(profile.max_memory_mb),
            "max_storage": _megabytes(profile.max_storage_mb),
            "max_gpus": gpus_cell(profile),
        }
        for profile in profiles
    ]


_NETWORK_COLUMNS = [
    Column("tasks", "TASKS"),
    Column("task", "TASK"),
    Column("sandbox", "SANDBOX"),
    Column("mode", "MODE"),
    Column("allowed", "ALLOWED HOSTS"),
    Column("uncovered", "NOT COVERED"),
    Column("refused", "REFUSED"),
]

_REFUSAL_LABELS = {
    "uncovered_hosts": "hosts not covered",
    "unsupported_network_change": "network change",
}
_NAMED_TASKS = 5
"""How many refused tasks a note names before it stops."""

_SandboxLine = tuple[str, str, tuple[str, ...], tuple[str, ...]]
"""One table line of a task: its sandbox label, network mode, allowed hosts and uncovered hosts."""
_Outcome = tuple[tuple[_SandboxLine, ...], str]
"""What groups tasks into a row set: every sandbox line, and the REFUSED cell."""


def sandbox_label(sandbox: TaskSandbox) -> str:
    """The SANDBOX cell: ``agent`` or ``verifier``, with every step a shared verifier network belongs to."""
    return sandbox.sandbox + (f" ({', '.join(sandbox.steps)})" if sandbox.steps else "")


def refused_cell(task: TaskSandboxNetwork) -> str:
    """The REFUSED cell: ``-``, or each kind of reason the task's trials would be refused for."""
    labels = dict.fromkeys(_REFUSAL_LABELS[refusal.reason] for refusal in task.refusals)
    return ", ".join(labels) or "-"


def task_outcome(task: TaskSandboxNetwork) -> _Outcome:
    """A task's sandbox lines and its REFUSED cell; tasks with the same outcome share table rows."""
    lines = tuple(
        (sandbox_label(sandbox), sandbox.network_mode, tuple(sandbox.allowed_hosts), tuple(sandbox.uncovered_hosts))
        for sandbox in task.sandboxes
    )
    return lines, refused_cell(task)


def network_rows(tasks: Sequence[TaskSandboxNetwork]) -> list[dict[str, str]]:
    """Table rows for a preview: tasks that get the same network share a row, in first-seen order.

    TASK names the first such task and says how many more there are. A task with a separate verifier
    sandbox takes one row per sandbox. Tasks whose sandboxes match but whose REFUSED cells differ stay
    in separate rows, so a refused task never hides among ones that run.
    """
    groups: dict[_Outcome, list[TaskSandboxNetwork]] = {}
    for task in tasks:
        groups.setdefault(task_outcome(task), []).append(task)
    rows: list[dict[str, str]] = []
    for (lines, refused), members in groups.items():
        more = f" (+{len(members) - 1} more)" if len(members) > 1 else ""
        for sandbox, mode, allowed, uncovered in lines:
            rows.append(
                {
                    "tasks": str(len(members)),
                    "task": f"{members[0].task}{more}",
                    "sandbox": sandbox,
                    "mode": mode,
                    "allowed": ", ".join(allowed) or "none",
                    "uncovered": ", ".join(uncovered) or "-",
                    "refused": refused,
                }
            )
    return rows


def _named(tasks: Sequence[str]) -> str:
    return ", ".join(tasks[:_NAMED_TASKS]) + (", ..." if len(tasks) > _NAMED_TASKS else "")


def network_notes(preview: SandboxNetworkPreview, shown: Sequence[TaskSandboxNetwork]) -> list[str]:
    """What the table can't show: the profile and revision, the setup hosts, how far the rules are checked,
    and why each refused task would fail."""
    notes = [f"Profile {preview.profile}, taskset {preview.taskset}, egress check {preview.egress_verification}."]
    if preview.agent_setup_hosts:
        notes.append(
            "Also open only while the agent installs itself (not on an agent layer, or for an agent that installs nothing): "
            + ", ".join(preview.agent_setup_hosts)
        )
    if not preview.enforced:
        notes.append(
            "Egress check is off: these rules are sent to each sandbox but never read back. Treat them as unenforced."
        )
    elif preview.egress_verification == "default_action":
        notes.append(
            "Egress check is default_action: a sandbox that allows more hosts than ALLOWED HOSTS is only logged, "
            "so the list is what was requested, not a verified complete one."
        )
    uncovered = [task.task for task in shown if any(r.reason == "uncovered_hosts" for r in task.refusals)]
    if uncovered:
        notes.append(
            f"{len(uncovered)} task(s) ask for hosts this profile doesn't cover (NOT COVERED) and would fail: "
            + _named(uncovered)
        )
    changed = [task for task in shown if any(r.reason == "unsupported_network_change" for r in task.refusals)]
    if changed:
        notes.append(
            f"{len(changed)} task(s) ask a sandbox to change its network after it starts, which isn't "
            "supported, and would fail:"
        )
        for task in changed[:_NAMED_TASKS]:
            # Every reason of such a task, so hosts an override asks for show beside the change itself.
            notes.extend(f"  {task.task}: {refusal.detail}" for refusal in task.refusals)
        if len(changed) > _NAMED_TASKS:
            notes.append(f"  ... and {len(changed) - _NAMED_TASKS} more; --output-format json lists them all.")
    return notes


def add_sandbox_profiles_commands(runs: typer.Typer, client_factory: Callable[[], NemoClient]) -> None:
    """Register ``sandbox-profiles list`` and ``network`` under the ``runs`` group."""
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

        RUNS ON is where the profile's sandboxes run: opensandbox, the platform's OpenSandbox server, or
        the name of a sandbox backend. A backend runs a compose task's services only if its operator
        allowed helper containers on the profile.

        NETWORK is the profile's configured rule for tasks with public network access: the hosts their
        sandbox is allowed to reach, with everything else denied. It is not every host a sandbox can
        reach: a no-network task is allowed the profile's agent channel hosts instead, and an allowlist
        task its own hosts plus the agent channel. The JSON and YAML outputs list the agent channel.
        A profile shows "platform rules" when its sandboxes run under their platform's own network rules:
        only tasks with public network access run on it.
        A task's own network policy can narrow a profile's rules, never widen them.

        EGRESS CHECK is how those rules are checked on each sandbox. strict and default_action read
        the sandbox's policy back, and a trial fails if it can't be read or doesn't deny by default.
        strict also fails a trial if a requested rule is missing or the sandbox allows a host that
        wasn't requested; extra deny rules are accepted. default_action only logs those. off: the
        rules are still sent to the sandbox, but its policy is never read back, so nothing confirms
        the sandbox enforces them. Treat such a profile's rules as unenforced. A backend profile shows -:
        its backend applies the rules itself, and nothing reads them back.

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

    @profiles_app.command("network")
    @collect_warnings
    @handle_errors
    def network(
        ctx: typer.Context,
        profile: Annotated[str, typer.Argument(help="Sandbox profile name, from `sandbox-profiles list`.")],
        taskset: Annotated[
            str,
            typer.Option("--taskset", help="Stored Harbor taskset: name or workspace/name, optionally #revision."),
        ],
        task: Annotated[
            Optional[str],
            typer.Option("--task", help="Show only this task of the taskset: its name or workspace/name."),
        ] = None,
        workspace: WorkspaceOption = None,
        output_format: _OutputFormatOption = None,
        no_truncate: NoTruncateOption = None,
    ) -> None:
        """Show the network each task of a taskset would get under a sandbox profile, before a run.

        `sandbox-profiles list` shows a profile's configured rules. What a task's sandbox may reach
        also depends on the network mode in its task.toml, and this command combines the two the
        way task Jobs do: a public task gets the profile's hosts, an allowlist task its own hosts
        plus the profile's agent channel, and a no-network task the agent channel only.

        Tasks that get the same network share a row: TASKS is how many, TASK names the first.
        SANDBOX is agent for the sandbox the agent and, usually, the verifier run in. A task whose
        verifier has its own environment has a verifier row too, naming its steps for a multi-step
        task. Each sandbox keeps one network from start to finish. ALLOWED HOSTS is everything
        requested for the sandbox; none means no host.

        REFUSED says why a task's trials would fail, and the lines above the table give the detail:
        "hosts not covered" when an allowlist task asks for hosts the profile doesn't cover, which
        NOT COVERED lists; "network change" when task.toml gives the agent's run or the verifier a
        different network than its sandbox starts with, which a sandbox can't do after it starts.
        Pick another profile, fix the task, or ask your operator. Submit does not check either.
        A task with - under REFUSED passes these network checks only: it can still fail to run for
        other reasons, such as its image build.

        Host names only: each sandbox also denies private address ranges, except addresses the
        profile allows and the cluster's DNS resolver addresses, which aren't listed, so the
        preview doesn't show which private addresses a sandbox can reach. The one exception is a no-network
        task under a profile with no agent channel: its sandbox is denied everything. The JSON
        and YAML outputs list every task, sandbox and refusal separately.
        """
        state = cli_state(ctx)
        resolved_output_format = resolve_output_format(ctx, output_format)
        if resolved_output_format == "code":
            raise click.UsageError(
                "runs sandbox-profiles network has no code output; pass --output-format json or yaml."
            )
        evaluator = Evaluator.from_client(client_factory())
        preview = evaluator.taskset_runs.sandbox_profiles.network(
            profile, taskset=taskset, workspace=resolve_cli_workspace(ctx, workspace)
        )
        shown = preview.tasks
        if task is not None:
            shown = [item for item in preview.tasks if task in (item.task, item.task.split("/", 1)[-1])]
            if not shown:
                raise click.UsageError(f"taskset {preview.taskset} has no task {task!r}")
            preview = preview.model_copy(update={"tasks": shown})
        if resolved_output_format not in _TABLE_FORMATS:
            format_output(preview, is_list=False, output_format=resolved_output_format)
            return
        for note in network_notes(preview, shown):
            typer.echo(note, err=True)
        format_output(
            network_rows(shown),
            is_list=True,
            output_format=resolved_output_format,
            output_columns=_NETWORK_COLUMNS,
            no_truncate=state.get_no_truncate(no_truncate),
        )
