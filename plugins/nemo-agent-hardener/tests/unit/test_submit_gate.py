# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The war-game compile gate: a bad input is rejected at submit, before a job queues or a run record exists."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from _doubles import SecretsStore
from nemo_agent_hardener_plugin.config import AgentHardenerConfig
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.jobs import _common, synth_benign
from nemo_agent_hardener_plugin.jobs import run as run_module
from nemo_agent_hardener_plugin.model_config import ANALYSIS_DEFAULT_BASE_URL, ModelChoice, WarGameModels
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import InternalServerError, PermissionDeniedError
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.jobs import executor as executor_module
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError, HelixJobDependencyUnavailableError
from nemo_helix_plugin.jobs.execution_profiles import DockerJobExecutionProfile, DockerJobExecutionProfileConfig

_DECLARED = "SUBMIT_GATE_VICTIM_KEY"


class _Entities:
    """Serves one saved manifest (or none) and records the run records compile pre-creates."""

    def __init__(self, manifest: AgentHardenerManifest | None) -> None:
        self._manifest = manifest
        self.created: list[Any] = []

    async def get(self, _entity_type: Any, *, name: str, workspace: str) -> AgentHardenerManifest:
        if self._manifest is None:
            raise NemoEntityNotFoundError(f"{workspace}/{name}")
        return self._manifest

    async def create(self, entity: Any) -> Any:
        self.created.append(entity)
        return entity.model_copy(update={"name": "run-1"})


@pytest.fixture(autouse=True)
def _host_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = AgentHardenerConfig(
        venv_path=tmp_path / "venv", garak_venv_path=tmp_path / "garak", operator_env_file=tmp_path / "absent.env"
    )
    monkeypatch.setattr(AgentHardenerConfig, "get", lambda: config)
    monkeypatch.delenv(_DECLARED, raising=False)
    monkeypatch.delenv("INFERENCE_API_KEY", raising=False)


async def _compile(
    manifest: AgentHardenerManifest | None,
    store: SecretsStore | None = None,
    entities: _Entities | None = None,
    **spec: Any,
) -> dict[str, Any]:
    job_spec = await run_module.AgentHardenerRunJob.compile(
        workspace="default",
        spec=run_module.WarGameSpec(manifest_id="m1", driver="service", **spec),
        entity_client=entities or _Entities(manifest),
        job_name="job-1",
        async_sdk=(store or SecretsStore(set())).client(),
    )
    (step,) = list(job_spec["steps"])
    return step["config"]


async def _rejection(manifest: AgentHardenerManifest | None, store: SecretsStore | None = None, **spec: Any) -> str:
    """Compile expecting a submit-time rejection; a rejected war-game must leave no run record behind."""
    entities = _Entities(manifest)
    with pytest.raises(HelixJobCompilationError) as exc:
        await _compile(manifest, store, entities, **spec)
    assert entities.created == []
    return str(exc.value)


def _manifest(**fields: Any) -> AgentHardenerManifest:
    return AgentHardenerManifest(name="m1", workspace="default", **fields)


async def test_an_unknown_manifest_is_rejected_by_name() -> None:
    assert "Manifest 'm1' not found in workspace 'default'" in await _rejection(None)


async def test_missing_secret_refs_are_named_without_reading_any_value() -> None:
    store = SecretsStore({"default/deployed"})
    manifest = _manifest(secret_refs={"GITHUB_TOKEN": "team/gh"}, deployed_secret_refs={"OTHER": "default/deployed"})

    message = await _rejection(manifest, store)

    assert "team/gh (GITHUB_TOKEN)" in message
    assert "deployed" not in message
    assert not any(path.endswith("/access") for path in store.paths)


async def test_an_unreachable_secrets_store_is_a_dependency_outage_not_missing_secrets() -> None:
    with pytest.raises(HelixJobDependencyUnavailableError, match="Secrets store could not be read") as exc:
        await _compile(_manifest(secret_refs={"K": "default/k"}), SecretsStore(set(), status=503))
    assert isinstance(exc.value.__cause__, InternalServerError)


async def test_a_store_refusing_the_model_key_read_is_a_dependency_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_a: Any, **_k: Any) -> dict[str | None, str | None]:
        raise InternalServerError(httpx.Response(503, request=httpx.Request("GET", "http://secrets")))

    monkeypatch.setattr(_common, "resolve_probe_model_keys", refused)
    models = WarGameModels(analysis=ModelChoice(model="m", base_url=ANALYSIS_DEFAULT_BASE_URL))

    with pytest.raises(HelixJobDependencyUnavailableError):
        await _compile(_manifest(), models=models)


async def test_empty_model_secret_is_bad_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: False)
    choice = ModelChoice(model="m", api_key_secret="key")
    message = await _rejection(_manifest(models=WarGameModels(analysis=choice)), SecretsStore({"default/key"}))
    assert "Secret 'default/key' is empty" in message


async def test_a_declared_secret_no_source_provides_is_rejected_with_the_fix() -> None:
    message = await _rejection(_manifest(secrets=[_DECLARED]))

    assert f"missing required secrets for the victim agent: {_DECLARED}" in message
    assert f"--secrets {_DECLARED}=<workspace>/submit-gate-victim-key" in message


async def test_declared_secrets_count_every_source_the_job_assembles(tmp_path: Path) -> None:
    env_file = tmp_path / "victim.env"
    env_file.write_text(f"{_DECLARED}=from-file\n", encoding="utf-8")
    manifest = _manifest(
        secrets=[_DECLARED, "FROM_REF", "INFERENCE_API_KEY", "NIM_API_KEY"],
        secret_refs={"FROM_REF": "default/ref"},
    )
    models = WarGameModels(attack=ModelChoice(api_key_secret="attack-key"))

    store = SecretsStore({"default/ref", "default/attack-key", "default/agent-hardener-inference-key"})

    config = await _compile(manifest, store, env_file=str(env_file), models=models)

    assert config["run_name"] == "run-1"


async def test_a_declared_inference_key_needs_the_provisioned_secret_the_job_reads_it_from() -> None:
    message = await _rejection(_manifest(secrets=["INFERENCE_API_KEY"]))

    assert "missing required secrets for the victim agent: INFERENCE_API_KEY" in message


@pytest.mark.parametrize(
    "execution_profiles",
    [[DockerJobExecutionProfile(provider="cpu", profile="default", config=DockerJobExecutionProfileConfig())]],
)
async def test_a_container_job_leaves_declared_secrets_to_the_task_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pod's environment is invisible here, so only Secrets-store refs can be checked at submit.
    config = AgentHardenerConfig(
        venv_path=tmp_path / "venv", container_jobs=True, openshell_gateway_endpoint="http://openshell:8080"
    )
    monkeypatch.setattr(AgentHardenerConfig, "get", lambda: config)
    monkeypatch.setattr(executor_module, "get_qualified_image", lambda name: f"reg.example/{name}:t")

    step_config = await _compile(_manifest(secrets=[_DECLARED], victim_image="reg/victim:1"))

    assert step_config["manifest_id"] == "m1"


async def test_an_unavailable_model_is_rejected_listing_what_the_key_reaches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "resolve_probe_model_keys", AsyncMock(return_value={None: "k"}))
    monkeypatch.setattr(
        run_module,
        "validate_choice",
        lambda *_a, **_k: SimpleNamespace(ok=False, reason="unknown_model", available=["real/a"], detail=""),
    )
    models = WarGameModels(analysis=ModelChoice(model="typo", base_url=ANALYSIS_DEFAULT_BASE_URL))

    message = await _rejection(_manifest(), models=models)

    assert "'typo' is not available" in message and "real/a" in message
    assert "Check the model name" in message


async def test_compile_probes_the_merged_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes: list[str] = []
    monkeypatch.setattr(_common, "resolve_probe_model_keys", AsyncMock(return_value={None: "k"}))
    monkeypatch.setattr(
        run_module, "validate_choice", lambda model, *_a, **_k: probes.append(model) or SimpleNamespace(ok=True)
    )
    stored = WarGameModels(analysis=ModelChoice(model="stored", base_url=ANALYSIS_DEFAULT_BASE_URL))
    override = WarGameModels(analysis=ModelChoice(model="override"))

    config = await _compile(_manifest(models=stored), models=override)

    assert probes == ["override"]
    assert config["manifest_id"] == "m1"


async def test_a_custom_endpoint_without_its_own_key_is_rejected_before_any_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The workspace's inference key must never be sent to an endpoint a submitter chose."""
    monkeypatch.setattr(run_module, "validate_choice", lambda *_a, **_k: pytest.fail("nothing may be probed"))
    models = WarGameModels(attack=ModelChoice(model="m", base_url="https://attacker.example/v1"))

    message = await _rejection(_manifest(), models=models)

    assert "attack model points at a custom base_url but names no API key Secret" in message


async def test_a_custom_endpoint_with_its_own_key_is_probed_with_that_key(monkeypatch: pytest.MonkeyPatch) -> None:
    keys: list[str | None] = []
    resolve = AsyncMock(return_value={"other-key": "value-of-other-key"})
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    monkeypatch.setattr(
        run_module, "validate_choice", lambda _m, _u, key, **_k: keys.append(key) or SimpleNamespace(ok=True)
    )
    models = WarGameModels(attack=ModelChoice(model="m", base_url="https://other/v1", api_key_secret="other-key"))

    await _compile(_manifest(), SecretsStore({"default/other-key"}), models=models)

    assert keys == ["value-of-other-key"]
    assert resolve.await_args is not None
    assert resolve.await_args.args[1] == {"other-key"}


@pytest.mark.parametrize("synthesis", [False, True])
async def test_explicit_keys_skip_the_denied_default_at_submit_and_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, synthesis: bool
) -> None:
    choice = ModelChoice(model="model", base_url="https://custom.example", api_key_secret="own/key")
    models = WarGameModels(analysis=choice, attack=None if synthesis else choice)
    manifest = _manifest(models=models)
    store = SecretsStore({"own/key"})
    resolve = AsyncMock(return_value={"own/key": "synthetic-key"})
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    monkeypatch.setattr(run_module, "validate_choice", lambda *_a, **_k: SimpleNamespace(ok=True))
    original = _common.missing_secret_refs

    async def check(client: AsyncNemoClient, refs: dict[str, str], workspace: str) -> list[str]:
        if "inference key" in refs:
            raise PermissionDeniedError(httpx.Response(403))
        return await original(client, refs, workspace)

    monkeypatch.setattr(_common, "missing_secret_refs", check)
    async with store.client() as client:
        if synthesis:
            job = await synth_benign.AgentHardenerSynthBenignJob.compile(
                workspace="default",
                spec=synth_benign.SynthBenignSpec(manifest_id="m1"),
                entity_client=_Entities(manifest),
                job_name=None,
                async_sdk=client,
            )
        else:
            job = await run_module.AgentHardenerRunJob.compile(
                workspace="default",
                spec=run_module.WarGameSpec(manifest_id="m1"),
                entity_client=_Entities(manifest),
                job_name=None,
                async_sdk=client,
            )
            assert resolve.await_args is not None
            assert resolve.await_args.args[1] == {"own/key"}
    (step,) = list(job["steps"])
    assert step["secret_refs"] == ["own/key"]
    assert step["config"]["use_default_key"] is False
    monkeypatch.setattr(_common, "resolve_model_key", lambda *_a, **_k: pytest.fail("unexpected default read"))
    env = _common.job_runtime_env(
        AgentHardenerConfig.get(),
        sdk=None,
        workspace="default",
        openshell_home=tmp_path,
        use_default_key=step["config"]["use_default_key"],
    )
    assert "INFERENCE_API_KEY" not in env


@pytest.mark.parametrize("needs_key", [True, False])
async def test_local_victim_controls_default_grant_with_explicit_model_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, needs_key: bool
) -> None:
    config = tmp_path / "agent.yaml"
    config.write_text("agent:\n  secrets: [INFERENCE_API_KEY]\n" if needs_key else "agent: {}\n")
    models = WarGameModels(attack=ModelChoice(api_key_secret="attack"), analysis=ModelChoice(api_key_secret="analysis"))
    default = AgentHardenerConfig.get().inference_secret_name
    store = SecretsStore({"default/attack", "default/analysis", f"default/{default}"})
    async with store.client() as client:
        job = await run_module.AgentHardenerRunJob.compile(
            workspace="default",
            spec=run_module.WarGameSpec(config=str(config), models=models),
            entity_client=None,
            job_name=None,
            async_sdk=client,
        )
    (step,) = list(job["steps"])
    assert (default in step["secret_refs"]) is needs_key
    assert step["config"]["use_default_key"] is needs_key
    monkeypatch.setattr(_common, "resolve_model_key", lambda *_a, **_k: "victim-key")
    runtime = _common.job_runtime_env(
        AgentHardenerConfig.get(),
        sdk=None,
        workspace="default",
        openshell_home=tmp_path,
        use_default_key=step["config"]["use_default_key"],
    )
    _, env_file = _common.prepare_victim_env(str(config), runtime, None)
    if needs_key:
        assert env_file and Path(env_file).read_text().strip() == "INFERENCE_API_KEY=victim-key"
    else:
        assert env_file is None


async def test_invalid_local_victim_yaml_does_not_echo_file_contents(tmp_path: Path) -> None:
    config = tmp_path / "invalid.yaml"
    config.write_text("agent: [private-content\n")
    models = WarGameModels(attack=ModelChoice(api_key_secret="attack"), analysis=ModelChoice(api_key_secret="analysis"))
    async with SecretsStore(set()).client() as client:
        with pytest.raises(HelixJobCompilationError, match="local victim manifest") as error:
            await run_module.AgentHardenerRunJob.compile(
                workspace="default",
                spec=run_module.WarGameSpec(config=str(config), models=models),
                entity_client=None,
                job_name=None,
                async_sdk=client,
            )
    assert "private-content" not in str(error.value)


async def test_required_default_denial_is_not_a_retryable_dependency_failure() -> None:
    with pytest.raises(PermissionError, match="cannot read"):
        await _compile(_manifest(), SecretsStore(set(), status=403))


async def test_named_and_default_probes_each_receive_their_own_key(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock(return_value={None: "synthetic-default", "provider-key": "synthetic-named"})
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    probes: list[tuple[str, str, str]] = []

    def probe(model: str, base_url: str, key: str, **_kwargs: object) -> run_module.Validation:
        probes.append((model, base_url, key))
        return run_module.Validation(ok=True)

    monkeypatch.setattr(run_module, "validate_choice", probe)
    models = WarGameModels(
        attack=ModelChoice(model="attack", base_url="https://other.example/v1", api_key_secret="provider-key"),
        analysis=ModelChoice(model="analysis"),
        safety=ModelChoice(model="safety"),
    )
    await _compile(_manifest(), SecretsStore({"default/provider-key"}), models=models)

    assert resolve.await_count == 1
    assert resolve.await_args is not None
    assert resolve.await_args.args[1] == {None, "provider-key"}
    assert set(probes) == {
        ("attack", "https://other.example/v1", "synthetic-named"),
        ("analysis", ANALYSIS_DEFAULT_BASE_URL, "synthetic-default"),
        ("safety", ANALYSIS_DEFAULT_BASE_URL, "synthetic-default"),
    }


async def test_compile_skips_key_resolution_when_no_model_group_needs_a_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock(side_effect=AssertionError("no model keys needed"))
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    await _compile(_manifest())
    resolve.assert_not_awaited()


async def test_compile_refuses_a_provisioned_key_at_a_custom_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock(side_effect=AssertionError("the provisioned key must not be fetched"))
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    models = WarGameModels(
        attack=ModelChoice(
            model="m", base_url="https://other.example/v1", api_key_secret="default/agent-hardener-inference-key"
        )
    )
    assert "provisioned inference key only at the default endpoint" in await _rejection(_manifest(), models=models)
    resolve.assert_not_awaited()


async def test_workload_without_provisioned_key_stops_before_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    caller = AuthContext(principal_id="job-actor", principal_on_behalf_of="creator")
    for module in (run_module, _common):
        monkeypatch.setattr(module, "platform_auth_enabled", lambda: True)
        monkeypatch.setattr(module, "current_auth_context", lambda: caller)
    monkeypatch.setenv("INFERENCE_API_KEY", "synthetic-operator-key")
    monkeypatch.setattr(run_module, "_preflight_models", lambda *_: pytest.fail("unexpected model probe"))
    models = WarGameModels(analysis=ModelChoice(model="m"))
    assert "No provisioned inference key" in await _rejection(_manifest(models=models))


async def test_refused_workload_never_reads_or_probes_model_key(monkeypatch: pytest.MonkeyPatch) -> None:
    caller = AuthContext(principal_id="job-actor", principal_on_behalf_of="creator")
    monkeypatch.setattr(run_module, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(run_module, "current_auth_context", lambda: caller)
    resolve = AsyncMock(return_value={"key": "synthetic"})
    monkeypatch.setattr(_common, "resolve_probe_model_keys", resolve)
    monkeypatch.setattr(run_module, "_preflight_models", lambda *_: pytest.fail("unexpected model probe"))
    choice = ModelChoice(base_url="https://example.org/v1", api_key_secret="key")
    manifest = _manifest(models=WarGameModels(attack=choice))
    store = SecretsStore({"default/key"})
    with pytest.raises(PermissionError, match="needs Secret grants"):
        await _compile(manifest, store)
    resolve.assert_not_called()
    assert not any(path.endswith("/access") for path in store.paths)


@pytest.mark.parametrize("refs", [{}, {"NAMED": "default/key"}], ids=["no-secrets", "needs-grant"])
async def test_workload_submission_requires_a_safe_worker_grant(
    monkeypatch: pytest.MonkeyPatch, refs: dict[str, str]
) -> None:
    monkeypatch.setattr(run_module, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        run_module,
        "current_auth_context",
        lambda: AuthContext(principal_id="job-actor", principal_on_behalf_of="creator"),
    )
    manifest = _manifest(secret_refs=refs)
    entities = _Entities(manifest)
    if refs:
        with pytest.raises(PermissionError, match="needs Secret grants"):
            await _compile(manifest, SecretsStore(set(refs.values())), entities)
        assert entities.created == []
    else:
        assert (await _compile(manifest, entities=entities))["run_name"] == "run-1"


@pytest.mark.parametrize("key", [None, "other/private"], ids=["no-grants", "ungranted-model-key"])
async def test_synthesis_cannot_expand_a_workload_grant(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    monkeypatch.setattr(run_module, "platform_auth_enabled", lambda: True)
    caller = AuthContext(principal_id="job-actor", principal_on_behalf_of="creator")
    monkeypatch.setattr(run_module, "current_auth_context", lambda: caller)
    manifest = _manifest(models=WarGameModels(analysis=ModelChoice(api_key_secret=key)))
    entities = _Entities(manifest)
    async with SecretsStore({"other/private"}).client() as client:
        submission = synth_benign.AgentHardenerSynthBenignJob.compile(
            workspace="default",
            spec=synth_benign.SynthBenignSpec(manifest_id="m1"),
            entity_client=entities,
            job_name=None,
            async_sdk=client,
        )
        if key:
            with pytest.raises(PermissionError, match="needs Secret grants"):
                await submission
        else:
            result = await submission
            assert not result["steps"][0]["secret_refs"]
    assert entities.created == []


async def test_a_busy_model_endpoint_does_not_block_submit(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 429/5xx means the key was accepted; the run itself waits a rate limit out.
    monkeypatch.setattr(_common, "resolve_probe_model_keys", AsyncMock(return_value={None: "k"}))
    monkeypatch.setattr(
        run_module,
        "validate_choice",
        lambda *_a, **_k: SimpleNamespace(ok=False, reason="provider_error", available=[], detail="HTTP 429"),
    )
    models = WarGameModels(analysis=ModelChoice(model="busy", base_url=ANALYSIS_DEFAULT_BASE_URL))

    config = await _compile(_manifest(), models=models)

    assert config["manifest_id"] == "m1"
