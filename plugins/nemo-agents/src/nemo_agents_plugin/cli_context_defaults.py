# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fill ``x-helix-default`` context hints on ``nemo agents execute``.

A ``nemo agents execute`` whose ``--spec`` context omits a hinted property,
such as a model, runs with the value from the CLI's configuration (see
:mod:`nemo_helix_plugin.agents.context_defaults`).

The generated ``execute`` command is kept as is; only its ``--spec`` input is
amended before the command builds the job spec from it.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from typing import Any

import click
import typer
from nemo_helix_plugin._spec_flags import deep_merge
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.context_defaults import context_defaults
from nemo_helix_plugin.cli_state import resolve_cli_workspace, shared_cli_client
from nemo_helix_plugin.jobs._cli_options import load_spec_file
from nemo_helix_plugin.refs import parse_entity_ref

logger = logging.getLogger(__name__)


def fill_context_defaults_on_submit(group: typer.Typer) -> None:
    """Wrap *group*'s generated submit callback so it fills hinted context defaults first.

    The wrapper keeps the generated callback's signature (``functools.wraps``),
    so Typer builds exactly the same flags.
    """
    callback_info = group.registered_callback
    original = callback_info.callback if callback_info is not None else None
    if callback_info is None or original is None:
        raise RuntimeError("missing generated execute submit callback to wrap")

    @functools.wraps(original)
    def submit(*args: Any, **kwargs: Any) -> Any:
        typer_ctx = kwargs.get("typer_ctx", args[0] if args else None)
        # Typer hands commands a click.Context (an NhxContext under `nemo`), never a
        # typer.Context, which is only an annotation marker. Check the base class.
        if isinstance(typer_ctx, click.Context) and typer_ctx.invoked_subcommand is None:
            kwargs["spec"] = spec_with_context_defaults(typer_ctx, kwargs, get_agent=_get_agent_context_schema)
        return original(*args, **kwargs)

    callback_info.callback = submit


def spec_with_context_defaults(
    typer_ctx: typer.Context,
    kwargs: dict[str, Any],
    *,
    get_agent: Callable[[str, str], dict[str, Any] | None],
) -> str:
    """Return the submit's ``--spec`` JSON with hinted context defaults added.

    Only properties the caller left out of both ``--spec-file`` and ``--spec``
    are added, so an explicit value always wins. Anything this cannot work out
    (no agent ref, an agent it cannot read, malformed input) leaves ``--spec``
    as it was: the generated command and the server report those properly.
    *get_agent* returns an agent's ``context_schema`` given ``(workspace, name)``.
    """
    spec_str = kwargs.get("spec") or "{}"
    # The deprecated ``--config`` / ``--config-file`` aliases replace --spec outright; leave them alone.
    if kwargs.get("config") is not None or kwargs.get("config_file") is not None:
        return spec_str
    try:
        overlay = json.loads(spec_str)
        base = load_spec_file(kwargs["spec_file"]) if kwargs.get("spec_file") is not None else {}
    except (OSError, ValueError):
        return spec_str
    if not isinstance(overlay, dict) or not isinstance(base, dict):
        return spec_str
    merged = deep_merge(base, overlay)

    agent = kwargs.get("agent") if isinstance(kwargs.get("agent"), str) else merged.get("agent")
    if not isinstance(agent, str) or agent.lstrip().startswith("{"):
        return spec_str
    context = merged.get("context", {})
    if not isinstance(context, dict):
        return spec_str

    workspace = resolve_cli_workspace(typer_ctx, kwargs.get("workspace"))
    try:
        ref = parse_entity_ref(agent, default_workspace=workspace)
    except ValueError:
        return spec_str
    filled = context_defaults(get_agent(ref.workspace, ref.name), context)
    if not filled:
        return spec_str
    for default in filled:
        typer.echo(default.notice, err=True)
    return json.dumps(deep_merge(overlay, {"context": {default.key: default.value for default in filled}}))


def _get_agent_context_schema(workspace: str, name: str) -> dict[str, Any] | None:
    try:
        agent = shared_cli_client(AgentsClient).get_agent(workspace=workspace, name=name).data()
    except Exception:
        logger.debug("Could not read agent %s/%s to fill its context defaults.", workspace, name, exc_info=True)
        return None
    return agent.context_schema
