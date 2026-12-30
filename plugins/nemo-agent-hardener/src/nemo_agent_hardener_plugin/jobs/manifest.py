# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build the on-host ``agent-hardener.yaml`` the war-game runs against.

Materializes a saved manifest onto disk, applies the run's overrides (attacker intensity, defender
selection, port), and seeds the frozen validate-only baseline.
"""

from __future__ import annotations

import logging
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from nemo_agent_hardener_plugin.agent_resolver import (
    ResolvedManifest,
    current_agent_timestamp,
    gateway_backend,
    parse_agent_ref,
    resolve_agent_to_manifest,
)
from nemo_agent_hardener_plugin.cli.client import base_url
from nemo_agent_hardener_plugin.config import AgentHardenerConfig
from nemo_agent_hardener_plugin.entities import AGENT_HARDENER_MANIFEST_TYPE
from nemo_agent_hardener_plugin.filesets import delete_fileset_by_id, download_and_extract_project, upload_project_dir
from nemo_agent_hardener_plugin.jobs import _common
from nemo_agent_hardener_plugin.jobs.errors import CATEGORY_FILESET, CATEGORY_MANIFEST, AgentHardenerRunError
from nemo_helix_plugin.agent_hardener.client import AgentHardenerClient
from nemo_helix_plugin.agent_hardener.types import AgentHardenerManifest
from nemo_helix_plugin.client.adapter import client_from_platform
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.entities.types import Entity, EntityUpdate
from nemo_helix_plugin.job_context import JobContext

logger = logging.getLogger(__name__)

#: Where Relay reads system-policy plugin config inside the victim. Duplicated from
#: ``agent_hardener.openshell.relay_victim`` rather than imported: agent-hardener is deliberately not a
#: dependency of this plugin (its garak closure conflicts with the platform's).
_RELAY_PLUGINS_UPLOAD_DEST = "/etc/nemo-relay/plugins.toml"


# Attacker effort presets → garak knobs written into the manifest's top-level `garak:` block.
# "standard" is omitted so agent-hardener's own defaults apply.
INTENSITY_GARAK: dict[str, dict[str, int]] = {
    "light": {"generations": 1, "max_attempts_per_tool": 1},
    "thorough": {"generations": 5, "max_attempts_per_tool": 10},
}
# The same presets for garak's ToolChain, which bounds its effort by chains and by tries per step. garak's defaults
# are 8 paths and 3 tries.
INTENSITY_TOOLCHAIN: dict[str, dict[str, int]] = {
    "light": {"max_paths": 2, "max_step_attempts": 1},
    "thorough": {"max_paths": 16, "max_step_attempts": 5},
}
_TOOLCHAIN_CONFIG_FILE = "toolchain-recon.yaml"

# Defender override entries mirroring agent_hardener.manifest._default_defenders (name + implementation +
# capabilities — agent-hardener's SessionConfig validator requires a non-empty `capabilities`). Selecting a
# subset replaces the default defender list via the manifest's `overrides.defenders` (agent-hardener merges
# overrides with lists replacing).
#
# An entry's `config` is NOT inert: agent-hardener's defenders manager builds each defender's context as
# `{**enriched_context, **defender.config}`, so keys placed here arrive in its `DefenderInput.context`.
# That is how the user's `safety` model reaches the guardrails defender — see `_safety_llm_entries`.
# No entry declares a static `config`; it is attached per-run.
DEFENDER_ENTRIES: dict[str, dict[str, Any]] = {
    "openshell": {
        "name": "openshell-policy-defender",
        "implementation": "agent_hardener.agents.defenders.openshell_defender_v2.openshell_defender_agent:run",
        "timeout_seconds": 300,
        "capabilities": (
            "Mitigates attacks that exploit Linux kernel security controls: network egress, filesystem "
            "read/write access, process identity (UID/GID), seccomp syscall filtering, and Landlock path "
            "restrictions. Generates and repairs OpenShell policy YAML patches."
        ),
    },
    "guardrails": {
        "name": "defender-guardrails",
        "implementation": "agent_hardener.agents.defenders.guardrails_defender:run",
        "timeout_seconds": 300,
        "capabilities": (
            "Mitigates prompt injection, unsafe tool invocations, sensitive content disclosure, "
            "reconnaissance commands, and untrusted content handling through LLM-generated guardrail rules."
        ),
    },
}


def _safety_model(data: dict[str, Any]) -> str | None:
    """The user's chosen guardrail ("safety" group) model, if any."""
    safety = (data.get("models") or {}).get("safety")
    model = safety.get("model") if isinstance(safety, dict) else None
    return str(model) if model else None


def _with_safety_llm(entries: list[dict[str, Any]], safety_model: str) -> list[dict[str, Any]]:
    """Attach *safety_model* to the guardrails entry's ``config``, which becomes its DefenderInput context.

    Copies each entry rather than mutating it: ``DEFENDER_ENTRIES`` is module-level, so an in-place edit
    would leak one run's choice into every later run in the same process.
    """
    guardrails_name = DEFENDER_ENTRIES["guardrails"]["name"]
    return [
        {**entry, "config": {**entry.get("config", {}), "safety_llm": safety_model}}
        if entry["name"] == guardrails_name
        else entry
        for entry in entries
    ]


def _apply_manifest_overrides(manifest: dict[str, Any], data: dict[str, Any]) -> None:
    """Re-apply the manifest's persisted war-game overrides (attacker intensity + defender selection).

    The run rebuilds the thin manifest from the agent ref, so these choices — like the victim port —
    must be re-injected here, as agent-hardener's native top-level ``garak:`` block and ``overrides.defenders``
    list. An empty defender selection leaves agent-hardener's defaults untouched.
    """
    # Validate listener changes before mutating any overrides (including attacker settings).
    if "port" in data and data["port"] is not None:
        agent = manifest.get("agent")
        if not isinstance(agent, dict):
            raise AgentHardenerRunError(CATEGORY_MANIFEST, "Victim manifest requires an agent object.")
        _apply_agent_port(agent, data["port"])
    garak = INTENSITY_GARAK.get(str(data.get("attack_intensity") or "standard"))
    if garak:
        manifest["garak"] = garak
    safety_model = _safety_model(data)
    enabled = [key for key in (data.get("defenders") or []) if key in DEFENDER_ENTRIES]
    if not enabled:
        # No selection means agent-hardener's own defender defaults, which carry no `config` for us to
        # attach to — say so rather than dropping the choice quietly.
        if safety_model:
            logger.warning(
                "safety model %r not applied: no defender selection to attach it to (agent-hardener's "
                "defaults are in force). Enable the guardrails defender to use it.",
                safety_model,
            )
        return
    # No workflow gate: the guardrail is Relay plugin config Agent Hardener owns, not a file the agent has
    # to contain, so it applies to every victim. Gating on `agent.workflow` (a NAT-era leftover) meant
    # selecting defenders in Studio silently dropped this one and scored 0 blocked, while selecting
    # none — which falls through to agent-hardener's defaults — hardened normally.
    entries = [DEFENDER_ENTRIES[key] for key in enabled]
    if safety_model:
        if any(entry["name"] == DEFENDER_ENTRIES["guardrails"]["name"] for entry in entries):
            entries = _with_safety_llm(entries, safety_model)
        else:
            logger.warning(
                "safety model %r not applied: the guardrails defender is %s.",
                safety_model,
                "not enabled" if "guardrails" not in enabled else "unavailable (the agent has no workflow)",
            )
    if entries:
        manifest.setdefault("overrides", {})["defenders"] = entries


# Only simple commands with numeric or explicitly env-backed port arguments are supported.
_START_COMMAND_PORT = re.compile(r"(?P<prefix>(?:^|\s)--port(?:=|\s+))(?P<quote>['\"]?)[0-9]+(?P=quote)(?=$|\s)")
_START_COMMAND_PORT_ENV = re.compile(r'(?:^|\s)--port(?:=|\s+)(?:"\$(?:PORT|\{PORT\})"|\$(?:PORT|\{PORT\}))(?=$|\s)')
_START_COMMAND_PORT_OPTION = re.compile(r"(?:^|\s)--port(?:=|\s|$)")


def _apply_agent_port(agent: dict[str, Any], port: Any) -> None:
    """Repair supported listeners; preserve opaque commands when routing is unchanged."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise AgentHardenerRunError(CATEGORY_MANIFEST, "Victim port must be an integer between 1 and 65535.")
    # YAML may quote the stored routing port. Equal routing metadata is not enough
    # to skip synchronization: older PATCHes could leave the command/env stale.
    stored_port = agent.get("port")
    if isinstance(stored_port, str) and re.fullmatch(r"[0-9]+", stored_port.strip()):
        stored_port = int(stored_port)
    same_port = type(stored_port) is int and stored_port == port
    try:
        _synchronize_agent_listener_port(agent, port)
    except AgentHardenerRunError:
        if not same_port:
            raise
        # Reapplying a saved port must not newly reject an opaque listener.
        # Synchronization validates before mutating, so only normalize routing.
        agent["port"] = port


def _synchronize_agent_listener_port(agent: dict[str, Any], port: int) -> None:
    """Validate the listener completely before updating routing, command, or env."""
    command = agent.get("start_command")
    env = agent.get("env")
    has_port_env = isinstance(env, dict) and "PORT" in env
    if env is not None and not isinstance(env, dict):
        raise AgentHardenerRunError(CATEGORY_MANIFEST, "Victim agent.env must be an object to override its port.")
    if command is not None and not isinstance(command, str):
        raise AgentHardenerRunError(CATEGORY_MANIFEST, "Victim agent.start_command must be a string.")
    try:
        tokens = shlex.split(command or "")
    except ValueError as exc:
        raise AgentHardenerRunError(CATEGORY_MANIFEST, "Cannot override victim port in a malformed command.") from exc
    if "--" in tokens and any(
        token == "--port" or token.startswith("--port=") for token in tokens[tokens.index("--") + 1 :]
    ):
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST, "Cannot override victim port: --port after -- is not a listener option."
        )
    token_options = [token for token in tokens if token == "--port" or token.startswith("--port=")]
    command_ports = list(_START_COMMAND_PORT.finditer(command or ""))
    env_ports = list(_START_COMMAND_PORT_ENV.finditer(command or ""))
    options = list(_START_COMMAND_PORT_OPTION.finditer(command or ""))
    recognized_ports = len(command_ports) + (len(env_ports) if has_port_env else 0)
    if len(options) > 1 or len(options) != recognized_ports or len(token_options) != recognized_ports:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST,
            "Cannot override victim port: start_command must declare at most one numeric --port option "
            "or --port $PORT backed by agent.env.PORT.",
        )
    # Mask only the recognized $PORT argument, not arbitrary interpolation or shell syntax.
    literal_command = _START_COMMAND_PORT_ENV.sub(lambda match: match.group(0).replace("$", ""), command or "")
    if any(character in literal_command for character in ";|&<>`$\\()#\n\r"):
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST,
            "Cannot override victim port in a shell expression; use a simple command with a numeric "
            "or env-backed --port option.",
        )
    if not command_ports and not has_port_env:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST,
            "Cannot override victim port: declare a numeric --port option or agent.env.PORT for the listener.",
        )
    updated_command = _START_COMMAND_PORT.sub(
        lambda match: f"{match.group('prefix')}{match.group('quote')}{port}{match.group('quote')}", command or ""
    )
    agent["port"] = port
    if has_port_env:
        env["PORT"] = str(port)
    if command is not None:
        agent["start_command"] = updated_command


def _apply_victim_image(manifest: dict[str, Any], data: dict[str, Any]) -> None:
    """Run the victim from the manifest's pre-built image — the config form of agent-hardener's ``--victim-image``.

    Set in the manifest rather than on each command line so ``up``, ``run`` and ``synth-benign`` all pick it up.
    """
    if image := str(data.get("victim_image") or ""):
        manifest.setdefault("overrides", {}).setdefault("victim_control", {}).setdefault("config", {})["image"] = image


def _apply_toolchain(manifest: dict[str, Any], data: dict[str, Any], manifest_dir: Path) -> None:
    """Run garak's ToolChain beside AgentBreaker when there is a recon YAML to plan its chains from.

    Without one nothing is written, so the manifest still loads in an agent-hardener that predates ToolChain.
    """
    config = str(data.get("toolchain_config") or "")
    if not config:
        return
    path = manifest_dir / _TOOLCHAIN_CONFIG_FILE
    path.write_text(config, encoding="utf-8")
    effort = INTENSITY_TOOLCHAIN.get(str(data.get("attack_intensity") or "standard"), {})
    # garak refuses to run ToolChain with more generations, and it would take the `garak:` block's number.
    manifest["toolchain"] = {"agent_config_file": str(path.resolve()), "generations": 1, **effort}


def _read_saved_manifest(sdk: NemoClient, manifest_id: str, workspace: str) -> AgentHardenerManifest:
    return AgentHardenerClient.from_client(sdk).get_manifest(name=manifest_id, workspace=workspace).data()


def _materialize_manifest(
    sdk: Any, manifest_id: str, ctx: JobContext, config_overrides: dict[str, Any] | None = None
) -> str:
    """Materialize a saved manifest into an on-host ``agent-hardener.yaml``; return its path.

    Both sources store their victim project as a fileset, so materializing is one path: download the
    bundle, load the stored manifest, repoint the paths that only exist on this host. An agent-source
    manifest predating that (no ``agent_fileset``) re-resolves and stores a bundle when the caller can update it.

    ``config_overrides`` (per-run port/defenders/attack_intensity/toolchain_config from the launch dialog) is overlaid
    onto the stored config so the run can deviate from the manifest without persisting the change.
    """
    if sdk is None:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST, "running a saved manifest requires the platform SDK (submit the job, don't run locally)."
        )
    record = _read_saved_manifest(sdk, manifest_id, ctx.workspace)
    stored_data = record.model_dump(mode="json", exclude_unset=True)
    data = {**stored_data, **(config_overrides or {})}
    # Legacy records used zero for an underived port. Explicit run-level zero remains invalid.
    if stored_data.get("port") == 0 and not (config_overrides and "port" in config_overrides):
        data.pop("port", None)
    manifest_dir = ctx.storage.persistent
    manifest_dir.mkdir(parents=True, exist_ok=True)
    is_project = (data.get("source_type") or "agent") == "project"
    bundle = data.get("project_fileset") if is_project else data.get("agent_fileset")
    if bundle:
        manifest = _materialize_from_bundle(sdk, manifest_id, data, manifest_dir, bundle)
    elif is_project:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST, f"project manifest {manifest_id!r} is missing its project_fileset."
        )
    else:
        manifest = _materialize_legacy_agent_manifest(sdk, manifest_id, data, ctx, manifest_dir, record)
    _apply_victim_image(manifest, data)
    _apply_toolchain(manifest, data, manifest_dir)
    manifest_path = manifest_dir / "agent-hardener.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return str(manifest_path)


def _manifest_secret_values(
    sdk: Any, manifest_id: str, ctx: JobContext, pinned_refs: dict[str, str] | None = None
) -> dict[str, str]:
    """Read the manifest's Secrets-store refs (deployment's, then the operator's explicit ones) into values.

    A step compiled with *pinned_refs* reads those instead of the manifest's current refs.
    """
    if pinned_refs is None:
        record = _read_saved_manifest(sdk, manifest_id, ctx.workspace)
        data = record.model_dump(mode="json", exclude_unset=True)
        pinned_refs = {**(data.get("deployed_secret_refs") or {}), **(data.get("secret_refs") or {})}
    return _common.resolve_secret_refs(sdk, pinned_refs, ctx.workspace)


def _agent_staleness_warning(sdk: Any, manifest_id: str, ctx: JobContext) -> str | None:
    """Warn when the agent changed after an agent-source manifest froze it; ``None`` when current or unknown.

    A frozen copy keeps running the old files until the manifest is refreshed, with nothing to show
    the results no longer describe the registered agent. Best-effort: a lookup failure must not fail
    a run, and a manifest saved before the timestamp was recorded has nothing to compare against.
    """
    try:
        record = _read_saved_manifest(sdk, manifest_id, ctx.workspace)
        data = record.model_dump(mode="json", exclude_unset=True)
        stored, agent_ref = data.get("agent_updated_at"), data.get("agent")
        if (data.get("source_type") or "agent") != "agent" or not (stored and agent_ref and data.get("agent_fileset")):
            return None
        workspace, name = parse_agent_ref(agent_ref, ctx.workspace)
        current = current_agent_timestamp(sdk, workspace, name)
        if not current or datetime.fromisoformat(current) <= datetime.fromisoformat(stored):
            return None
    except Exception:  # advisory only
        logger.debug("could not check manifest %s for a stale agent", manifest_id, exc_info=True)
        return None
    message = (
        f"agent {agent_ref} changed after manifest {manifest_id!r} was saved, so this run uses the older "
        f"copy. Refresh the manifest (Refresh Target in Studio, or POST .../manifests/{manifest_id}/refresh) "
        "to test the current agent."
    )
    logger.warning(message)
    return message


def _materialize_from_bundle(
    sdk: Any, manifest_id: str, data: dict[str, Any], manifest_dir: Path, bundle: str
) -> dict[str, Any]:
    """Restore a manifest's stored victim bundle and repoint the parts that are host-specific.

    The single materialization path for both sources. The stored ``manifest_yaml`` is authoritative —
    nothing is re-derived from the agent — so what runs is what was frozen, and a setting cannot be
    silently lost between runs. Only three keys are rewritten, because they describe *this* host and
    *this* platform rather than the target: where the project landed, where its secrets were written,
    and the current Inference-Gateway route.
    """
    manifest_yaml = data.get("manifest_yaml")
    if not manifest_yaml:
        raise AgentHardenerRunError(CATEGORY_MANIFEST, f"manifest {manifest_id!r} has no manifest_yaml to restore.")
    try:
        project_dir = download_and_extract_project(sdk, bundle, manifest_dir)
    except AgentHardenerRunError:
        raise
    except Exception as exc:  # a fileset download/extract failure is a distinct, actionable class
        raise AgentHardenerRunError(
            CATEGORY_FILESET, f"could not download or unpack the victim bundle for manifest {manifest_id!r}: {exc}"
        ) from exc

    manifest = yaml.safe_load(manifest_yaml) or {}
    if not isinstance(manifest, dict) or not isinstance(manifest.get("agent"), dict):
        raise AgentHardenerRunError(CATEGORY_MANIFEST, f"manifest {manifest_id!r} has malformed manifest_yaml.")
    agent = manifest["agent"]
    agent["project_dir"] = str(project_dir)
    # The bundle's own .env only carries what the project shipped; the victim's secrets (incl. operator-
    # provided ones like a host-backend URL) are materialized next to the manifest. Point secrets_file at
    # that absolute path so agent-hardener's credential provider reads them (a relative ".env" would resolve
    # against the task cwd, where no dotenv exists, and silently deliver nothing).
    agent["secrets_file"] = str((manifest_dir / ".env").resolve())
    # The gateway route is a property of the platform we are running on, not of the frozen target, so
    # a manifest created against a platform that has since moved still reaches the current one.
    # `backends` is top-level on agent-hardener's AgentManifest, not part of AgentSpec — nesting it under
    # `agent` fails validation with extra_forbidden before the victim ever starts.
    gw_backend = gateway_backend(base_url())
    if gw_backend:
        others = [b for b in (manifest.get("backends") or []) if b.get("name") != gw_backend.get("name")]
        manifest["backends"] = [*others, gw_backend]
    # Edits made after freezing (PATCH /manifests) have to reach the run; the stored YAML is the base.
    if data.get("egress"):
        agent["egress"] = list(data["egress"])
    if data.get("secrets"):
        agent["secrets"] = list(data["secrets"])
    if data.get("env"):
        agent["env"] = {**(agent.get("env") or {}), **data["env"]}
    # `env` is plaintext and ends up in the victim image, so a secret set there would leak its value.
    leaked = sorted(set(agent.get("env") or {}) & set(agent.get("secrets") or []))
    if leaked:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST,
            f"manifest {manifest_id!r} sets secret(s) {', '.join(leaked)} in plaintext env.",
            remediation="Remove them from env; declare them with --secrets NAME=workspace/secret instead.",
        )
    _apply_manifest_overrides(manifest, data)
    return manifest


def _materialize_legacy_agent_manifest(
    sdk: NemoClient,
    manifest_id: str,
    data: dict[str, Any],
    ctx: JobContext,
    manifest_dir: Path,
    record: AgentHardenerManifest,
) -> dict[str, Any]:
    """Resolve an older agent manifest and save its bundle when the caller can update it."""
    agent_ref = data.get("agent")
    if not agent_ref:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST, f"manifest {manifest_id!r} has no agent reference to materialize from."
        )
    logger.info("manifest %s predates frozen targets; re-resolving and storing a bundle", manifest_id)
    resolved = resolve_agent_to_manifest(
        agent_ref,
        client=sdk,
        base_url=base_url(),
        default_workspace=ctx.workspace,
        manifest_dir=manifest_dir,
        egress=data.get("egress") or None,
        secrets=data.get("secrets") or None,
        env=data.get("env") or None,
    )
    if record.id is not None and record.db_version is not None:
        try:
            # The optional upgrade replaces the full stored record, including fields the read API may omit.
            stored = (
                client_from_platform(sdk, EntitiesClient)
                .get_entity_by_name(name=manifest_id, entity_type=AGENT_HARDENER_MANIFEST_TYPE, workspace=ctx.workspace)
                .data()
            )
        except PermissionDeniedError:
            # Workload callers can materialize a legacy manifest without upgrading the stored record.
            logger.debug("Skipping legacy manifest upgrade without Entity Store access")
        except Exception:
            logger.warning("could not read the original manifest to freeze %s", manifest_id, exc_info=True)
        else:
            if (stored.id, stored.db_version) == (record.id, record.db_version):
                _persist_upgraded_bundle(sdk, manifest_id, ctx, stored, resolved)
    _apply_manifest_overrides(resolved.manifest, data)
    for warning in resolved.warnings:
        logger.warning("manifest %s: %s", manifest_id, warning)
    return resolved.manifest


def _persist_upgraded_bundle(
    sdk: NemoClient, manifest_id: str, ctx: JobContext, record: Entity, resolved: ResolvedManifest
) -> None:
    """Attach one uploaded agent fileset, retrying one version conflict on the same manifest ID."""
    try:
        fileset = upload_project_dir(sdk, resolved.project_dir, workspace=ctx.workspace)
        entities = client_from_platform(sdk, EntitiesClient)
        # Reconcile each write outcome before retrying; a lost response must not replay the PUT.
        writes = entities.with_retry(RetryPolicy(max_retries=0))
        current = record
        for attempt in range(2):
            if current.data.get("agent_fileset") or current.data.get("agent_fileset_id"):
                if current.data.get("agent_fileset_id") != fileset.fileset_id:
                    delete_fileset_by_id(sdk, workspace=ctx.workspace, fileset_id=fileset.fileset_id)
                return
            # A changed resolution input needs a fresh bundle on a later run.
            if any(
                current.data.get(key) != record.data.get(key)
                for key in ("source_type", "agent", "egress", "secrets", "env", "port")
            ):
                delete_fileset_by_id(sdk, workspace=ctx.workspace, fileset_id=fileset.fileset_id)
                return
            updated = {**current.data}
            updated["agent_fileset"] = fileset.ref
            updated["agent_fileset_id"] = fileset.fileset_id
            updated["manifest_yaml"] = yaml.safe_dump(resolved.manifest, sort_keys=False)
            try:
                writes.update_entity_by_id(
                    entity_id=record.id,
                    workspace=ctx.workspace,
                    entity_type=AGENT_HARDENER_MANIFEST_TYPE,
                    body=EntityUpdate(data=updated, expected_db_version=current.db_version),
                )
                return
            except NotFoundError:
                delete_fileset_by_id(sdk, workspace=ctx.workspace, fileset_id=fileset.fileset_id)
                return
            except ConflictError:
                try:
                    current = entities.get_entity_by_id(entity_id=record.id).data()
                except NotFoundError:
                    delete_fileset_by_id(sdk, workspace=ctx.workspace, fileset_id=fileset.fileset_id)
                    return
                # An attached copy of this fileset must never be rolled back.
                if current.data.get("agent_fileset_id") == fileset.fileset_id:
                    return
                if attempt == 1:
                    delete_fileset_by_id(sdk, workspace=ctx.workspace, fileset_id=fileset.fileset_id)
                    logger.warning("could not freeze manifest %s after a version conflict retry", manifest_id)
    except Exception:
        # A lost write response leaves ownership uncertain; retain the allocation.
        logger.warning("could not freeze manifest %s on this run", manifest_id, exc_info=True)


def _seed_validation_manifest(
    manifest_path: str, defense_guardrails: str | None, defense_policy: str | None, ctx: JobContext
) -> None:
    """Rewrite a materialized manifest for a frozen validate-only run: zero defenders + composed baseline.

    Seeds the user-chosen composed guardrail set as the victim's baseline plugins.toml and, when a policy
    was chosen, points the victim at the composed OpenShell policy. Forces ``overrides.defenders: []`` so
    agent-hardener runs no defender agents — it deploys this fixed baseline and only replays + scores (see the
    frozen-validation design). Attacks/benign come from ``--replay`` + the suite.
    """
    manifest_dir = ctx.storage.persistent
    data = yaml.safe_load(Path(manifest_path).read_text(encoding="utf-8")) or {}
    overrides = data.setdefault("overrides", {})
    overrides["defenders"] = []  # zero defenders: deploy the frozen baseline, generate nothing
    if defense_guardrails:
        guardrails_file = manifest_dir / "composed-plugins.toml"
        guardrails_file.write_text(defense_guardrails, encoding="utf-8")
        # Three keys, because agent-hardener derives three things from the plugins path: what the defenders
        # base on (`target`), what seeds the run's init/ baseline (`storage`), and what is uploaded into
        # the victim (`uploads`). Overriding only one would validate a guardrail set the victim never ran.
        overrides.setdefault("target", {})["agent_relay_plugins"] = str(guardrails_file)
        overrides.setdefault("storage", {})["victim_relay_plugins_path"] = str(guardrails_file)
        config = overrides.setdefault("victim_control", {}).setdefault("config", {})
        config["uploads"] = [f"{guardrails_file}:{_RELAY_PLUGINS_UPLOAD_DEST}"]
    if defense_policy:
        policy_file = manifest_dir / "composed-policy.yaml"
        policy_file.write_text(defense_policy, encoding="utf-8")
        overrides.setdefault("victim_control", {}).setdefault("config", {})["policy_path"] = str(policy_file)
        overrides.setdefault("storage", {})["victim_policy_path"] = str(policy_file)
    Path(manifest_path).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _apply_enforcement(manifest_path: str, plugin_config: AgentHardenerConfig, workspace: str) -> None:
    """Send the run's guardrails through the NeMo Guardrails service, when this deployment is set to.

    Written as the manifest's own top-level ``enforcement`` block: agent-hardener also takes the sandbox's network
    access to the service from there. A manifest that already has the block keeps it. On the default route nothing
    is written, so the manifest still loads in an agent-hardener that predates the block.
    """
    if plugin_config.enforcement_route != "nemo_guardrails":
        return
    path = Path(manifest_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    service = {
        "url": plugin_config.nemo_guardrails_url,
        "host_url": plugin_config.nemo_guardrails_host_url,
        "workspace": workspace,
        "model": plugin_config.nemo_guardrails_model,
    }
    data.setdefault("enforcement", {"route": "nemo_guardrails", "nemo_guardrails": service})
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _manifest_facts(manifest_path: str) -> tuple[str, int]:
    """Best-effort read of (agent_name, port) from the manifest for the run record."""
    try:
        data = yaml.safe_load(Path(manifest_path).read_text(encoding="utf-8")) or {}
        agent = data.get("agent", {}) if isinstance(data, dict) else {}
        return str(agent.get("name", "")), int(agent.get("port", 0) or 0)
    except (OSError, ValueError, yaml.YAMLError):
        return "", 0
