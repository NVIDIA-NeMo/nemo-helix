# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``agent-hardener.war-game`` job — registered under ``nemo.jobs``.

Orchestrates one attack/defend/validate war-game against a deployed agent by shelling out to
agent-hardener's own CLI (its own venv; agent-hardener is never imported). This module holds only the job
class: ``compile`` builds the platform job spec (pre-creating the run record for Studio's live view)
and ``run`` sequences the phases. The mechanics live in sibling modules:
:mod:`~nemo_agent_hardener_plugin.jobs.manifest` (materialize/seed the on-host manifest),
:mod:`~nemo_agent_hardener_plugin.jobs.records` (entity-store rows),
:mod:`~nemo_agent_hardener_plugin.jobs.artifacts` (results + filesets), and
:mod:`~nemo_agent_hardener_plugin.jobs.execution` (the subprocess invocation paths).
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar, cast

import httpx
from nemo_agent_hardener_plugin.config import AgentHardenerConfig, declared_secrets, read_manifest_agent
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.jobs import _common, benign_suite
from nemo_agent_hardener_plugin.jobs.artifacts import (
    ArtifactCapture,
    _cleanup_artifact_capture,
    _prepare_artifact_capture,
    _replay_args,
    _save_composed_guardrails,
    _save_hitlog_fileset,
    _save_mitigations,
    _save_validation,
    _uploaded_benign_suite,
)
from nemo_agent_hardener_plugin.jobs.errors import (
    CATEGORY_MODEL_UNAVAILABLE,
    AgentHardenerRunError,
    RunFailure,
    classify_exception,
)
from nemo_agent_hardener_plugin.jobs.execution import (
    RunOutcome,
    _build_native_subprocess_env,
    _run_one_shot,
    _run_service_driven,
    delete_leftover_guardrails,
)
from nemo_agent_hardener_plugin.jobs.manifest import (
    _agent_staleness_warning,
    _apply_enforcement,
    _manifest_facts,
    _manifest_secret_values,
    _materialize_manifest,
    _seed_validation_manifest,
)
from nemo_agent_hardener_plugin.jobs.records import (
    _cached_benign_suite,
    _create_run,
    _manifest_models,
    _manifest_rounds,
    _precreate_run,
    _run_data,
    _run_facts,
    _update_run,
)
from nemo_agent_hardener_plugin.jobs.spec import WarGameSpec
from nemo_agent_hardener_plugin.model_config import (
    ANALYSIS_DEFAULT_BASE_URL,
    ATTACK_DEFAULT_BASE_URL,
    SAFETY_DEFAULT_BASE_URL,
    ModelChoice,
    WarGameModels,
    effective_safety,
)
from nemo_agent_hardener_plugin.model_preflight import Validation, validate_choice
from nemo_helix_plugin.auth import current_auth_context, platform_auth_enabled
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import AuthenticationError, NemoClientError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import (
    ExecutorSpec,
    HelixJobSpec,
    HelixJobStep,
    SubprocessExecutionProviderSpec,
)
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError, HelixJobDependencyUnavailableError
from pydantic import BaseModel

logger = logging.getLogger(__name__)

_LOG_TAIL = 4000
#: The submit-time model probe holds the submit request, so each call gets one short attempt.
_SUBMIT_PROBE_TIMEOUT_S = 5.0
_SUBMIT_PROBE_RETRY = RetryPolicy(max_retries=0)


def _merge_choice(default: ModelChoice | None, override: ModelChoice | None) -> ModelChoice | None:
    """Field-level merge of one model group: the per-run override wins per field, else the stored default."""
    if default is None and override is None:
        return None
    default = default or ModelChoice()
    override = override or ModelChoice()
    merged = ModelChoice(
        model=override.model or default.model,
        base_url=override.base_url or default.base_url,
        api_key_secret=override.api_key_secret or default.api_key_secret,
    )
    return merged if (merged.model or merged.base_url or merged.api_key_secret) else None


def _effective_models(sdk: Any, config: dict, ctx: JobContext) -> WarGameModels | None:
    """Resolve the run's effective model selection: the manifest's stored default merged with the override.

    Reads the stored default from the manifest record (Studio path) and merges the per-run ``models`` from
    the spec over it, field by field. Returns ``None`` when neither side selects anything (so agent-hardener's
    built-in defaults stay in force and nothing is injected). A step compiled with ``pinned_models`` uses those
    instead, since its Secrets grant covers only them.
    """
    if "pinned_models" in config:
        pinned = config["pinned_models"]
        return WarGameModels.model_validate(pinned) if pinned else None
    stored_raw = _manifest_models(sdk, str(config["manifest_id"]), ctx) if config.get("manifest_id") else {}
    # `agent` was a group before the victim's LLM was ruled out of scope (it lives in the target's own
    # workflow). Stored values validate away silently, so say why they stopped applying.
    for source in (stored_raw, config.get("models") or {}):
        if isinstance(source, dict) and source.get("agent"):
            logger.warning(
                "the 'agent' model group was removed — the victim's LLM is set in its workflow, not by the "
                "war-game. Ignoring it; use the 'safety' group for the guardrail model."
            )
            break
    return _merge_models(
        WarGameModels.model_validate(stored_raw), WarGameModels.model_validate(config.get("models") or {})
    )


def _merge_models(stored: WarGameModels, override: WarGameModels) -> WarGameModels | None:
    """Merge the per-run override over the stored default per group; ``None`` when neither selects anything."""
    merged = WarGameModels(
        attack=_merge_choice(stored.attack, override.attack),
        analysis=_merge_choice(stored.analysis, override.analysis),
        safety=_merge_choice(stored.safety, override.safety),
    )
    return merged if (merged.attack or merged.analysis or merged.safety) else None


def _preflight_models(groups: list[tuple[str, ModelChoice, str]], keys: dict[str | None, str | None]) -> None:
    """Fail fast at submit (before the job queues) if a user-chosen model/endpoint/key can't be reached.

    Only groups the user explicitly configured (a model name and/or a custom ``base_url``) are probed —
    the built-in defaults are known-good and left untouched. On a bad credential or a wrong model name we
    raise a classified :class:`AgentHardenerRunError` whose message lists the models those credentials *can*
    reach, so the user can correct the choice instead of guessing.

    The guardrail ("safety") group is probed with the analysis endpoint and key filling whatever it leaves
    unset, as agent-hardener's judge does. Worth probing precisely because its failure is silent: an
    unreachable judge does not error, the guardrail fails open, which reads as "ran, proposed no change".

    This is the early, cheap check and it holds the submit request, so it is bounded: the groups are probed
    at once, each with one attempt per call under a short timeout. agent-hardener's own preflight inside
    the job is the authoritative one, which is also why a busy provider here only warns.
    """
    if not groups:
        return
    with httpx.Client(timeout=_SUBMIT_PROBE_TIMEOUT_S) as client:

        def probe(group: tuple[str, ModelChoice, str], key: str | None) -> Validation:
            _, choice, default_base_url = group
            base_url = choice.base_url or default_base_url
            return validate_choice(choice.model, base_url, key, client=client, retry=_SUBMIT_PROBE_RETRY)

        with ThreadPoolExecutor(max_workers=max(len(groups), 1)) as pool:
            verdicts = list(pool.map(probe, groups, (keys[choice.api_key_secret or None] for _, choice, _ in groups)))
    for (label, choice, _), verdict in zip(groups, verdicts, strict=True):
        if verdict.ok:
            continue
        if verdict.reason == "provider_error":
            logger.warning("%s model endpoint is busy (%s); submitting anyway", label, verdict.detail or "error")
            continue
        raise AgentHardenerRunError(CATEGORY_MODEL_UNAVAILABLE, _preflight_message(label, choice, verdict))


def _probed_groups(models: WarGameModels | None) -> list[tuple[str, ModelChoice, str]]:
    """The groups the user explicitly configured (a model and/or endpoint), with their default endpoint."""
    if models is None:
        return []
    groups = (
        ("attack", models.attack, ATTACK_DEFAULT_BASE_URL),
        ("analysis", models.analysis, ANALYSIS_DEFAULT_BASE_URL),
        ("safety", effective_safety(models.safety, models.analysis), SAFETY_DEFAULT_BASE_URL),
    )
    return [
        (label, choice, default_base_url)
        for label, choice, default_base_url in groups
        if choice is not None and (choice.model or choice.base_url)
    ]


async def _reject_bad_inputs(
    war_game: WarGameSpec,
    manifest: AgentHardenerManifest | None,
    *,
    executor: ExecutorSpec,
    workspace: str,
    async_client: AsyncNemoClient,
) -> None:
    """Reject at submit what the job would otherwise fail on after queuing: missing secrets, unusable models.

    A Secrets store that cannot be read is a 503 to retry, not a rejected request.
    """
    try:
        await _check_inputs(war_game, manifest, executor=executor, workspace=workspace, async_client=async_client)
    except (AuthenticationError, PermissionDeniedError) as exc:
        raise PermissionError("The caller cannot read a required war-game Secret.") from exc
    except NotFoundError as exc:
        raise HelixJobCompilationError("A model API key Secret no longer exists.") from exc
    except NemoClientError as exc:
        logger.warning("could not read the Secrets store while checking a war-game submit (%s)", type(exc).__name__)
        raise HelixJobDependencyUnavailableError(
            "The Secrets store could not be read to check this war-game's secrets. Retry shortly."
        ) from exc


async def _check_inputs(
    war_game: WarGameSpec,
    manifest: AgentHardenerManifest | None,
    *,
    executor: ExecutorSpec,
    workspace: str,
    async_client: AsyncNemoClient,
) -> None:
    """Checks, cheapest first: every Secrets-store ref the run reads exists; on a host job, every victim secret
    the manifest declares has a source; and every user-chosen model answers with its key.
    """
    models = _merge_models(manifest.models if manifest else WarGameModels(), war_game.models or WarGameModels())
    try:
        _common.require_own_endpoint_keys(models, workspace=workspace)
    except AgentHardenerRunError as exc:
        raise _compilation_error(exc) from exc
    refs = {**manifest.deployed_secret_refs, **manifest.secret_refs} if manifest else {}
    refs |= _common.model_key_refs(models)
    refs |= _common.guardrails_token_refs(AgentHardenerConfig.get())
    if refs and (missing := await _common.missing_secret_refs(async_client, refs, workspace)):
        raise HelixJobCompilationError(_common.missing_secret_refs_message(missing))

    # A container job's environment is the task pod's, which this server cannot see; the job checks it there.
    if manifest is not None and isinstance(executor, SubprocessExecutionProviderSpec):
        unprovided = await _common.unprovided_host_secrets(
            manifest,
            AgentHardenerConfig.get(),
            async_client,
            workspace=workspace,
            env_file=war_game.env_file,
            models=models,
        )
        if unprovided:
            raise _compilation_error(_common.missing_victim_secrets_error(unprovided))

    groups = _probed_groups(models)
    if not groups:
        return
    try:
        keys = await _common.resolve_probe_model_keys(
            async_client, {choice.api_key_secret or None for _, choice, _ in groups}, workspace=workspace
        )
        await asyncio.to_thread(_preflight_models, groups, keys)
    except AgentHardenerRunError as exc:
        raise _compilation_error(exc) from exc


def _local_victim_needs_key(config: Path) -> bool:
    try:
        if config.is_file():
            return _common.INFERENCE_API_KEY_ENVVAR in declared_secrets(read_manifest_agent(config))
    except (AgentHardenerRunError, OSError, ValueError):
        # YAML parser errors can quote the contents of the supplied file.
        pass
    raise HelixJobCompilationError("Cannot read the local victim manifest. Check the config path and YAML.")


async def _needs_default_key(
    models: WarGameModels | None, manifest: AgentHardenerManifest | None, *, synthesis: bool, local_config: str | None
) -> bool:
    # Safety inherits the analysis key. Synthesis does not run the attack group.
    if not models or not models.analysis or not models.analysis.api_key_secret:
        return True
    if not synthesis and (not models.attack or not models.attack.api_key_secret):
        return True
    # The victim gets its own environment before model-specific overrides are applied.
    if local_config:
        return await asyncio.to_thread(_local_victim_needs_key, Path(local_config))
    return (
        manifest is not None
        and _common.INFERENCE_API_KEY_ENVVAR in manifest.secrets
        and _common.INFERENCE_API_KEY_ENVVAR not in manifest.secret_refs
        and _common.INFERENCE_API_KEY_ENVVAR not in manifest.deployed_secret_refs
    )


async def _step_secrets(
    manifest: AgentHardenerManifest | None,
    run_models: WarGameModels,
    *,
    workspace: str,
    async_sdk: object,
    synthesis: bool,
    local_config: str | None = None,
) -> tuple[list[str], dict[str, object]]:
    """The step's ``secret_refs``, and the step config that pins the models and victim refs they were read from.

    The models are the manifest's stored ones under *run_models*. The task uses the pinned ones rather than the
    manifest's current ones, so an edit while the job is queued cannot point it at a Secret it may not read.
    """
    models = _merge_models(manifest.models if manifest else WarGameModels(), run_models)
    use_default_key = await _needs_default_key(models, manifest, synthesis=synthesis, local_config=local_config)
    try:
        secret_refs = await _common.step_secret_refs(
            AgentHardenerConfig.get(),
            models=models,
            manifest=manifest,
            workspace=workspace,
            async_sdk=async_sdk,
            use_default_key=use_default_key,
        )
    except (AuthenticationError, PermissionDeniedError) as exc:
        raise PermissionError("The caller cannot read a required job Secret.") from exc
    except NemoClientError as exc:
        raise HelixJobDependencyUnavailableError(
            "The Secrets store could not be read to check this job's secrets. Retry shortly."
        ) from exc
    if not synthesis:  # synthesis stores and runs no guardrails
        secret_refs = sorted({*secret_refs, *_common.guardrails_token_refs(AgentHardenerConfig.get()).values()})
    if secret_refs and platform_auth_enabled():
        caller = current_auth_context()
        if caller is None or not caller.principal_id:
            raise PermissionError("An authenticated caller is required to submit a job with Secret grants.")
        # Jobs binds the child's current Secret IDs independently of the parent's grant.
        if _common.is_delegated_workload(caller):
            raise PermissionError("A workload cannot submit a job that needs Secret grants.")
    victim_refs = {**manifest.deployed_secret_refs, **manifest.secret_refs} if manifest else {}
    return secret_refs, {
        "pinned_models": models.model_dump(mode="json", exclude_none=True) if models else None,
        "pinned_secret_refs": victim_refs,
        "use_default_key": use_default_key,
    }


def _compilation_error(exc: AgentHardenerRunError) -> HelixJobCompilationError:
    """Carry a classified error's message and its fix into the submit response."""
    return HelixJobCompilationError(f"{exc} {exc.remediation}".strip())


def _preflight_message(label: str, choice: ModelChoice, verdict: Any) -> str:
    """Compose the operator-facing message for a failed model preflight (lists reachable models)."""
    endpoint = choice.base_url or "the default endpoint"
    if verdict.reason == "auth":
        return f"The {label} model credentials were rejected by {endpoint} ({verdict.detail or 'unauthorized'})."
    if verdict.reason == "unreachable":
        return f"Could not reach the {label} model endpoint {endpoint} ({verdict.detail or 'no response'})."
    available = ", ".join(verdict.available[:20]) or "none"
    return (
        f"The {label} model {choice.model!r} is not available at {endpoint}. "
        f"Models reachable with these credentials: {available}."
    )


def _live_hitlog_fileset(config: dict, sdk: Any, ctx: JobContext, capture: ArtifactCapture) -> str:
    """Save the hitlog a live attack produced; empty for generation-only and replay runs, which have none."""
    if config.get("stop_after_synth") or config.get("replay_hitlog_fileset"):
        return ""
    return _save_hitlog_fileset(sdk, ctx.workspace, capture)


def _results(outcome: RunOutcome) -> dict[str, Any]:
    """The run's log results: its console (``agent-hardener-log``) and, when written, its complete log."""
    refs = {"agent-hardener-log": outcome.log_ref, "agent-hardener-log-full": outcome.full_log_ref}
    return {name: ref.model_dump() for name, ref in refs.items() if ref}


class AgentHardenerRunJob(NemoJob):
    """Run the attack/defend/validate war-game against the configured agent."""

    name = "war-game"  # CLI: `nemo agent-hardener war-game ...`; keeps `run` free for the wrapper command
    job_collection_path = "/jobs"
    description = "Run the Agent Hardener war-game against a deployed agent."
    container = "cpu-tasks"
    spec_schema: ClassVar[type[BaseModel] | None] = WarGameSpec

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,  # WarGameSpec
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        """Single step running the war-game: on the host `nemo agent-hardener setup` provisioned when the platform
        registers a subprocess profile, else in the agent-hardener task image against a configured OpenShell gateway.
        """
        war_game = WarGameSpec.model_validate(spec)
        executor, environment = await _common.task_step_executor(
            _common.WAR_GAME_TASK, step="war-game", profile=profile, async_sdk=async_sdk
        )
        manifest = (
            await _common.load_manifest(
                cast(NemoEntitiesClient, entity_client), workspace=workspace, manifest_id=war_game.manifest_id
            )
            if war_game.manifest_id
            else None
        )
        _common.require_victim_image(executor, step="war-game", manifest=manifest)
        secret_refs, pinned = await _step_secrets(
            manifest,
            war_game.models or WarGameModels(),
            workspace=workspace,
            async_sdk=async_sdk,
            synthesis=False,
            local_config=war_game.config,
        )
        await _reject_bad_inputs(war_game, manifest, executor=executor, workspace=workspace, async_client=async_sdk)

        # Pre-create the run record now (a Studio war-game submits a manifest_id + service driver) so the UI
        # can open its live view immediately; the worker reuses this record via `run_name` in the step config.
        run_name: str | None = None
        if war_game.driver == "service" and manifest is not None and job_name and not war_game.stop_after_synth:
            run_name = await _precreate_run(
                cast(NemoEntitiesClient, entity_client),
                manifest=manifest,
                job_id=job_name,
                source_run=war_game.source_run or "",
            )

        return HelixJobSpec(
            steps=[
                HelixJobStep(
                    name="war-game",
                    executor=executor,
                    config={
                        **war_game.model_dump(mode="json"),
                        **pinned,
                        **({"run_name": run_name} if run_name else {}),
                    },
                    environment=environment,
                    secret_refs=secret_refs,
                ),
            ],
        )

    def run(self, config: dict, *, ctx: JobContext, sdk: Any = None) -> dict:
        """Run the war-game, classifying and surfacing any failure that affects the run's results.

        The whole run is wrapped in one error boundary: a classified :class:`AgentHardenerRunError` (or any
        other exception) is turned into a :class:`RunFailure`, recorded on the run entity (so the
        pre-created ``running`` row is finalized to ``failed`` with a cause, never orphaned) and logged,
        then re-surfaced as a ``failed`` result so the process exits non-zero and the platform job errors.
        """
        artifact_capture = ArtifactCapture()
        try:
            with tempfile.TemporaryDirectory(prefix="agent-hardener-openshell-") as openshell_home:
                return self._execute(
                    config, ctx=ctx, sdk=sdk, artifact_capture=artifact_capture, openshell_home=Path(openshell_home)
                )
        except Exception as exc:
            failure = classify_exception(exc)
            logger.exception("agent-hardener war-game failed [%s]: %s", failure.category, failure.message)
            self._record_failure(ctx, sdk, config, failure, artifact_capture)
            return {
                "status": "failed",
                "returncode": 1,
                "error": {
                    "category": failure.category,
                    "message": failure.message,
                    "remediation": failure.remediation,
                },
            }
        finally:
            _cleanup_artifact_capture(artifact_capture)

    def _record_failure(
        self, ctx: JobContext, sdk: Any, config: dict, failure: RunFailure, artifact_capture: ArtifactCapture
    ) -> None:
        """Finalize the run record as ``failed`` with the classified error, on every channel the user sees.

        Reuses the pre-created record (``run_name``) when present so its live view resolves to the failure
        instead of a perpetual ``running``; otherwise creates a failed record now. Also reports terminal
        ``failed`` progress with the error details. Recording stays best-effort — it must not mask the cause.

        The update replaces the whole record, so the pre-created ``agent``/``port`` are read back and
        carried forward — otherwise a failure would blank the agent the run was targeting.
        """
        prepared = config.get("run_name")
        agent, port = _run_facts(sdk, workspace=ctx.workspace, name=str(prepared)) if prepared else ("", 0)
        data = _run_data(
            agent,
            port or int(config.get("port") or 0),
            str(config.get("config") or ""),
            "failed",
            1,
            ctx.job_id or "",
            _live_hitlog_fileset(config, sdk, ctx, artifact_capture),
            manifest_id=str(config.get("manifest_id") or ""),
            source_run=str(config.get("source_run") or ""),
            failure=failure,
        )
        if prepared:
            _update_run(sdk, workspace=ctx.workspace, name=str(prepared), data=data)
        else:
            _create_run(sdk, workspace=ctx.workspace, data=data)
        self.report_progress(ctx, work_done=0, work_total=1, status="failed", details=failure.as_error_details())

    def _execute(
        self,
        config: dict,
        *,
        ctx: JobContext,
        openshell_home: Path,
        sdk: Any = None,
        artifact_capture: ArtifactCapture | None = None,
    ) -> dict:
        if artifact_capture is None:
            artifact_capture = ArtifactCapture()
        WarGameSpec.model_validate(config)
        plugin_config = AgentHardenerConfig.get()
        _common.require_provisioned(plugin_config)

        # Studio submits a saved manifest_id (materialized here from the stored agent ref); the CLI
        # passes a ready manifest path via `config`.
        manifest_id: str | None = None
        cached_suite: list[dict[str, str]] = []
        rounds = 1
        # Per-run config overrides from the launch dialog: apply over the manifest without persisting.
        config_overrides = {
            key: config[key]
            for key in ("port", "defenders", "attack_intensity", "toolchain_config")
            if config.get(key) is not None
        }
        # Effective model selection = the manifest's stored default merged with the per-run override. Drives
        # both the subprocess env knobs (attack/analysis groups) and the guardrail model, which travels in
        # the manifest as the guardrails defender's config (safety group). Resolved once here so materialize
        # + env stay consistent.
        models = _effective_models(sdk, config, ctx)
        if models is not None:
            config_overrides["models"] = models.model_dump(mode="json")
        elif "pinned_models" in config:
            config_overrides["models"] = {}
        runtime_env = _common.job_runtime_env(
            plugin_config,
            sdk=sdk,
            workspace=ctx.workspace,
            openshell_home=openshell_home,
            use_default_key=config.get("use_default_key", True),
        )
        model_env = {
            **runtime_env,
            **_common.build_model_env(models, sdk=sdk, workspace=ctx.workspace),
            **_common.resolve_secret_refs(sdk, _common.guardrails_token_refs(plugin_config), ctx.workspace),
        }
        validate_only = bool(config.get("validate_only"))
        stale_warning: str | None = None
        secret_values: dict[str, str] = {}
        if config.get("manifest_id"):
            manifest_id = str(config["manifest_id"])
            manifest = _materialize_manifest(sdk, manifest_id, ctx, config_overrides)
            secret_values = _manifest_secret_values(sdk, manifest_id, ctx, config.get("pinned_secret_refs"))
            stale_warning = _agent_staleness_warning(sdk, manifest_id, ctx)
            cached_suite = _cached_benign_suite(sdk, manifest_id, ctx)
            rounds = int(config["rounds"]) if config.get("rounds") else _manifest_rounds(sdk, manifest_id, ctx)
        elif config.get("config"):
            manifest = str(config["config"])
            # No manifest record to read a stored default from, so the spec is the only source. Resolved
            # here rather than left at 1: rounds is an `agent-hardener run` argument, not a manifest field.
            rounds = int(config["rounds"]) if config.get("rounds") else 1
        else:
            raise ValueError(
                "agent-hardener war-game requires a 'manifest_id' or a 'config' manifest path in the spec."
            )

        # Frozen sanity check: seed the chosen composed defenses as the victim baseline and force zero
        # defenders, so the replay measures the fixed defense without generating new mitigations. Always a
        # single round (validation, not iterative hardening).
        if validate_only:
            _seed_validation_manifest(manifest, config.get("defense_guardrails"), config.get("defense_policy"), ctx)
            rounds = 1
        # Native Agent Hardener supports an explicit storage.run_id. Use it in a private sibling manifest so
        # every output path belongs to this invocation, including when local jobs share one project root.
        invocation_manifest = _prepare_artifact_capture(artifact_capture, manifest)
        _apply_enforcement(invocation_manifest, plugin_config, ctx.workspace)
        # agent-hardener reads victim creds from the project dotenv, so write one from the operator env (which
        # carries the provisioned INFERENCE_API_KEY), the manifest's Secrets-store refs and any --env-file.
        _common.warn_shadowed_operator_env(plugin_config)
        _, env_file = _common.prepare_victim_env(
            invocation_manifest,
            _build_native_subprocess_env(plugin_config, runtime_env),
            config.get("env_file"),
            secret_values,
        )
        agent_name, port = _manifest_facts(invocation_manifest)

        # Replay mode: skip the live garak attack and replay a recorded hitlog (uploaded, or a prior run's
        # saved hitlog) against the defended victim. The fileset is downloaded here and passed as `--replay <path>`.
        replay_fileset = config.get("replay_hitlog_fileset") or None
        replay_args = _replay_args(replay_fileset, sdk, ctx)

        # Benign suite: an uploaded suite (if supplied) overrides the manifest's cached suite for this run.
        benign_override = _uploaded_benign_suite(config.get("benign_suite_fileset") or None, sdk, ctx)

        try:
            # `driver: "service"` (Studio) drives the interview/review HITL via the serve service; otherwise the
            # default one-shot `agent-hardener run` (TTY interview when interactive).
            if config.get("driver") == "service":
                outcome = _run_service_driven(
                    invocation_manifest,
                    env_file,
                    plugin_config,
                    ctx,
                    sdk,
                    agent_name,
                    port,
                    manifest_id=manifest_id,
                    cached_suite=cached_suite,
                    stop_after_synth=bool(config.get("stop_after_synth")),
                    prepared_run_name=config.get("run_name") or None,
                    rounds=rounds,
                    replay_args=replay_args,
                    benign_suite_override=benign_override,
                    source_run=str(config.get("source_run") or ""),
                    model_env=model_env,
                )
            else:
                # One-shot `agent-hardener run` consumes a suite; it never synthesizes. Prefer an uploaded override,
                # else fall back to the manifest's cached suite (from a prior `synth-benign`), written to a CSV.
                suite_for_run = benign_override
                if suite_for_run is None and cached_suite:
                    suite_csv = ctx.storage.persistent / "benign-suite.csv"
                    benign_suite.write_suite(suite_csv, cached_suite)
                    suite_for_run = str(suite_csv)
                outcome = _run_one_shot(
                    invocation_manifest,
                    env_file,
                    plugin_config,
                    ctx,
                    replay_args,
                    benign_suite=suite_for_run,
                    model_env=model_env,
                    rounds=rounds,
                )
        finally:  # also when the job is cancelled, which raises SystemExit
            if artifact_capture.run_dir is not None:
                delete_leftover_guardrails(
                    invocation_manifest,
                    artifact_capture.run_dir,
                    _build_native_subprocess_env(plugin_config, model_env),
                )

        # Record the run's garak hitlog so a later run (e.g. the Harden-tab sanity check) can replay it;
        # per-job storage doesn't survive across runs. A replay produces no new hits but carries forward the
        # hitlog it replayed. Saved first so a failure in the artifact saves below cannot skip it.
        if config.get("stop_after_synth"):
            hitlog_fileset = ""
        elif replay_args:
            hitlog_fileset = replay_fileset or ""
        else:
            hitlog_fileset = _live_hitlog_fileset(config, sdk, ctx, artifact_capture)

        # A validate-only run generates no mitigations (defenders: []); it produces the sanity-check
        # validation.json instead. A normal hardening run produces the mitigations artifact.
        if validate_only:
            _save_validation(ctx, artifact_capture)
            # Also persist the exact composed workflow that was validated, so the Harden tab can recover it
            # after a reload and keep "Apply to Agent" enabled without re-running the check.
            _save_composed_guardrails(ctx, config.get("defense_guardrails"))
        elif not config.get("stop_after_synth"):
            _save_mitigations(ctx, artifact_capture)

        # Finalize the up-front record (service path) or create one now (one-shot). Preserve source_run from
        # the config so a validate-only sanity check stays linked to its harden run (the update replaces the
        # whole record, which would otherwise drop the pre-created link).
        data = _run_data(
            agent_name,
            port,
            manifest,
            outcome.status,
            outcome.returncode,
            ctx.job_id or "",
            hitlog_fileset,
            manifest_id or "",
            source_run=str(config.get("source_run") or ""),
            failure=outcome.failure,
        )
        if outcome.record_name:
            _update_run(sdk, workspace=ctx.workspace, name=outcome.record_name, data=data)
            record_name = outcome.record_name
        else:
            record_name = _create_run(sdk, workspace=ctx.workspace, data=data)

        details = {"returncode": str(outcome.returncode)}
        if stale_warning:
            details["warning"] = stale_warning
        if outcome.failure is not None:
            details.update(outcome.failure.as_error_details())
        self.report_progress(ctx, work_done=1, work_total=1, status=outcome.status, details=details)
        result = {
            "status": outcome.status,
            "returncode": outcome.returncode,
            "log_tail": outcome.log_text[-_LOG_TAIL:],
            "results": _results(outcome),
            "run_record": record_name,
        }
        if outcome.failure is not None:  # a subprocess-classified failure surfaces its cause here too
            result["error"] = {
                "category": outcome.failure.category,
                "message": outcome.failure.message,
                "remediation": outcome.failure.remediation,
            }
        return result
