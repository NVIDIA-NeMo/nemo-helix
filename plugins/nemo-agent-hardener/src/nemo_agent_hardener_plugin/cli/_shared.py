# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Preamble and option parsing shared by the ``nemo agent-hardener`` command modules.

Kept in one place so "which commands gate on host readiness" and "what counts as a valid preset"
are each one decision rather than one per command module.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import ParamSpec, TypeVar, get_args

import httpx
import typer
from nemo_agent_hardener_plugin.cli import checks
from nemo_agent_hardener_plugin.cli.client import platform_client
from nemo_agent_hardener_plugin.config import AgentHardenerConfig
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.jobs.errors import AgentHardenerRunError
from nemo_agent_hardener_plugin.jobs.manifest import DEFENDER_ENTRIES
from nemo_agent_hardener_plugin.model_config import (
    ANALYSIS_DEFAULT_BASE_URL,
    ATTACK_DEFAULT_BASE_URL,
    SAFETY_DEFAULT_BASE_URL,
    ModelChoice,
    effective_safety,
)
from nemo_agent_hardener_plugin.sdk import AgentHardenerPluginResource
from nemo_helix_ext.cli.core.waiters import wait_for_platform_job
from nemo_helix_plugin.agent_hardener.types import JsonMap, JsonValue, ToolChainConfig
from nemo_helix_plugin.cli_error_handling import REMOTE_ERROR_EXIT_CODE, handle_errors
from nemo_helix_plugin.cli_errors import print_http_request_error, print_http_status_error
from nemo_helix_plugin.client.adapter import SyncHelixClient, client_from_platform
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from pydantic import TypeAdapter, ValidationError

# The entity's own Literal is the single source of truth for the valid presets.
ATTACK_INTENSITIES: tuple[str, ...] = get_args(AgentHardenerManifest.model_fields["attack_intensity"].annotation)
# A war-game job can run as long as its garak scan, which is capped at 2h.
JOB_WAIT_TIMEOUT_S = 7200

P = ParamSpec("P")
R = TypeVar("R")


@dataclass(frozen=True)
class CommandContext:
    """Resolved preamble every SDK-backed command needs."""

    config: AgentHardenerConfig
    sdk: SyncHelixClient
    agent_hardener: AgentHardenerPluginResource
    workspace: str


def require_host_preflight(
    config: AgentHardenerConfig, agent_hardener: AgentHardenerPluginResource, *, workspace: str
) -> None:
    """Check this host's venvs, Docker and gateway, unless the deployment runs war-games in its task image."""
    if not agent_hardener.runs_in_containers(workspace=workspace):
        checks.require_preflight(config)


def war_games_run_in_containers(config: AgentHardenerConfig) -> bool | None:
    """Whether the deployment runs war-games in its task image, leaving this host's tools unused.

    None when the platform cannot be asked (not running, or unreachable).
    """
    try:
        return AgentHardenerPluginResource(platform_client()).runs_in_containers(workspace=config.default_workspace)
    except (NemoClientError, httpx.HTTPError):
        return None


def command_context(workspace: str | None, *, preflight: bool = True) -> CommandContext:
    """Shared command preamble: config, host preflight, SDK client, resolved workspace.

    Making *preflight* an explicit argument keeps the "which commands gate on host readiness"
    policy one decision instead of one per command.
    """
    config = AgentHardenerConfig.get()
    sdk = platform_client()
    agent_hardener = AgentHardenerPluginResource(sdk)
    workspace = workspace or config.default_workspace
    if preflight:
        require_host_preflight(config, agent_hardener, workspace=workspace)
    return CommandContext(config=config, sdk=sdk, agent_hardener=agent_hardener, workspace=workspace)


def wait_for_job(sdk: SyncHelixClient, workspace: str, job_name: str) -> bool:
    """Follow a submitted platform job to its end; True only if it completed.

    Uses the platform Jobs API (same waiter as ``nemo jobs create --wait``), so local and k8s behave alike.
    """
    jobs = client_from_platform(sdk, JobsClient)
    if wait_for_platform_job(jobs, job_name, workspace=workspace, timeout=JOB_WAIT_TIMEOUT_S):
        return True
    # The waiter already said how it ended (timeout / terminal status); this adds the job's own cause.
    error = jobs.get_job(name=job_name, workspace=workspace).data().error_details or {}
    if error.get("message"):
        _print_failure(f"Job failed: {error['message']}", error.get("remediation"))
    return False


class JobOutcome(Enum):
    """How following a submitted job ended, as the CLI exit code a script can tell apart."""

    COMPLETED = 0
    FAILED = 1
    # EX_TEMPFAIL: the job is still running; stopping the watch says nothing about its result.
    DETACHED = 75


def follow_job(sdk: SyncHelixClient, workspace: str, job_name: str) -> JobOutcome:
    """Wait for a submitted job like :func:`wait_for_job`; Ctrl-C or the wait deadline detaches, leaving it running."""
    typer.echo(f"Running as job {job_name}: Studio's Jobs page shows it. Ctrl-C stops following, not the job.")
    try:
        if wait_for_job(sdk, workspace, job_name):
            return JobOutcome.COMPLETED
    except KeyboardInterrupt:
        typer.echo("")
        _echo_detached(workspace, job_name)
        return JobOutcome.DETACHED
    # The waiter also gives up at its deadline, which says nothing about how the job is doing.
    status = client_from_platform(sdk, JobsClient).get_job_status(name=job_name, workspace=workspace).data().status
    if status == HelixJobStatus.COMPLETED:
        return JobOutcome.COMPLETED
    if not status.is_terminal():
        _echo_detached(workspace, job_name)
        return JobOutcome.DETACHED
    return JobOutcome.FAILED


def _echo_detached(workspace: str, job_name: str) -> None:
    typer.echo(
        f"Stopped following. Job {job_name} keeps running: `nemo jobs get {job_name} --workspace {workspace}` "
        f"shows it, and `nemo agent-hardener status` lists the run."
    )


def api_errors(command: Callable[P, R]) -> Callable[P, R]:
    """Turn a command's API or classified run failure into its message and a non-zero exit, no traceback.

    Built on the CLI-wide ``handle_errors``, which covers the typed-client errors (exit 3). Two failures it
    does not know are mapped here: job submission posts with raw httpx (``NemoJobScheduler.submit_remote``),
    and local pre-checks raise :class:`AgentHardenerRunError`, whose remediation is worth showing.
    """
    action = getattr(command, "__name__", "command").replace("_", "-")

    @functools.wraps(command)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return command(*args, **kwargs)
        except AgentHardenerRunError as exc:
            _print_failure(f"Error: {exc}", exc.remediation)
            raise typer.Exit(code=1) from exc
        except httpx.HTTPStatusError as exc:
            print_http_status_error(exc, action=action)
            raise typer.Exit(code=REMOTE_ERROR_EXIT_CODE) from exc
        except httpx.RequestError as exc:
            print_http_request_error(exc, action=action)
            raise typer.Exit(code=REMOTE_ERROR_EXIT_CODE) from exc

    return handle_errors(guarded)


def _print_failure(message: str, remediation: object = None) -> None:
    typer.secho(message, fg="red")
    if remediation:
        typer.echo(f"Fix: {remediation}")


def parse_env_pairs(pairs: list[str]) -> dict[str, str]:
    """Parse repeated ``KEY=VALUE`` flags into a dict, failing loudly on a malformed pair."""
    env: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            typer.secho(f"Error: --env expects KEY=VALUE, got {pair!r}.", fg="red")
            raise typer.Exit(code=1)
        env[key] = value
    return env


def json_string_list(value: JsonValue | None) -> list[str]:
    """Return only string entries from a JSON value that is expected to be a list."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def json_mapping(value: JsonValue | None) -> JsonMap:
    """Return a JSON object value, or an empty mapping for any other JSON value."""
    if isinstance(value, dict):
        return value
    return {}


def validated_intensity(value: str | None) -> str | None:
    """Reject an unknown attacker preset, which the job would otherwise read as ``standard``.

    Validated against the entity's own Literal, not ``INTENSITY_GARAK``: that dict holds only the presets
    that emit a ``garak:`` block, so ``standard`` — a legal value meaning "leave agent-hardener's defaults" —
    is deliberately absent from it.
    """
    if value is None:
        return None
    if value not in ATTACK_INTENSITIES:
        choices = ", ".join(ATTACK_INTENSITIES)
        typer.secho(f"Error: --attack-intensity must be one of {choices}; got {value!r}.", fg="red")
        raise typer.Exit(code=1)
    return value


def read_toolchain_config(path: Path | None) -> str | None:
    """The recon YAML in *path*, checked here so a bad file is named before anything is submitted."""
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("the file is empty")
        return TypeAdapter(ToolChainConfig).validate_python(text)
    except ValidationError as exc:
        reason = exc.errors()[0]["msg"].removeprefix("Value error, ")
    except (OSError, ValueError) as exc:
        reason = str(exc)
    typer.secho(f"Error: cannot use --toolchain-config {path}: {reason}.", fg="red")
    raise typer.Exit(code=1)


def models_from_flags(
    *,
    attack_model: str | None = None,
    attack_base_url: str | None = None,
    attack_key_secret: str | None = None,
    analysis_model: str | None = None,
    analysis_base_url: str | None = None,
    analysis_key_secret: str | None = None,
    safety_model: str | None = None,
    safety_base_url: str | None = None,
    safety_key_secret: str | None = None,
) -> dict[str, dict[str, str]] | None:
    """Collect the per-group model flags into a ``WarGameModels`` payload, or ``None`` if none were given.

    Only the fields the user actually set appear, so an omitted flag leaves that group's stored value (or
    agent-hardener's built-in default) in force.
    """
    groups = {
        "attack": {"model": attack_model, "base_url": attack_base_url, "api_key_secret": attack_key_secret},
        "analysis": {"model": analysis_model, "base_url": analysis_base_url, "api_key_secret": analysis_key_secret},
        "safety": {"model": safety_model, "base_url": safety_base_url, "api_key_secret": safety_key_secret},
    }
    chosen = {
        group: {field: value for field, value in fields.items() if value is not None}
        for group, fields in groups.items()
    }
    selected = {group: fields for group, fields in chosen.items() if fields}
    return selected or None


def preflight_models(ctx: CommandContext, chosen: dict[str, dict[str, str]], stored: JsonMap | None = None) -> None:
    """Reject an unreachable model before it is stored, using the same probe Studio's "Test connection" runs.

    A stored default is only exercised when someone later launches a run — possibly days later, possibly
    someone else — so an unreachable one is discovered far from where it was set. The run itself preflights
    too (``jobs.run._preflight_models``); this is the earlier, cheaper failure.

    Delegates to ``POST /model-config/validate`` rather than probing locally, so the CLI, Studio's "Test
    connection", and the run all share one probe and one credential-resolution rule. Each group is probed as
    the run will use it: merged over the *stored* models, on its own default endpoint, with safety falling
    back to the analysis endpoint and key.
    """
    endpoints = {
        "attack": ATTACK_DEFAULT_BASE_URL,
        "analysis": ANALYSIS_DEFAULT_BASE_URL,
        "safety": SAFETY_DEFAULT_BASE_URL,
    }
    effective = merge_models(stored, chosen)
    analysis = ModelChoice.model_validate(effective.get("analysis", {}))
    groups = set(chosen)
    if "analysis" in chosen and effective.get("safety"):
        groups.add("safety")  # a stored safety choice inherits the analysis endpoint and key
    for group in (g for g in endpoints if g in groups):
        fields = effective[group]
        if group == "safety":
            safety = effective_safety(ModelChoice.model_validate(fields), analysis)
            fields = safety.model_dump(exclude_none=True) if safety else {}
        if not (fields.get("model") or fields.get("base_url")):
            continue
        base_url = fields.get("base_url") or endpoints[group]
        try:
            verdict = ctx.agent_hardener.manifests.validate_model(
                workspace=ctx.workspace,
                model=fields.get("model"),
                base_url=base_url,
                api_key_secret=fields.get("api_key_secret"),
            )
        except Exception as exc:  # the check is best-effort; never block a write on the checker itself
            typer.secho(f"  ! could not verify the {group} model ({exc}); storing it unchecked.", fg="yellow")
            continue
        if verdict.get("ok"):
            continue
        if verdict.get("reason") == "provider_error":
            # The key was accepted and the provider is busy (429/5xx); the run waits that out, as submit does.
            typer.secho(f"  ! the {group} model endpoint is busy ({verdict.get('detail')}); storing it.", fg="yellow")
            continue
        available = ", ".join(json_string_list(verdict.get("available"))[:10]) or "none"
        typer.secho(
            f"Error: the {group} model {fields.get('model')!r} is not usable at {base_url} "
            f"({verdict.get('reason') or 'unknown'}: {verdict.get('detail') or 'no detail'}).\n"
            f"Models these credentials can reach: {available}",
            fg="red",
        )
        raise typer.Exit(code=1)


def merge_models(stored: JsonMap | None, chosen: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """Overlay *chosen* onto the manifest's stored models, field by field within each group.

    ``PATCH /manifests`` replaces ``models`` wholesale, so setting one group without merging first would
    silently clear the others. Studio never hits this (its "save as default" always sends every group);
    a CLI flag naturally sets one thing at a time, so the merge happens here.
    """
    merged: dict[str, dict[str, str]] = {}
    for group, fields in (stored or {}).items():
        if isinstance(fields, dict):
            merged[group] = {str(field): value for field, value in fields.items() if isinstance(value, str)}
    for group, fields in chosen.items():
        merged[group] = {**merged.get(group, {}), **fields}
    return merged


def validated_defenders(values: list[str]) -> list[str] | None:
    """Reject unknown defender keys, which the job would otherwise read as 'use every default'."""
    if not values:
        return None
    unknown = [value for value in values if value not in DEFENDER_ENTRIES]
    if unknown:
        choices = ", ".join(sorted(DEFENDER_ENTRIES))
        typer.secho(f"Error: unknown defender {', '.join(unknown)!r}; choose from {choices}.", fg="red")
        raise typer.Exit(code=1)
    return list(values)
