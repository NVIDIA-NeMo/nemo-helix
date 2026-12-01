# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Preflight checks. Each ``*_ok`` returns ``(ok, detail)``; :func:`run_checks` labels them.

The plugin checks only what it provisions itself (the venvs and the inference credential). The host tools a
war-game needs (the OpenShell CLI and gateway versions, Docker, garak) are checked by agent-hardener's own
``agent-hardener preflight``, so the two never disagree on a version or a rule.
"""

from __future__ import annotations

import os
import re
import subprocess
from subprocess import run
from typing import NamedTuple

import typer
from nemo_agent_hardener_plugin.config import (
    GARAK_PYTHON_ENVVAR,
    INFERENCE_API_KEY_ENVVAR,
    AgentHardenerConfig,
    read_env_file,
)

# The OpenShell gateway agent-hardener's `setup` registers for the defender control plane.
OPENSHELL_GATEWAY = "auto-defender"

# Each of agent-hardener's host probes is bounded on its side; this only catches a hung process.
PREFLIGHT_TIMEOUT_SECONDS = 120

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# `scheme://user:password@host` in an index URL — the credentials Artifactory embeds in its
# "Set Me Up" URLs. Group 1 keeps the scheme (and uv's optional `name=` prefix) intact.
_URL_CREDENTIALS = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")


class CheckResult(NamedTuple):
    """One preflight row. A NamedTuple so callers can unpack it or use named fields."""

    label: str
    ok: bool
    detail: str


def redact_index_url(index_url: str) -> str:
    """Mask ``user:password@`` credentials in an index URL before it is displayed.

    Artifactory's "Set Me Up" hands out URLs with the access token embedded, so an operator can
    legitimately end up with a secret inside ``index_url``. Printing that verbatim would leak it into
    terminal scrollback and any pasted ``doctor`` output.
    """
    return _URL_CREDENTIALS.sub(r"\1***:***@", index_url)


def venv_ok(config: AgentHardenerConfig) -> tuple[bool, str]:
    """True if agent-hardener's dedicated venv has been provisioned.

    Names the extra index when one is configured, so an operator debugging a wrong/missing build can
    see which registry `setup` resolved agent-hardener from without re-reading the config. Any embedded
    credentials are masked — see :func:`redact_index_url`.
    """
    source = f" (index: {redact_index_url(config.index_url)})" if config.index_url else ""
    if config.agent_hardener_bin.exists():
        return True, f"agent-hardener venv present at {config.venv_path}{source}."
    return False, f"agent-hardener venv missing at {config.venv_path}{source} — run `nemo agent-hardener setup`."


def garak_venv_ok(config: AgentHardenerConfig) -> tuple[bool, str]:
    """True if the dedicated garak venv (used by agent-hardener's agent_breaker) is provisioned."""
    if config.garak_python.exists():
        return True, f"garak venv present at {config.garak_venv_path}."
    return False, (f"garak venv missing at {config.garak_venv_path} — run `nemo agent-hardener setup`.")


def operator_env_ok(config: AgentHardenerConfig) -> tuple[bool, str]:
    """True if agent-hardener's own inference credential is resolvable (env or operator dotenv)."""
    if os.environ.get(INFERENCE_API_KEY_ENVVAR):
        return True, f"{INFERENCE_API_KEY_ENVVAR} set in the environment."
    if read_env_file(config.operator_env_file).get(INFERENCE_API_KEY_ENVVAR):
        return True, f"{INFERENCE_API_KEY_ENVVAR} present in {config.operator_env_file}."
    return False, (
        f"{INFERENCE_API_KEY_ENVVAR} not found — run `nemo agent-hardener setup` (or export {INFERENCE_API_KEY_ENVVAR})."
    )


def host_tools_ok(config: AgentHardenerConfig) -> tuple[bool, str]:
    """agent-hardener's own ``preflight``: the OpenShell CLI and gateway versions, Docker and garak."""
    if not config.agent_hardener_bin.exists():
        return False, "not checked: the agent-hardener venv is missing."
    try:
        proc = run(
            [str(config.agent_hardener_bin), "preflight"],
            capture_output=True,
            text=True,
            timeout=PREFLIGHT_TIMEOUT_SECONDS,
            check=False,
            env={**os.environ, GARAK_PYTHON_ENVVAR: str(config.garak_python)},
        )
    except subprocess.TimeoutExpired:
        return False, f"`agent-hardener preflight` timed out after {PREFLIGHT_TIMEOUT_SECONDS}s."
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not run `agent-hardener preflight`: {exc}"
    if proc.returncode == 0:
        return True, "OpenShell CLI and gateway, Docker and garak are ready."
    output = _ANSI.sub("", proc.stdout + proc.stderr)
    if "No such command" in output:
        return False, "the installed agent-hardener has no `preflight` command — run `nemo agent-hardener setup`."
    # Its own failure lines and fixes, without the trailing pointer to its log file.
    return False, "\n".join(line for line in output.strip().splitlines() if not line.strip().startswith("→ log:"))


def run_checks(config: AgentHardenerConfig) -> list[CheckResult]:
    """Run all preflight checks."""
    return [
        CheckResult("agent-hardener venv", *venv_ok(config)),
        CheckResult("garak venv", *garak_venv_ok(config)),
        CheckResult("inference credential", *operator_env_ok(config)),
        CheckResult("host tools", *host_tools_ok(config)),
    ]


def print_checks(checks: list[CheckResult]) -> None:
    for check in checks:
        mark = typer.style("✓", fg="green") if check.ok else typer.style("✗", fg="red")
        first, *rest = check.detail.splitlines() or [""]
        typer.echo(f"  {mark} {check.label}: {first}")
        for line in rest:
            typer.echo(f"      {line}")


def require_preflight(config: AgentHardenerConfig) -> None:
    """Gate init/run on preflight when sandbox is required."""
    if not config.require_sandbox:
        return
    checks = run_checks(config)
    if not all(check.ok for check in checks):
        typer.secho("Preflight failed:", fg="red")
        print_checks(checks)
        typer.secho("\nRun `nemo agent-hardener setup` first.", fg="yellow")
        raise typer.Exit(code=1)
