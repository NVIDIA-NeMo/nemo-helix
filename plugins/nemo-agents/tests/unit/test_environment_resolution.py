# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for AgentEnvironment resolution and config merge."""

from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from nemo_agents_plugin.entities import (
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    AgentComputeSpec,
    AgentEnvironment,
    AgentEnvironmentInline,
    AgentEnvironmentSpec,
    ComputeResources,
    ComputeSpecInline,
    EnvironmentSpecInline,
    McpFulfillment,
    ModelProviderOverride,
)
from nemo_agents_plugin.environment_resolution import (
    EnvironmentResolutionError,
    environment_secret_refs,
    layer_environment_specs,
    merge_environment_spec_into_agent_config,
    qualify_environment_secrets,
    resolve_environment,
    resolve_layered_environment,
)
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.openshell.environment import ProviderFulfillment


def _agent_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "config_format": NEMO_AGENTS_SPEC_CONFIG_FORMAT,
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
        "environment": {"provider": "local"},
    }
    config.update(overrides)
    return config


# ---------------------------------------------------------------------------
# resolve_environment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_none_returns_empty() -> None:
    resolved = await resolve_environment(None, workspace="default", entity_client=AsyncMock())
    assert resolved.environment_spec is None
    assert resolved.compute_spec is None


@pytest.mark.asyncio
async def test_resolve_inline_environment_with_inline_specs() -> None:
    environment = AgentEnvironmentInline(
        environment_spec=EnvironmentSpecInline(env={"FOO": "bar"}),
        compute_spec=ComputeSpecInline(resources=ComputeResources(limits={"cpu": "2"})),
    )
    resolved = await resolve_environment(environment, workspace="default", entity_client=AsyncMock())
    assert resolved.environment_spec is not None
    assert resolved.environment_spec.env == {"FOO": "bar"}
    assert resolved.compute_spec is not None
    assert resolved.compute_spec.resources.limits == {"cpu": "2"}


@pytest.mark.asyncio
async def test_resolve_environment_ref_dereferences_all_entities() -> None:
    env_entity = AgentEnvironment(
        name="env1",
        workspace="default",
        environment_spec="default/espec",
        compute_spec="default/cspec",
    )
    espec = AgentEnvironmentSpec(name="espec", workspace="default", env={"A": "1"})
    espec = AgentEnvironmentSpec.model_validate(espec.model_dump() | {"id": "stored-spec", "db_version": 2})
    cspec = AgentComputeSpec(name="cspec", workspace="default", resources=ComputeResources(requests={"cpu": "1"}))

    entity_client = AsyncMock()
    entity_client.get = AsyncMock(side_effect=[env_entity, espec, cspec])

    resolved = await resolve_environment("default/env1", workspace="default", entity_client=entity_client)

    assert resolved.environment_spec is not None
    assert resolved.environment_spec.env == {"A": "1"}
    assert resolved.compute_spec is not None
    assert resolved.compute_spec.resources.requests == {"cpu": "1"}
    # AgentEnvironment, then its two specs.
    assert entity_client.get.await_count == 3


@pytest.mark.asyncio
async def test_resolve_missing_environment_ref_raises() -> None:
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(side_effect=NemoEntityNotFoundError("gone"))
    with pytest.raises(EnvironmentResolutionError, match="AgentEnvironment 'env1' not found"):
        await resolve_environment("default/env1", workspace="default", entity_client=entity_client)


@pytest.mark.asyncio
async def test_resolve_missing_spec_ref_raises() -> None:
    env_entity = AgentEnvironment(name="env1", workspace="default", environment_spec="default/missing")
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(side_effect=[env_entity, NemoEntityNotFoundError("gone")])
    with pytest.raises(EnvironmentResolutionError, match="AgentEnvironmentSpec 'missing' not found"):
        await resolve_environment("default/env1", workspace="default", entity_client=entity_client)


# ---------------------------------------------------------------------------
# merge_environment_spec_into_agent_config
# ---------------------------------------------------------------------------


def test_merge_none_spec_returns_config_unchanged() -> None:
    config = _agent_config()
    result = merge_environment_spec_into_agent_config(config, None)
    assert result.config is config
    assert result.secrets == {}


def test_merge_ignores_non_fabric_config() -> None:
    config = {"config_format": "nat-workflow-v1", "functions": {}}
    spec = EnvironmentSpecInline(env={"FOO": "bar"}, secrets={"TOK": "default/tok"})
    result = merge_environment_spec_into_agent_config(config, spec)
    # Non-fabric config is left unchanged, but top-level secrets are still collected.
    assert result.config is config
    assert result.secrets == {"TOK": "default/tok"}


def _provider_spec(**overrides: Any) -> EnvironmentSpecInline:
    data = {
        "secrets": {"OTHER": "team/other-token"},
        "providers": {"service": {"profile": "service-read", "credentials": {"API_TOKEN": "team/service-token"}}},
    }
    data.update(overrides)
    data["settings"] = {"openshell": {"providers": data.pop("providers")}}
    return EnvironmentSpecInline.model_validate(data)


def test_provider_secrets_are_separate_from_agent_config_and_env_injection() -> None:
    config = _agent_config()
    original = deepcopy(config)
    spec = _provider_spec()
    original_spec = spec.model_dump()
    result = merge_environment_spec_into_agent_config(config, spec, workspace="team")

    assert result.secrets == {"OTHER": "team/other-token"}
    assert result.providers["service"].profile == "service-read"
    assert result.providers["service"].credentials == {"API_TOKEN": "team/service-token"}
    assert result.config == original
    assert "team/service-token" not in str(result.config)
    assert spec.model_dump() == original_spec
    assert config == original
    # Returned containers do not alias the caller's spec.
    result.providers["service"].credentials.clear()
    assert spec.model_dump() == original_spec


@pytest.mark.parametrize(
    "fulfillment",
    [
        {"profile": "", "credentials": {"API_TOKEN": "team/service-token"}},
        {"profile": "service read", "credentials": {"API_TOKEN": "team/service-token"}},
        {"profile": "service-read", "credentials": {}},
        {"profile": "service-read", "credentials": {"bad-name": "team/service-token"}},
        {"profile": "service-read", "credentials": {"API_TOKEN": ""}},
        {"profile": "service-read", "credentials": {"API_TOKEN": " "}},
        {"profile": "service-read", "credentials": {"API_TOKEN": "team/"}},
        {"profile": "service-read", "credentials": {"API_TOKEN": "team/extra/service-token"}},
        {"profile": "service-read", "credentials": {"API_TOKEN": "team/service-token"}, "typo": True},
    ],
)
def test_provider_fulfillment_rejects_invalid_bindings(fulfillment: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        merge_environment_spec_into_agent_config(_agent_config(), _provider_spec(providers={"service": fulfillment}))


def test_provider_fulfillment_rejects_duplicate_slots() -> None:
    provider = ProviderFulfillment(profile="service-read", credentials={"API_TOKEN": "team/service-token"})
    with pytest.raises(ValueError, match="duplicate credential slots"):
        merge_environment_spec_into_agent_config(
            _agent_config(), _provider_spec(providers={"one": provider, "two": provider})
        )


@pytest.mark.parametrize("location", ["environment", "mcp"])
def test_provider_slot_cannot_be_plaintext_env(location: str) -> None:
    config = _agent_config()
    if location == "environment":
        config["environment"]["env"] = {"API_TOKEN": "plaintext"}
    else:
        config["mcp"] = {"servers": {"tool": {"env": {"API_TOKEN": "plaintext"}}}}
    with pytest.raises(EnvironmentResolutionError, match="plaintext"):
        merge_environment_spec_into_agent_config(config, _provider_spec())


@pytest.mark.parametrize("provider_ref", ["team/service-token", "service-token"])
@pytest.mark.parametrize("ref", ["team/service-token", "service-token"])
def test_provider_credential_cannot_be_exposed_under_another_env_alias(provider_ref: str, ref: str) -> None:
    spec = _provider_spec(
        secrets={"ALIAS": ref},
        providers={"service": {"profile": "service-read", "credentials": {"API_TOKEN": provider_ref}}},
    )
    with pytest.raises(EnvironmentResolutionError, match="conflicts with a provider credential"):
        merge_environment_spec_into_agent_config(_agent_config(), spec, workspace="team")


def test_provider_slot_cannot_collide_with_a_different_env_secret() -> None:
    spec = _provider_spec(secrets={"API_TOKEN": "team/other-token"})
    with pytest.raises(EnvironmentResolutionError, match="conflicts with a provider credential"):
        merge_environment_spec_into_agent_config(_agent_config(), spec, workspace="team")


@pytest.mark.parametrize("ref", ["team/service-token", "service-token"])
def test_provider_secret_cannot_also_fulfill_mcp(ref: str) -> None:
    config = _agent_config(mcp={"servers": {"tool": {}}})
    spec = _provider_spec(
        mcp={"tool": {"url": "https://service.example/mcp", "secrets": {"ALIAS": ref}}},
    )
    with pytest.raises(EnvironmentResolutionError, match="provider credential"):
        merge_environment_spec_into_agent_config(config, spec, workspace="team")


def test_provider_secret_names_in_other_workspaces_are_distinct() -> None:
    spec = _provider_spec(secrets={"OTHER": "other/service-token"})
    result = merge_environment_spec_into_agent_config(_agent_config(), spec, workspace="team")
    assert result.secrets == {"OTHER": "other/service-token"}


def test_provider_fulfillments_reject_unsupported_config_format() -> None:
    with pytest.raises(EnvironmentResolutionError, match="require a nemo-agents-spec-v1"):
        merge_environment_spec_into_agent_config({"config_format": "nat-workflow-v1"}, _provider_spec())


def test_merge_env_spec_wins_on_collision() -> None:
    config = _agent_config(environment={"provider": "local", "env": {"SHARED": "agent"}})
    spec = EnvironmentSpecInline(env={"SHARED": "spec", "ONLY_SPEC": "spec"})
    result = merge_environment_spec_into_agent_config(config, spec)
    # EnvironmentSpec overrides the Agent's value on collision; unique keys merge.
    assert result.config["environment"]["env"] == {"SHARED": "spec", "ONLY_SPEC": "spec"}
    # Original is not mutated (deep copy).
    assert config["environment"]["env"] == {"SHARED": "agent"}


def test_merge_environment_mirror_fields_override_agent() -> None:
    config = _agent_config(environment={"provider": "docker", "connection": {"agentkey": "a"}})
    spec = EnvironmentSpecInline(
        provider="k8s",
        workspace_path="/ws",
        artifacts_path="/artifacts",
        control_location="in_env_control",
        ownership="fabric_owned",
        connection={"url": "http://x"},
    )
    env = merge_environment_spec_into_agent_config(config, spec).config["environment"]
    # EnvironmentSpec overrides the Agent's explicitly-set provider.
    assert env["provider"] == "k8s"
    # workspace_path/artifacts_path map onto workspace/artifacts.
    assert env["workspace"] == "/ws"
    assert env["artifacts"] == "/artifacts"
    assert env["control_location"] == "in_env_control"
    assert env["ownership"] == "fabric_owned"
    # Dict fields: Agent keys survive, spec keys win on collision.
    assert env["connection"] == {"agentkey": "a", "url": "http://x"}


def test_merge_environment_mirror_field_unset_spec_keeps_agent_default() -> None:
    # A spec that leaves a scalar unset must not clobber the Agent's value.
    config = _agent_config(environment={"workspace": "/agent-ws"})
    spec = EnvironmentSpecInline(workspace_path="/ws")  # provider left unset
    env = merge_environment_spec_into_agent_config(config, spec).config["environment"]
    assert env["workspace"] == "/ws"


def test_merge_omitted_provider_does_not_clobber_agent() -> None:
    # Regression: provider defaults to "local" (non-None). A spec that never set
    # provider must not overwrite the Agent's explicit "docker".
    config = _agent_config(environment={"provider": "docker"})
    spec = EnvironmentSpecInline(env={"FOO": "bar"})  # provider not set
    env = merge_environment_spec_into_agent_config(config, spec).config["environment"]
    assert env["provider"] == "docker"


def test_merge_explicit_provider_overrides_agent() -> None:
    config = _agent_config(environment={"provider": "docker"})
    spec = EnvironmentSpecInline(provider="k8s")  # explicitly set
    env = merge_environment_spec_into_agent_config(config, spec).config["environment"]
    assert env["provider"] == "k8s"


def test_merge_model_provider_override_overrides_agent() -> None:
    config = _agent_config()
    spec = EnvironmentSpecInline(
        model_provider_override=ModelProviderOverride(
            base_url="https://api.example.com",
            provider="anthropic",
            api_key="MY_SECRET",
        )
    )
    model = merge_environment_spec_into_agent_config(config, spec).config["models"]["default"]
    assert model["base_url"] == "https://api.example.com"
    # EnvironmentSpec's provider overrides the Agent's.
    assert model["provider"] == "anthropic"
    assert model["api_key_env"] == "MY_SECRET"


def test_merge_top_level_secrets_collected_not_in_config() -> None:
    config = _agent_config()
    spec = EnvironmentSpecInline(secrets={"APP_TOKEN": "default/app-token"})
    result = merge_environment_spec_into_agent_config(config, spec)
    assert result.secrets == {"APP_TOKEN": "default/app-token"}
    # Secret refs never land in the config as plaintext env values.
    assert "APP_TOKEN" not in result.config.get("environment", {}).get("env", {})


def test_merge_mcp_fulfills_declared_server_env_wins_and_secrets_collected() -> None:
    config = _agent_config(
        mcp={
            "servers": {
                "search": {
                    "transport": "streamable-http",
                    "url": "http://agent-url",
                    "custom_headers": {"Authorization": "Bearer ${SEARCH_TOKEN}"},
                }
            }
        }
    )
    spec = EnvironmentSpecInline(
        mcp={
            "search": McpFulfillment(
                url="http://env-url",
                env={"E": "1"},
                secrets={"SEARCH_TOKEN": "default/search-token"},
            ),
            # Fulfillment for a server the Agent did not declare — must be ignored.
            "undeclared": McpFulfillment(url="http://new-url"),
        }
    )
    result = merge_environment_spec_into_agent_config(config, spec)
    servers = result.config["mcp"]["servers"]
    # Fulfillment url overrides the Agent's; non-secret env merges in.
    assert servers["search"]["url"] == "http://env-url"
    assert servers["search"]["env"] == {"E": "1"}
    assert servers["search"]["custom_headers"] == {"Authorization": "Bearer ${SEARCH_TOKEN}"}
    # The secret ref is collected for process-env injection, NOT written into the
    # server config as a literal reference string (env-var-name indirection).
    assert "SEARCH_TOKEN" not in servers["search"]["env"]
    assert result.secrets == {"SEARCH_TOKEN": "default/search-token"}
    # An environment cannot add MCP servers the Agent never declared.
    assert "undeclared" not in servers


def test_merge_conflicting_secret_reference_raises() -> None:
    # The same env var name bound to two different secret refs is ambiguous.
    config = _agent_config(mcp={"servers": {"search": {"transport": "streamable-http", "url": "http://a"}}})
    spec = EnvironmentSpecInline(
        secrets={"TOKEN": "default/one"},
        mcp={"search": McpFulfillment(url="http://a", secrets={"TOKEN": "default/two"})},
    )
    with pytest.raises(EnvironmentResolutionError, match="conflicting references"):
        merge_environment_spec_into_agent_config(config, spec)


def test_merge_same_secret_reference_twice_is_ok() -> None:
    # Identical ref for the same name is not a conflict.
    config = _agent_config(mcp={"servers": {"search": {"transport": "streamable-http", "url": "http://a"}}})
    spec = EnvironmentSpecInline(
        secrets={"TOKEN": "default/same"},
        mcp={"search": McpFulfillment(url="http://a", secrets={"TOKEN": "default/same"})},
    )
    result = merge_environment_spec_into_agent_config(config, spec)
    assert result.secrets == {"TOKEN": "default/same"}


def test_merge_rejects_top_level_plaintext_and_secret_same_name() -> None:
    # Same name bound both as plaintext env and as a secret is ambiguous.
    config = _agent_config()
    spec = EnvironmentSpecInline(env={"TOKEN": "plain"}, secrets={"TOKEN": "default/token"})
    with pytest.raises(EnvironmentResolutionError, match="both as a secret and as a plaintext"):
        merge_environment_spec_into_agent_config(config, spec)


def test_merge_rejects_agent_plaintext_and_spec_secret_same_name() -> None:
    # The plaintext binding can come from the Agent config, not just the spec.
    config = _agent_config(environment={"env": {"TOKEN": "agent-plain"}})
    spec = EnvironmentSpecInline(secrets={"TOKEN": "default/token"})
    with pytest.raises(EnvironmentResolutionError, match="both as a secret and as a plaintext"):
        merge_environment_spec_into_agent_config(config, spec)


def test_merge_rejects_mcp_plaintext_and_secret_same_name() -> None:
    config = _agent_config(mcp={"servers": {"search": {"transport": "streamable-http", "url": "http://a"}}})
    spec = EnvironmentSpecInline(
        mcp={"search": McpFulfillment(url="http://a", env={"TOKEN": "plain"}, secrets={"TOKEN": "default/token"})},
    )
    with pytest.raises(EnvironmentResolutionError, match="both as a secret and as a plaintext"):
        merge_environment_spec_into_agent_config(config, spec)


def test_merge_no_environment_reference_is_identical_to_today() -> None:
    # Baseline agent config with no environment merged behaves unchanged.
    config = _agent_config()
    result = merge_environment_spec_into_agent_config(config, None)
    assert result.config == config
    assert result.secrets == {}


class TestRuntimeBaseDir:
    """Fabric resolves both reads and writes against the agent root, so a root the
    runtime cannot write to breaks session startup rather than config loading."""

    @staticmethod
    def _unwritable_root(tmp_path: Path, name: str = "mounted") -> Path:
        mounted = tmp_path / name
        (mounted / "skills").mkdir(parents=True)
        (mounted / "agent.yaml").write_text("config_format: nemo-agents-spec-v1\n")
        (mounted / "skills" / "SKILL.md").write_text(f"# {name}\n")
        # Mirrors a ConfigMap subPath parent: readable and executable, not writable.
        mounted.chmod(0o555)
        return mounted

    def test_a_writable_agent_root_is_used_as_is(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import resolve_runtime_base_dir

        config = tmp_path / "agent.yaml"
        config.write_text("config_format: nemo-agents-spec-v1\n")

        base_dir = resolve_runtime_base_dir(config)

        assert base_dir.path == tmp_path
        assert base_dir.staged is False

    def test_an_unwritable_agent_root_is_staged_somewhere_writable(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import resolve_runtime_base_dir

        mounted = self._unwritable_root(tmp_path)
        try:
            base_dir = resolve_runtime_base_dir(mounted / "agent.yaml")

            assert base_dir.path != mounted
            assert base_dir.staged is True
            assert os.access(base_dir.path, os.W_OK)
            # Sibling artifacts must survive the move or skills.paths stops resolving.
            assert (base_dir.path / "skills" / "SKILL.md").read_text() == "# mounted\n"
            assert (base_dir.path / "agent.yaml").exists()
        finally:
            mounted.chmod(0o755)

    def test_each_lifecycle_stages_to_its_own_directory(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import resolve_runtime_base_dir

        mounted = self._unwritable_root(tmp_path)
        try:
            first = resolve_runtime_base_dir(mounted / "agent.yaml")
            second = resolve_runtime_base_dir(mounted / "agent.yaml")

            assert first.path != second.path
        finally:
            mounted.chmod(0o755)

    def test_a_staged_root_never_inherits_an_earlier_pass(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import (
            release_runtime_base_dir,
            resolve_runtime_base_dir,
        )

        mounted = self._unwritable_root(tmp_path)
        try:
            first = resolve_runtime_base_dir(mounted / "agent.yaml")
            (first.path / "skills" / "STALE.md").write_text("# dropped skill\n")
            release_runtime_base_dir(first)

            second = resolve_runtime_base_dir(mounted / "agent.yaml")

            assert not (second.path / "skills" / "STALE.md").exists()
            assert (second.path / "skills" / "SKILL.md").exists()
        finally:
            mounted.chmod(0o755)

    def test_two_agent_roots_stage_to_separate_directories(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import resolve_runtime_base_dir

        roots = [self._unwritable_root(tmp_path, name) for name in ("first", "second")]
        try:
            first = resolve_runtime_base_dir(roots[0] / "agent.yaml")
            second = resolve_runtime_base_dir(roots[1] / "agent.yaml")

            assert first.path != second.path
            assert (first.path / "skills" / "SKILL.md").read_text() == "# first\n"
            assert (second.path / "skills" / "SKILL.md").read_text() == "# second\n"
        finally:
            for mounted in roots:
                mounted.chmod(0o755)

    def test_releasing_a_staged_root_removes_it(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import (
            release_runtime_base_dir,
            resolve_runtime_base_dir,
        )

        mounted = self._unwritable_root(tmp_path)
        try:
            base_dir = resolve_runtime_base_dir(mounted / "agent.yaml")
            release_runtime_base_dir(base_dir)

            assert not base_dir.path.exists()
        finally:
            mounted.chmod(0o755)

    def test_releasing_an_in_place_root_leaves_the_agent_alone(self, tmp_path: Path) -> None:
        from nemo_agents_plugin.fabric.environment import (
            release_runtime_base_dir,
            resolve_runtime_base_dir,
        )

        config = tmp_path / "agent.yaml"
        config.write_text("config_format: nemo-agents-spec-v1\n")

        base_dir = resolve_runtime_base_dir(config)
        release_runtime_base_dir(base_dir)

        assert config.exists()
        assert tmp_path.exists()


@pytest.mark.parametrize("with_provider", [False, True])
def test_openshell_rejects_any_unbound_secret(with_provider: bool) -> None:
    spec = _provider_spec() if with_provider else EnvironmentSpecInline(secrets={"TOKEN": "team/token"})
    result = merge_environment_spec_into_agent_config(_agent_config(), spec)
    with pytest.raises(EnvironmentResolutionError, match="external injection bindings"):
        result.require_runtime_support("openshell")


@pytest.mark.parametrize("ref", ["team/service-token", "service-token"])
def test_openshell_settings_are_consumed_outside_agent_config(ref: str) -> None:
    spec = _provider_spec(
        secrets={},
        providers={"service": {"profile": "service-read", "credentials": {"API_TOKEN": ref}}},
    )
    spec.settings["unrelated"] = "kept"
    result = merge_environment_spec_into_agent_config(_agent_config(), spec)
    result.require_runtime_support("openshell")
    assert result.config["environment"]["settings"] == {"unrelated": "kept"}
    assert result.secrets == {}
    assert result.providers["service"].credentials == {"API_TOKEN": ref}
    assert "openshell" in spec.settings


def test_openshell_rejects_mcp_process_secret() -> None:
    spec = EnvironmentSpecInline(mcp={"tool": {"url": "https://service.example", "secrets": {"TOKEN": "team/token"}}})
    result = merge_environment_spec_into_agent_config(_agent_config(mcp={"servers": {"tool": {}}}), spec)
    with pytest.raises(EnvironmentResolutionError, match="external injection bindings"):
        result.require_runtime_support("openshell")
    result.require_runtime_support("docker")


# ---------------------------------------------------------------------------
# Agent default environment layering
# ---------------------------------------------------------------------------


def test_layer_returns_the_side_that_is_set() -> None:
    spec = EnvironmentSpecInline(env={"A": "1"})
    assert layer_environment_specs(None, spec) is spec
    assert layer_environment_specs(spec, None) is spec
    assert layer_environment_specs(None, None) is None


def test_layer_merges_keys_with_the_override_winning() -> None:
    base = EnvironmentSpecInline(
        env={"REGION": "us", "TOKEN": "plain"},
        secrets={"API_KEY": "ws/key", "OTHER": "ws/other"},
        mcp={"github": McpFulfillment(url="https://base"), "jira": McpFulfillment(url="https://jira")},
        settings={"a": 1},
        provider="docker",
        workspace_path="/base",
    )
    override = EnvironmentSpecInline(
        env={"REGION": "eu", "OTHER": "plain-other"},
        secrets={"TOKEN": "ws/token"},
        mcp={"github": McpFulfillment(url="https://override")},
        settings={"b": 2},
        workspace_path="/override",
    )

    layered = layer_environment_specs(base, override)

    assert layered is not None
    assert layered.env == {"REGION": "eu", "OTHER": "plain-other"}
    assert layered.secrets == {"API_KEY": "ws/key", "TOKEN": "ws/token"}
    assert {name: f.url for name, f in layered.mcp.items()} == {"github": "https://override", "jira": "https://jira"}
    assert layered.settings == {"a": 1, "b": 2}
    assert layered.provider == "docker"
    assert layered.workspace_path == "/override"


def test_layered_provider_left_unset_keeps_the_agent_config_value() -> None:
    layered = layer_environment_specs(EnvironmentSpecInline(env={"A": "1"}), EnvironmentSpecInline(env={"B": "2"}))

    assert layered is not None
    assert "provider" not in layered.model_fields_set
    merged = merge_environment_spec_into_agent_config(_agent_config(environment={"provider": "docker"}), layered)
    assert merged.config["environment"]["provider"] == "docker"


def test_layer_drops_entity_identity_from_a_stored_spec() -> None:
    stored = AgentEnvironmentSpec(name="espec", workspace="default", secrets={"API_KEY": "ws/key"})

    layered = layer_environment_specs(stored, EnvironmentSpecInline(env={"A": "1"}))

    assert type(layered) is EnvironmentSpecInline
    assert layered.secrets == {"API_KEY": "ws/key"}


def test_qualify_pins_unqualified_secret_refs_to_the_workspace() -> None:
    spec = EnvironmentSpecInline(
        secrets={"API_KEY": "key", "OTHER": "team/other"},
        mcp={"github": McpFulfillment(url="https://mcp", secrets={"GH": "gh"})},
    )

    qualified = qualify_environment_secrets(spec, workspace="agents")

    assert qualified.secrets == {"API_KEY": "agents/key", "OTHER": "team/other"}
    assert qualified.mcp["github"].secrets == {"GH": "agents/gh"}


def test_environment_secret_refs_covers_mcp_and_providers() -> None:
    spec = EnvironmentSpecInline(
        secrets={"API_KEY": "key"},
        mcp={"github": McpFulfillment(url="https://mcp", secrets={"GH": "team/gh"})},
        settings={"openshell": {"providers": {"svc": {"profile": "read", "credentials": {"TOKEN": "team/svc-token"}}}}},
    )

    assert environment_secret_refs(spec, workspace="default") == {
        ("default", "key"),
        ("team", "gh"),
        ("team", "svc-token"),
    }


@pytest.mark.asyncio
async def test_resolve_layered_resolves_the_agent_environment_in_the_agent_workspace() -> None:
    agent_environment = AgentEnvironment(
        name="remote", workspace="agents", environment_spec=EnvironmentSpecInline(secrets={"API_KEY": "key"})
    )
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(return_value=agent_environment)

    resolved = await resolve_layered_environment(
        "remote",
        AgentEnvironmentInline(environment_spec=EnvironmentSpecInline(env={"A": "1"})),
        agent_workspace="agents",
        workspace="jobs",
        entity_client=entity_client,
    )

    entity_client.get.assert_awaited_once_with(AgentEnvironment, name="remote", workspace="agents")
    assert resolved.environment_spec is not None
    assert resolved.environment_spec.secrets == {"API_KEY": "agents/key"}
    assert resolved.environment_spec.env == {"A": "1"}


@pytest.mark.asyncio
async def test_resolve_layered_prefers_the_requested_compute_spec() -> None:
    def _environment(cpu: str) -> AgentEnvironmentInline:
        return AgentEnvironmentInline(compute_spec=ComputeSpecInline(resources=ComputeResources(limits={"cpu": cpu})))

    resolved = await resolve_layered_environment(
        _environment("1"), _environment("4"), agent_workspace="a", workspace="a", entity_client=AsyncMock()
    )
    default_only = await resolve_layered_environment(
        _environment("1"), None, agent_workspace="a", workspace="a", entity_client=AsyncMock()
    )

    assert resolved.compute_spec is not None
    assert resolved.compute_spec.resources.limits == {"cpu": "4"}
    assert default_only.compute_spec is not None
    assert default_only.compute_spec.resources.limits == {"cpu": "1"}
