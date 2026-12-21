# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Routes over the ``AgentHardenerManifest`` entity — named, reusable war-game targets.

Mounted at ``/apis/agent-hardener/v2/workspaces/{workspace}``. ``POST /manifests`` runs `init` and persists a
named record the operator later selects to run against; list/get/delete mirror the runs routes.

Both sources store the victim project as a fileset the run re-downloads, so a manifest is a frozen
target rather than a query re-evaluated per run: ``agent`` resolves a deployed agent and stores the
scaffold it produced, ``project`` builds from an uploaded NAT project via ``agent-hardener init --yes``
(``POST /manifests/inspect`` detects its layout first). Changes to the agent reach an existing
manifest only via ``POST /manifests/{name}/refresh`` — which ``apply-mitigation`` calls for you.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from nemo_agent_hardener_plugin._perms import AgentHardenerManifestPerms
from nemo_agent_hardener_plugin.agent_resolver import (
    GATEWAY_BACKEND_NAME,
    AgentResolutionError,
    ResolvedManifest,
    inspect_agent,
    parse_backends,
    parse_secret_specs,
    resolve_agent_to_manifest,
)
from nemo_agent_hardener_plugin.api.dependencies import get_service_files_client
from nemo_agent_hardener_plugin.api.v2._filters import make_filter_dep
from nemo_agent_hardener_plugin.api.v2.schemas import (
    ExecutionSettings,
    InspectAgentRequest,
    InspectAgentResponse,
    InspectProjectRequest,
    InspectProjectResponse,
    ManifestFilter,
    ManifestInit,
    ManifestUpdate,
    ValidateModelRequest,
    ValidateModelResponse,
)
from nemo_agent_hardener_plugin.authz import scope
from nemo_agent_hardener_plugin.cli.client import base_url
from nemo_agent_hardener_plugin.config import manifest_agent
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.filesets import (
    UploadedFileset,
    delete_fileset_by_id,
    download_and_extract_project,
    upload_project_dir,
)
from nemo_agent_hardener_plugin.jobs._common import (
    missing_secret_refs,
    missing_secret_refs_message,
    model_key_refs,
    resolve_model_key,
    victim_image_required,
)
from nemo_agent_hardener_plugin.jobs.errors import AgentHardenerRunError
from nemo_agent_hardener_plugin.jobs.manifest import _apply_agent_port
from nemo_agent_hardener_plugin.model_config import (
    ModelChoice,
    ModelConfigDefaults,
    WarGameModels,
    model_config_defaults,
    needs_own_key,
)
from nemo_agent_hardener_plugin.model_preflight import validate_choice
from nemo_agent_hardener_plugin.project_resolver import HERMES_RUNTIME_ENV, build_project_manifest_dict, inspect_project
from nemo_agent_hardener_plugin.schema_migrations import migrate_schema_manifest
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.auth import current_auth_context
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.errors import AuthenticationError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.client_provider import get_async_nemo_client, get_nemo_client
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    get_entity_client,
)
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.jobs.exceptions import HelixJobDependencyUnavailableError
from nemo_helix_plugin.jobs.openapi_utils import generate_openapi_extra_params
from nemo_helix_plugin.log_utils import sanitize_for_log
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

router = APIRouter()


class _SubprocessError(Exception):
    """A non-zero ``agent-hardener inspect``/``init`` exit (carries the stderr tail for the API detail)."""


# These run inside a request, on a threadpool worker. Unbounded, a wedged subprocess pins its worker
# for the process's lifetime and enough of them starve the pool — so every call gets a ceiling.
_SUBPROCESS_TIMEOUT_SECONDS = 120


class _SubprocessTimeout(Exception):
    """``agent-hardener inspect``/``init`` exceeded :data:`_SUBPROCESS_TIMEOUT_SECONDS`."""


def _run_agent_hardener(cmd: list[str], cwd: str, action: str) -> subprocess.CompletedProcess[str]:
    """Run an ``agent-hardener`` subcommand with a bounded runtime, raising on timeout or non-zero exit."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, cwd=cwd, check=False, timeout=_SUBPROCESS_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise _SubprocessTimeout(f"{action} timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s.") from exc
    if result.returncode != 0:
        raise _SubprocessError((result.stderr or result.stdout).strip()[-500:] or f"{action} returned no output.")
    return result


_manifest_filter_dep = make_filter_dep(ManifestFilter)


@router.get(
    "/manifests",
    tags=["Agent Hardener Manifests"],
    openapi_extra=generate_openapi_extra_params(filter_schema=ManifestFilter),
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.LIST])
async def list_manifests(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    filter: ManifestFilter = Depends(_manifest_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> dict:
    """List saved manifests in the workspace, with pagination and an ``agent`` filter."""
    filter_dict = filter if isinstance(filter, dict) else filter.model_dump(exclude_none=True)
    try:
        result = await entity_client.list(
            AgentHardenerManifest,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_obj=filter_dict or None,
        )
    except Exception as exc:
        logger.exception("Failed to list agent-hardener manifests in workspace '%s'", sanitize_for_log(workspace))
        raise HTTPException(status_code=500, detail="Failed to list agent-hardener manifests.") from exc
    return {
        "data": [manifest.model_dump(mode="json") for manifest in result.data],
        "pagination": result.pagination.model_dump() if result.pagination else None,
        "sort": sort,
        "filter": filter or None,
    }


@router.get("/manifests/{name}", response_model=AgentHardenerManifest, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.READ])
async def get_manifest(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentHardenerManifest:
    """Get a single manifest by name."""
    try:
        return await entity_client.get(AgentHardenerManifest, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail=f"AgentHardenerManifest '{name}' not found in workspace '{workspace}'."
        ) from exc
    except Exception as exc:
        logger.exception("Failed to get agent-hardener manifest '%s'", sanitize_for_log(name))
        raise HTTPException(status_code=500, detail="Failed to get agent-hardener manifest.") from exc


@router.get("/model-config-defaults", response_model=ModelConfigDefaults, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.INSPECT])
async def get_model_config_defaults(workspace: str) -> ModelConfigDefaults:
    """The built-in per-group model defaults (attack/analysis) the create/run forms pre-fill."""
    return model_config_defaults()


@router.get("/execution", response_model=ExecutionSettings, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.INSPECT])
async def get_execution_settings(workspace: str) -> ExecutionSettings:
    """How war-games run on this deployment, so Studio asks for a victim image only where a run needs one."""
    try:
        async with get_async_nemo_client(as_service="agent-hardener", internal=True, workspace=workspace) as client:
            required = await victim_image_required(async_sdk=client)
    except HelixJobDependencyUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return ExecutionSettings(victim_image_required=required)


@router.post("/model-config/validate", response_model=ValidateModelResponse, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.INSPECT])
async def validate_model_config(workspace: str, body: ValidateModelRequest) -> ValidateModelResponse:
    """Probe a model choice's endpoint/key (the "Test connection" affordance) and list reachable models.

    Resolves the chosen Secret to its value (if any) and lists ``{base_url}/models``. Never leaks the key —
    only the boolean verdict + the reachable model ids come back, so the UI can offer real options.
    """
    # A named Secret is read as the caller, so the Secrets service applies their `secrets.read`: the probe
    # goes to a base_url the caller chose, and must not carry a value the caller could not read themselves.
    caller = current_auth_context()
    client = get_nemo_client(
        as_service="agent-hardener",
        internal=True,
        on_behalf_of=caller.to_principal() if body.api_key_secret and caller is not None else None,
    )

    def _validate() -> ValidateModelResponse:
        # Falls back to the provisioned agent-hardener key when no Secret is named — the documented meaning of
        # a null `api_key_secret`. Probing with no key at all reported 401 for every model that a run would
        # in fact reach, which made this endpoint (and Studio's "Test connection") reject valid choices.
        if needs_own_key(ModelChoice(base_url=body.base_url, api_key_secret=body.api_key_secret)):
            # Never send the workspace's inference key to an endpoint the caller chose.
            return ValidateModelResponse(
                ok=False, reason="auth", detail="this endpoint needs its own API key Secret; set api_key_secret."
            )
        try:
            api_key = resolve_model_key(client, body.api_key_secret, workspace=workspace)
        except (PermissionDeniedError, NotFoundError):
            return ValidateModelResponse(
                ok=False, reason="auth", detail=f"Secret '{body.api_key_secret}' does not exist or you cannot read it."
            )
        verdict = validate_choice(body.model, body.base_url, api_key)
        return ValidateModelResponse(
            ok=verdict.ok, reason=verdict.reason, available=verdict.available, detail=verdict.detail
        )

    return await run_in_threadpool(_validate)


@router.post("/manifests/inspect-agent", response_model=InspectAgentResponse, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.INSPECT])
async def inspect_agent_endpoint(workspace: str, body: InspectAgentRequest) -> InspectAgentResponse:
    """Derive the deployed-agent create-form defaults (victim port + secret names) for pre-fill.

    Read-only: fetches the stored agent config and its running deployment; nothing is materialized.
    """
    client = get_nemo_client(as_service="agent-hardener", internal=True)

    def _inspect() -> tuple[str, int, list[str], list[str], list[str]]:
        return inspect_agent(body.agent, client=client, default_workspace=workspace)

    try:
        ref, port, secrets, egress, warnings = await run_in_threadpool(_inspect)
    except AgentResolutionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return InspectAgentResponse(agent=ref, port=port, secrets=secrets, egress=egress, warnings=warnings)


@router.post("/manifests/inspect-project", response_model=InspectProjectResponse, tags=["Agent Hardener Manifests"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.INSPECT])
async def inspect_project_endpoint(workspace: str, body: InspectProjectRequest) -> InspectProjectResponse:
    """Read an uploaded project bundle and report what it states about itself, and what it cannot.

    Read-only: the bundle is expanded into a temp dir and thrown away. Its purpose is to let the caller
    pre-fill everything derivable and prompt for only the rest, so bringing your own image is a short
    form rather than authoring a manifest.
    """
    client = get_nemo_client(as_service="agent-hardener", internal=True)

    def _inspect() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = download_and_extract_project(client, body.project_fileset, Path(tmp))
            return inspect_project(project_dir, dockerfile=body.dockerfile or None)

    try:
        derived = await run_in_threadpool(_inspect)
    except ValueError as exc:  # unsafe/absent archive from extract_zip_safely
        raise HTTPException(status_code=400, detail=f"Could not read the project bundle: {exc}") from exc
    return InspectProjectResponse(**derived)


def _yaml_with_agent_settings(manifest_yaml: str, manifest: AgentHardenerManifest) -> str:
    """Return *manifest_yaml* with the manifest's stored agent settings written into it.

    The run layers these on at materialization anyway, so this is not what makes them take effect —
    it is what makes the stored YAML *honest*. Without it the manifest we show (and that `init -o`
    writes) is the frozen base rather than what will actually run, so an operator who sets `env` sees
    no trace of it and reasonably concludes it was lost.

    Port edits also synchronize the listener and persisted PORT override, using the
    same validation as run-time overrides. Unsupported listener changes are rejected
    before storage. Unparseable YAML is returned untouched for legacy display records.
    """
    try:
        data = yaml.safe_load(manifest_yaml) or {}
    except yaml.YAMLError:
        return manifest_yaml
    if not (isinstance(data, dict) and isinstance(data.get("agent"), dict)):
        return manifest_yaml
    agent = data["agent"]
    if manifest.egress:
        agent["egress"] = list(manifest.egress)
    if manifest.secrets:
        agent["secrets"] = list(manifest.secrets)
    if manifest.env:
        stored_env = agent.get("env")
        agent["env"] = {**(stored_env if isinstance(stored_env, dict) else {}), **manifest.env}
    if manifest.port:
        try:
            _apply_agent_port(agent, manifest.port)
        except AgentHardenerRunError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Persist the normalized override too, so the next materialization cannot
        # layer an old PORT back over the synchronized YAML.
        if "PORT" in manifest.env:
            manifest.env = {**manifest.env, "PORT": str(manifest.port)}
    return yaml.safe_dump(data, sort_keys=False)


def _backends_or_422(specs: list[str] | None) -> list[dict[str, Any]]:
    try:
        return parse_backends(specs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _secrets_or_422(specs: list[str] | None) -> tuple[list[str] | None, dict[str, str]]:
    try:
        return parse_secret_specs(specs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _require_secrets_exist(workspace: str, refs: dict[str, str]) -> None:
    """422 naming every referenced Secret that does not exist; checks existence only, never reads a value."""
    if not refs:
        return
    async with get_async_nemo_client(as_service="agent-hardener", internal=True, workspace=workspace) as client:
        missing = await missing_secret_refs(client, refs, workspace)
    if missing:
        raise HTTPException(status_code=422, detail=missing_secret_refs_message(missing))


def _stored_user_backends(manifest_yaml: str) -> list[dict[str, Any]]:
    """The non-gateway backends in a saved manifest, which refresh must not drop.

    The gateway entry is left out because resolution derives it from the platform URL again.
    """
    try:
        data = yaml.safe_load(manifest_yaml) or {}
    except yaml.YAMLError:
        logger.warning("Saved manifest YAML is invalid; its backends are not carried over on refresh", exc_info=True)
        return []
    entries = data.get("backends") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [b for b in entries if isinstance(b, dict) and b.get("name") != GATEWAY_BACKEND_NAME]


@router.post(
    "/manifests",
    response_model=AgentHardenerManifest,
    status_code=201,
    responses={
        200: {"model": AgentHardenerManifest, "description": "Project manifest updated in place (`update_existing`)."}
    },
    tags=["Agent Hardener Manifests"],
)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.WRITE])
async def create_manifest(
    workspace: str,
    body: ManifestInit,
    response: Response,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentHardenerManifest:
    """`init`: resolve the named source into a manifest and persist it by ``name``.

    With ``update_existing``, a project upload on a name that already holds a project manifest updates
    that manifest in place (200, not 201): a project has no registered agent to `refresh` from, so
    re-uploading it is how it takes changes. The flag is opt-in so a form that means "create" cannot
    replace someone's manifest by reusing its name. Any other collision is refused before anything is
    resolved or uploaded, so a refusal leaves no orphaned scaffold behind.
    """
    # Before resolving: a bad reference should not cost a scaffold upload.
    _, secret_refs = _secrets_or_422(body.secrets)
    await _require_secrets_exist(workspace, {**secret_refs, **model_key_refs(body.models)})
    existing = await _find_manifest(entity_client, workspace, body.name)
    if existing is not None:
        if body.update_existing and body.source_type == "project" and existing.source_type == "project":
            response.status_code = 200
            return await _update_project_manifest(entity_client, workspace, body, existing)
        raise HTTPException(status_code=409, detail=_name_taken_detail(existing, body.source_type, workspace))
    manifest = (
        await _build_project_manifest(workspace, body)
        if body.source_type == "project"
        else await _build_agent_manifest(workspace, body)
    )
    try:
        return await entity_client.create(manifest)
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409, detail=f"Manifest '{body.name}' already exists in workspace '{workspace}'."
        ) from exc
    except Exception as exc:
        logger.exception("Failed to persist agent-hardener manifest '%s'", sanitize_for_log(body.name))
        raise HTTPException(status_code=500, detail="Failed to create agent-hardener manifest.") from exc


async def _find_manifest(entity_client: NemoEntitiesClient, workspace: str, name: str) -> AgentHardenerManifest | None:
    """The manifest saved under *name*, or None when there is none."""
    try:
        return await entity_client.get(AgentHardenerManifest, name=name, workspace=workspace)
    except NemoEntityNotFoundError:
        return None


def _name_taken_detail(existing: AgentHardenerManifest, source_type: str, workspace: str) -> str:
    """Why `init` will not reuse *existing*'s name, and what to run instead."""
    taken = f"Manifest '{existing.name}' already exists in workspace '{workspace}'"
    if source_type == "agent" and existing.source_type == "agent":
        return (
            f"{taken} for agent '{existing.agent}'. Run `refresh` on it to take the agent's latest changes, "
            "or choose another name."
        )
    if source_type == "project" and existing.source_type == "project":
        return f"{taken}. Choose another name, or set update_existing to read this upload into it."
    origin = f"agent '{existing.agent}'" if existing.source_type == "agent" else "an uploaded project"
    return f"{taken} and was created from {origin}; choose another name, or delete it first."


async def _update_project_manifest(
    entity_client: NemoEntitiesClient, workspace: str, body: ManifestInit, existing: AgentHardenerManifest
) -> AgentHardenerManifest:
    """Re-inspect a re-uploaded project into the manifest already saved under its name.

    Same derivation as create (see :func:`_build_project_manifest` for what is kept). The run-time
    choices that never came from the project — defenders, intensity, rounds and the cached benign
    suite — are kept as they are. The victim image is cleared: it was built from the previous upload,
    so running it would measure code that is no longer the project's.
    """
    rebuilt = await _build_project_manifest(workspace, body, stored=existing)
    updated = existing.model_copy(
        update={field: getattr(rebuilt, field) for field in _PROJECT_BUILD_FIELDS} | {"victim_image": ""}
    )
    # The only write: everything above can fail and leave the saved manifest exactly as it was.
    try:
        return await entity_client.update(updated)
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Manifest '{body.name}' was modified concurrently; this upload was not saved. Run init again.",
        ) from exc
    except Exception as exc:
        logger.exception("Failed to update agent-hardener manifest '%s'", sanitize_for_log(body.name))
        raise HTTPException(
            status_code=500, detail=f"Failed to update manifest '{body.name}'; the saved manifest is unchanged."
        ) from exc


# What `_build_project_manifest` decides; everything else on a stored manifest survives a re-init.
_PROJECT_BUILD_FIELDS = (
    "project_fileset",
    "manifest_yaml",
    "dockerfile",
    "binaries",
    "port",
    "secrets",
    "secret_refs",
    "egress",
    "env",
    "warnings",
    "models",
)


def _stored_agent_block(stored: AgentHardenerManifest) -> dict[str, Any]:
    """The ``agent`` mapping of the manifest a re-init updates.

    Unparseable YAML is a 409, not ``{}``: a re-init keeps the operator's start command, harness and Relay
    confirmation from this block, and an empty one would drop them without a word.
    """
    try:
        return manifest_agent(stored.manifest_yaml)
    except yaml.YAMLError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Manifest {stored.name!r} cannot be updated: its saved YAML is unreadable ({exc}). "
            "Pass another name to save the project as a new manifest.",
        ) from exc


def _merged(kept: list[str], derived: list[str]) -> list[str]:
    """*kept* followed by whatever *derived* adds, in order and without repeats."""
    return list(dict.fromkeys([*kept, *derived]))


async def _get_manifest_or_404(entity_client: NemoEntitiesClient, workspace: str, name: str) -> AgentHardenerManifest:
    """Fetch a manifest, turning a missing entity into a 404 (shared by PATCH, refresh and DELETE)."""
    try:
        return await entity_client.get(AgentHardenerManifest, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail=f"AgentHardenerManifest '{name}' not found in workspace '{workspace}'."
        ) from exc


async def _resolve_and_store_scaffold(
    workspace: str,
    agent_ref: str,
    *,
    egress: list[str] | None,
    port: int | None,
    secrets: list[str] | None,
    backends: list[dict[str, Any]],
    env: dict[str, str] | None = None,
) -> tuple[ResolvedManifest, UploadedFileset]:
    """Resolve *agent_ref* and persist its scaffold as a fileset; return the resolution and the ref.

    Resolution *writes* a runnable agent package (``materialize_agent_package``), so
    the scaffold is an artifact, not a by-product. Storing it is what makes a manifest a frozen
    target: the run downloads this instead of re-resolving, so nothing it depends on can be silently
    re-derived. Shared by create and refresh — the only two ways a scaffold is produced.
    """
    client = get_nemo_client(as_service="agent-hardener", internal=True)

    # resolve_agent_to_manifest is sync + network-bound (AgentsResource(client).get), and so is the upload;
    # keep both off the event loop. The temp dir must outlive the upload, hence one closure.
    def _resolve_and_upload() -> tuple[ResolvedManifest, UploadedFileset]:
        with tempfile.TemporaryDirectory() as tmp:
            resolved = resolve_agent_to_manifest(
                agent_ref,
                client=client,
                base_url=base_url(),
                default_workspace=workspace,
                manifest_dir=Path(tmp),
                egress=egress,
                port=port,
                secrets=secrets,
                backends=backends,
                env=env,
            )
            return resolved, upload_project_dir(client, resolved.project_dir, workspace=workspace)

    try:
        return await run_in_threadpool(_resolve_and_upload)
    except AgentResolutionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:  # empty/unreadable scaffold from upload_project_dir
        raise HTTPException(status_code=400, detail=f"Could not store the resolved scaffold: {exc}") from exc


async def _build_agent_manifest(workspace: str, body: ManifestInit) -> AgentHardenerManifest:
    """Resolve a deployed agent into a manifest and freeze its scaffold as a fileset."""

    # ManifestInit's validator guarantees this for the agent source; the annotation is Optional
    # because the project source has no agent, and the type system cannot see the validator.
    agent_ref = body.agent or ""
    secret_names, secret_refs = _secrets_or_422(body.secrets)
    resolved, fileset = await _resolve_and_store_scaffold(
        workspace,
        agent_ref,
        egress=body.egress,
        port=body.port,
        secrets=secret_names,
        backends=_backends_or_422(body.backends),
        env=body.env,
    )

    manifest = AgentHardenerManifest.from_agent_resolution(
        name=body.name,
        workspace=workspace,
        agent_ref=f"{resolved.workspace}/{resolved.agent_name}",
        manifest_yaml=yaml.safe_dump(resolved.manifest, sort_keys=False),
        agent_fileset=fileset.ref,
        agent_fileset_id=fileset.fileset_id,
        port=resolved.port,
        secrets=resolved.secrets,
        egress=resolved.egress,  # what was actually written, including hosts derived from the config
        env=body.env or {},
        warnings=resolved.warnings,
        models=body.models or WarGameModels(),
        agent_updated_at=resolved.agent_updated_at,
        secret_refs=secret_refs,
        declared_secrets=secret_names or [],
        deployed_secret_refs=resolved.deployed_secret_refs,
    )
    manifest.manifest_yaml = _yaml_with_agent_settings(manifest.manifest_yaml, manifest)
    return manifest


async def _build_project_manifest(
    workspace: str, body: ManifestInit, *, stored: AgentHardenerManifest | None = None
) -> AgentHardenerManifest:
    """Build a manifest from an uploaded project bundle, deriving everything the project states.

    The bundle is already a fileset, so unlike the agent path there is nothing to materialize and
    nothing to freeze — the upload *is* the frozen target. Caller-supplied values win over derived
    ones: they were asked for precisely because the project could not state them.

    *stored* is the manifest a re-init replaces. The Dockerfile and port are derived again, falling back
    to the stored value only where the project is silent. The start command and binaries keep the stored
    value unless *body* sets them, since they may be the operator's correction of what the project states.
    What the operator chose (egress, secrets, env, backends, models, harness, the Relay confirmation) is
    kept unless *body* sets it; egress and secrets also take any new entries the project now declares, so
    a requirement it added is not dropped.
    """
    stored_agent = _stored_agent_block(stored) if stored else {}
    if stored is None or body.backends is not None:
        backends = _backends_or_422(body.backends)
    else:
        backends = _stored_user_backends(stored.manifest_yaml)
    secret_names, secret_refs = _secrets_or_422(body.secrets)
    if stored is not None and body.secrets is None:
        secret_refs = dict(stored.secret_refs)
    operator_env = body.env if body.env is not None or stored is None else stored.env
    client = get_nemo_client(as_service="agent-hardener", internal=True)

    def _inspect() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            return inspect_project(
                download_and_extract_project(client, body.project_fileset or "", Path(tmp)),
                dockerfile=body.dockerfile or (stored.dockerfile if stored else None) or None,
                env_overrides=operator_env,
            )

    try:
        derived = await run_in_threadpool(_inspect)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Could not read the project bundle: {exc}") from exc

    # On a re-init the saved value wins over the project's: it may be the operator's correction of what the
    # project states (an absolute start command, an interpreter installed elsewhere), and a re-init without
    # the flag must not silently undo it. The CLI says when the project now states something different.
    start_command = body.start_command or stored_agent.get("start_command") or derived.get("start_command") or ""
    binaries = body.binaries or (stored.binaries if stored else []) or derived.get("binaries") or []
    if secret_names is not None:
        secrets = secret_names
    elif stored is not None:
        secrets = _merged(stored.secrets, derived.get("secrets", []))
    else:
        secrets = derived.get("secrets", [])
    if body.egress is not None:
        egress = body.egress
    elif stored is not None:
        egress = _merged(stored.egress, derived.get("egress", []))
    else:
        egress = derived.get("egress", [])
    missing = [
        field
        for field, value in (
            ("start_command", start_command),
            ("binaries", binaries),
            ("dockerfile", derived.get("dockerfile")),
        )
        if not value
    ]
    if missing:
        # Refuse rather than default. Each of these fails minutes into a run, in an error that names a
        # symptom and not this field.
        raise HTTPException(
            status_code=400,
            detail=f"The project does not state {', '.join(missing)}; supply {'it' if len(missing) == 1 else 'them'} "
            f"explicitly. {' '.join(derived.get('warnings', []))}".strip(),
        )

    runtime_env = derived.get("env", {})
    if operator_env:
        runtime_env = {
            **{key: value for key, value in runtime_env.items() if key in HERMES_RUNTIME_ENV},
            **operator_env,
        }

    manifest_dict = build_project_manifest_dict(
        agent_name=body.name,
        project_dir=".",
        dockerfile=derived["dockerfile"],
        start_command=start_command,
        binaries=list(binaries),
        # The project's own port, else the saved one on a re-init, else the default.
        port=body.port
        or derived.get("declared_port")
        or (stored.port if stored else None)
        or derived.get("port", 8000),
        secrets=secrets,
        egress=egress,
        backends=backends,
        harness=body.harness or stored_agent.get("harness"),
        env=runtime_env,
    )
    manifest = AgentHardenerManifest.from_project_upload(
        name=body.name,
        workspace=workspace,
        project_fileset=body.project_fileset or "",
        manifest_yaml=yaml.safe_dump(manifest_dict, sort_keys=False),
        dockerfile=derived["dockerfile"],
        binaries=list(binaries),
        port=manifest_dict["agent"]["port"],
        secrets=manifest_dict["agent"]["secrets"],
        egress=manifest_dict["agent"].get("egress", []),
        env=operator_env or {},
        warnings=derived.get("warnings", []),
        models=body.models or (stored.models if stored else None) or WarGameModels(),
        secret_refs=secret_refs,
    )
    manifest.manifest_yaml = _yaml_with_agent_settings(manifest.manifest_yaml, manifest)
    return manifest


@router.patch("/manifests/{name}", response_model=AgentHardenerManifest, tags=["Agent Hardener Manifests"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.WRITE])
async def update_manifest(
    workspace: str,
    name: str,
    body: ManifestUpdate,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: FilesClient = Depends(get_service_files_client),
) -> AgentHardenerManifest:
    """Edit a manifest's cached benign suite, victim port, egress, or war-game settings.

    The agent source itself is immutable — re-create the manifest to point at a different agent, or
    `POST /manifests/{name}/refresh` to re-resolve the one it already targets.
    """
    existing = (await _get_manifest_or_404(entity_client, workspace, name)).model_copy(deep=True)
    if body.expected_project_fileset is not None and existing.project_fileset != body.expected_project_fileset:
        raise HTTPException(
            status_code=409,
            detail=f"Manifest '{name}' no longer points at project fileset '{body.expected_project_fileset}'.",
        )
    await _require_secrets_exist(workspace, model_key_refs(body.models))
    existing = await run_in_threadpool(
        migrate_schema_manifest,
        existing,
        files_client=files_client,
    )
    if body.benign_suite is not None:
        existing.benign_suite = body.benign_suite
    if body.benign_interview is not None:
        existing.benign_interview = body.benign_interview
    if body.defenders is not None:
        existing.defenders = body.defenders
    if body.attack_intensity is not None:
        existing.attack_intensity = body.attack_intensity
    if body.rounds is not None:
        existing.rounds = body.rounds
    if body.models is not None:
        existing.models = body.models
    if body.egress is not None:
        existing.egress = body.egress
    if body.env is not None:
        existing.env = body.env
    if body.port is not None:
        existing.port = body.port
    if body.victim_image is not None:
        existing.victim_image = body.victim_image
    existing.manifest_yaml = _yaml_with_agent_settings(existing.manifest_yaml, existing)
    try:
        return await entity_client.update(existing)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail=f"AgentHardenerManifest '{name}' not found in workspace '{workspace}'."
        ) from exc
    except NemoEntityConflictError as exc:
        raise HTTPException(status_code=409, detail=f"Manifest '{name}' was modified concurrently.") from exc


@router.post("/manifests/{name}/refresh", response_model=AgentHardenerManifest, tags=["Agent Hardener Manifests"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.WRITE])
async def refresh_manifest(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: FilesClient = Depends(get_service_files_client),
) -> AgentHardenerManifest:
    """Re-resolve an agent-source manifest against the agent as it is *now*.

    A manifest is a frozen target, so edits to the agent — a new model, an added tool, a redeploy —
    do not reach it on their own. This is how you take them, deliberately, when you want the next
    run to measure the current agent rather than the one you saved.

    Everything the operator chose is kept: egress, secrets, models, defenders, intensity, rounds, and
    the cached benign suite. Only the scaffold and its rendered manifest are rebuilt.
    """
    existing = await _get_manifest_or_404(entity_client, workspace, name)
    if existing.source_type == "project":
        raise HTTPException(
            status_code=422,
            detail="Project manifests are updated by re-running `init --project-dir <dir>` with the same name.",
        )
    if not existing.agent:
        raise HTTPException(
            status_code=422,
            detail=f"manifest '{name}' names no agent to refresh from; recreate it against a registered agent.",
        )

    existing = await run_in_threadpool(
        migrate_schema_manifest,
        existing,
        files_client=files_client,
    )
    # Names that only came from the old deployment are re-derived, so a secret it dropped is not still required.
    kept_secrets = [
        n for n in existing.secrets if n in existing.declared_secrets or n not in existing.deployed_secret_refs
    ]
    resolved, fileset = await _resolve_and_store_scaffold(
        workspace,
        existing.agent,
        egress=existing.egress or None,
        port=existing.port or None,
        secrets=kept_secrets or None,
        backends=_stored_user_backends(existing.manifest_yaml),
        env=existing.env,
    )
    stale_id = existing.agent_fileset_id

    existing.agent_fileset = fileset.ref
    existing.agent_fileset_id = fileset.fileset_id
    existing.port = resolved.port
    existing.secrets = resolved.secrets
    existing.deployed_secret_refs = resolved.deployed_secret_refs
    existing.warnings = resolved.warnings
    existing.agent_updated_at = resolved.agent_updated_at
    existing.manifest_yaml = _yaml_with_agent_settings(yaml.safe_dump(resolved.manifest, sort_keys=False), existing)
    updated = await entity_client.update(existing)

    if stale_id is not None and stale_id != fileset.fileset_id:
        await run_in_threadpool(
            delete_fileset_by_id,
            get_nemo_client(as_service="agent-hardener", internal=True),
            workspace=existing.workspace,
            fileset_id=stale_id,
        )
    return updated


@router.delete("/manifests/{name}", status_code=204, tags=["Agent Hardener Manifests"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentHardenerManifestPerms.WRITE])
async def delete_manifest(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: FilesClient = Depends(get_service_files_client),
) -> None:
    """Delete a saved manifest by name, along with the victim bundle the service created for it."""
    existing = await _get_manifest_or_404(entity_client, workspace, name)
    try:
        existing = await run_in_threadpool(
            migrate_schema_manifest,
            existing,
            files_client=files_client,
        )
    except (AuthenticationError, PermissionDeniedError) as exc:
        raise HTTPException(status_code=exc.status_code, detail="Fileset lookup access denied") from exc
    try:
        await entity_client.delete_by_id(AgentHardenerManifest, existing.id, expected_db_version=existing.db_version)
    except Exception as exc:
        logger.exception("Failed to delete agent-hardener manifest '%s'", sanitize_for_log(name))
        raise HTTPException(status_code=500, detail="Failed to delete agent-hardener manifest.") from exc

    # Only after the entity is gone: a bundle with no manifest is garbage, but a manifest whose
    # bundle we deleted early would be unrunnable if the delete above had failed.
    #
    # The service uploads `agent_fileset` itself, so it owns it and is safe to remove it here.
    if existing.agent_fileset_id is not None:
        await run_in_threadpool(
            delete_fileset_by_id,
            get_nemo_client(as_service="agent-hardener", internal=True),
            workspace=existing.workspace,
            fileset_id=existing.agent_fileset_id,
        )
