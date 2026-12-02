# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Platform agent config to FabricConfig translation."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from nemo_agents_plugin.agent_config import AgentConfig, load_agent_config
from nemo_agents_plugin.agent_config_formats import validate_agent_config
from nemo_agents_plugin.fabric import translator
from nemo_agents_plugin.fabric.gateway_credentials import PLATFORM_IGW_API_KEY_ENV, PLATFORM_IGW_API_KEY_PLACEHOLDER
from nemo_agents_plugin.fabric.translator import (
    FabricTranslationError,
    translate_agent_config,
    upgrade_relay_observability_version,
)
from nemo_agents_plugin.telemetry.intake_export import configure_intake_atif_export
from nemo_fabric.models import RelayAtifConfig, RelayHttpStorageConfig


def _example_yaml_config() -> dict[str, Any]:
    return {
        "config_format": "nemo-agents-spec-v1",
        "name": "example-agent",
        "description": "Example Agent",
        "default_harness": "hermes",
        "harnesses": {
            "hermes": {
                "kind": "hermes",
                "model": {
                    "provider": "nvidia",
                    "model": "nvidia/nemotron-3-nano-30b-a3b",
                    "api_key_env": "NVIDIA_API_KEY",
                    "base_url": "https://integrate.api.nvidia.com/v1",
                    "temperature": 0.0,
                },
                "settings": {"max_tokens": 512},
            },
            "codex": {
                "kind": "codex",
                "settings": {
                    "sandbox": "workspace-write",
                },
            },
        },
        "models": {
            "default": {
                "provider": "openai",
                "model": "openai/gpt-5.4",
                "base_url": "http://platform:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1",
            },
        },
        "environment": {
            "workspace": "./workspace",
            "artifacts": "./artifacts",
        },
        "instructions": {
            "system": {
                "content": "You are a concise assistant.",
            },
        },
        "telemetry": {
            "enabled": False,
            "provider": "relay",
            "output_dir": "./artifacts/relay",
            "project": "example-agent",
            "atif": {
                "enabled": True,
                "filename_template": "trajectory-{session_id}.atif.json",
            },
            "atof": {
                "enabled": True,
                "filename": "events.atof.jsonl",
                "mode": "overwrite",
            },
        },
    }


class TestTranslateAgentConfig:
    @pytest.mark.parametrize("hosts", [None, [], ["collector.observability.svc.cluster.local", "10.0.0.8"]])
    def test_http_allowlist_survives_registration_and_intake(self, hosts: list[str] | None) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["telemetry"]["enabled"] = True
        if hosts is not None:
            payload["telemetry"]["insecure_http_hosts"] = hosts
        payload = validate_agent_config(payload["config_format"], payload)
        assert configure_intake_atif_export(payload, workspace="team-a", base_url="http://127.0.0.1:54321")
        payload = AgentConfig.model_validate(payload).model_dump()

        translated = translate_agent_config(AgentConfig.model_validate(payload))

        assert translated.relay is not None
        assert translated.relay.observability is not None
        observability = translated.relay.observability.model_dump()
        if hosts is None:
            assert "insecure_http_hosts" not in observability
        else:
            assert observability["insecure_http_hosts"] == hosts

    @pytest.mark.parametrize("hosts", [[], ["collector.example.com"]])
    def test_hermes_rejects_explicit_http_allowlist_only_with_telemetry(self, hosts: list[str]) -> None:
        payload = _example_yaml_config()
        payload["telemetry"].update(enabled=True, insecure_http_hosts=hosts)
        config = AgentConfig.model_validate(payload)
        with pytest.raises(FabricTranslationError, match="Hermes harness uses Relay 0.10"):
            translate_agent_config(config)
        # The restriction follows the selected harness, including overrides.
        assert translate_agent_config(config, harness_name="codex").relay is not None
        config.telemetry.enabled = False
        assert translate_agent_config(config).relay is None

    @pytest.mark.parametrize("kind", ["remote-agent", "nvidia.fabric.remote-agent"])
    @pytest.mark.parametrize("api_type", ["openai-responses", "openai-completions", "anthropic-messages"])
    def test_remote_agent_keeps_endpoint_in_harness_settings(self, kind: str, api_type: str) -> None:
        example_path = Path(__file__).parents[2] / "examples/nemo-agent-config/agent-remote.yaml"
        config = load_agent_config(example_path)
        config.harnesses["remote-agent"].kind = kind
        config.harnesses["remote-agent"].settings["api_type"] = api_type

        translated = translate_agent_config(config)

        assert translated.harness is not None
        assert translated.harness.adapter_id == "nvidia.fabric.remote-agent"
        assert translated.harness.resolution == "preinstalled"
        assert translated.harness.settings["base_url"] == "https://agent.example.com/v1"
        assert translated.harness.settings["api_type"] == api_type
        assert translated.models["default"].base_url is None
        assert translated.models["default"].api_key_env == "REMOTE_AGENT_API_KEY"

    @pytest.mark.parametrize("harness_override", [False, True])
    def test_forwards_model_sampling_parameters(self, harness_override: bool) -> None:
        payload = _example_yaml_config()
        payload["models"]["default"].update(top_p=0.9, max_tokens=1024)
        payload["models"]["fast"] = {
            "provider": "openai",
            "model": "fast-model",
            "top_p": 0.0,
            "max_tokens": 256,
        }
        if harness_override:
            payload["harnesses"]["hermes"]["model"].update(top_p=0.5, max_tokens=512)
        else:
            del payload["harnesses"]["hermes"]["model"]

        config = AgentConfig.model_validate(payload)
        fabric_config = translate_agent_config(config)

        assert fabric_config.models["default"].top_p == (0.5 if harness_override else 0.9)
        assert fabric_config.models["default"].max_tokens == (512 if harness_override else 1024)
        assert fabric_config.models["fast"].top_p == 0.0
        assert fabric_config.models["fast"].max_tokens == 256

    def test_repository_example_uses_current_codex_and_isolated_hermes_adapters(self) -> None:
        examples = Path(__file__).parents[2] / "examples/nemo-agent-config"
        codex_config = translate_agent_config(load_agent_config(examples / "agent-codex.yaml"))
        claude_config = translate_agent_config(load_agent_config(examples / "agent-claude.yaml"))
        deepagents_config = translate_agent_config(load_agent_config(examples / "agent-deepagents.yaml"))
        hermes_config = translate_agent_config(load_agent_config(examples / "agent-hermes.yaml"))

        codex_harness = codex_config.harness
        claude_harness = claude_config.harness
        deepagents_harness = deepagents_config.harness
        hermes_harness = hermes_config.harness
        assert codex_harness is not None
        assert claude_harness is not None
        assert deepagents_harness is not None
        assert hermes_harness is not None
        assert codex_harness.adapter_id == "nvidia.fabric.codex"
        assert "skip_git_repo_check" not in codex_harness.settings
        assert claude_harness.adapter_id == "nvidia.fabric.claude"
        assert claude_harness.settings["permission_mode"] == "dontAsk"
        assert deepagents_harness.adapter_id == "nvidia.fabric.langchain.deepagents"
        assert deepagents_harness.settings["deepagents"] == {}
        assert hermes_harness.adapter_id == "nvidia.fabric.hermes"
        # The example must leave a reasoning model enough budget to think and answer,
        # and must not inherit the adapter's "none" reasoning default.
        assert hermes_harness.settings["max_tokens"] == 1024
        assert hermes_harness.settings["reasoning_config"] == {"effort": "medium"}

    def test_translates_default_harness(self) -> None:
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config)

        harness = fabric_config.harness
        instructions = fabric_config.instructions
        environment = fabric_config.environment
        assert harness is not None
        assert instructions is not None
        system_instruction = instructions.system
        assert system_instruction is not None
        assert environment is not None
        assert fabric_config.metadata.name == "example-agent"
        assert fabric_config.metadata.description == "Example Agent"
        assert harness.adapter_id == "nvidia.fabric.hermes"
        assert harness.resolution == "preinstalled"
        assert harness.settings["max_tokens"] == 512
        assert system_instruction.content == "You are a concise assistant."
        assert system_instruction.mode == "replace"
        assert fabric_config.models["default"].provider == "nvidia"
        assert fabric_config.models["default"].model == "nvidia/nemotron-3-nano-30b-a3b"
        assert fabric_config.models["default"].base_url == "https://integrate.api.nvidia.com/v1"
        assert environment.provider == "local"
        assert environment.workspace == "./workspace"
        assert environment.artifacts == "./artifacts"
        assert fabric_config.relay is None

    def test_selected_harness_uses_default_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NEMO_BASE_URL", raising=False)
        monkeypatch.delenv("NHX_BASE_URL", raising=False)
        monkeypatch.delenv("NHX_WORKSPACE", raising=False)
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config, harness_name="codex")

        harness = fabric_config.harness
        environment = fabric_config.environment
        assert harness is not None
        assert environment is not None
        assert harness.adapter_id == "nvidia.fabric.codex"
        assert harness.settings["sandbox"] == "workspace-write"
        assert fabric_config.models["default"].provider == "openai"
        assert fabric_config.models["default"].model == "openai/gpt-5.4"
        assert (
            fabric_config.models["default"].base_url
            == "http://platform:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
        )
        assert fabric_config.models["default"].api_key_env == PLATFORM_IGW_API_KEY_ENV
        assert environment.env == {PLATFORM_IGW_API_KEY_ENV: PLATFORM_IGW_API_KEY_PLACEHOLDER}
        assert config.models["default"].api_key_env is None

    def test_forwards_platform_runtime_environment_to_child_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEMO_BASE_URL", "http://command-platform:8080")
        monkeypatch.setenv("NHX_BASE_URL", "http://shared-platform:8080")
        monkeypatch.setenv("NHX_WORKSPACE", "request-workspace")
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config, harness_name="codex")

        environment = fabric_config.environment
        assert environment is not None
        assert environment.env == {
            "NEMO_BASE_URL": "http://command-platform:8080",
            "NHX_BASE_URL": "http://shared-platform:8080",
            "NHX_WORKSPACE": "request-workspace",
            PLATFORM_IGW_API_KEY_ENV: PLATFORM_IGW_API_KEY_PLACEHOLDER,
        }

    def test_proxy_origin_overrides_platform_base_url_in_the_merged_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The agent's SDK resolves the platform through NEMO_BASE_URL / NHX_BASE_URL.
        # When a per-job proxy is active, both must resolve to its origin in the
        # MERGED Fabric environment -- the proxy origin is injected via runtime_env
        # (the override layer that wins the merge), so the task process's direct
        # URL in os.environ does not clobber it.
        monkeypatch.setenv("NEMO_BASE_URL", "http://command-platform:8080")
        monkeypatch.setenv("NHX_BASE_URL", "http://shared-platform:8080")
        monkeypatch.setenv("NHX_WORKSPACE", "request-workspace")
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config, harness_name="codex", proxy_origin="http://127.0.0.1:9100")

        environment = fabric_config.environment
        assert environment is not None
        assert environment.env["NEMO_BASE_URL"] == "http://127.0.0.1:9100"
        assert environment.env["NHX_BASE_URL"] == "http://127.0.0.1:9100"
        # Non-base-URL platform env is still forwarded unchanged.
        assert environment.env["NHX_WORKSPACE"] == "request-workspace"

    def test_no_proxy_origin_leaves_the_direct_platform_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Without a proxy the agent keeps the task process's direct platform URL, unchanged.
        monkeypatch.setenv("NEMO_BASE_URL", "http://command-platform:8080")
        monkeypatch.setenv("NHX_BASE_URL", "http://shared-platform:8080")
        monkeypatch.setenv("NHX_WORKSPACE", "request-workspace")
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config, harness_name="codex")

        environment = fabric_config.environment
        assert environment is not None
        assert environment.env["NEMO_BASE_URL"] == "http://command-platform:8080"
        assert environment.env["NHX_BASE_URL"] == "http://shared-platform:8080"

    def test_promotes_legacy_model_settings_base_url(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["default"]["base_url"] = None
        payload["models"]["default"]["settings"] = {
            "base_url": "http://legacy:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert (
            fabric_config.models["default"].base_url
            == "http://legacy:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
        )
        assert "base_url" not in fabric_config.models["default"].settings

    def test_flattens_model_extensions_to_top_level_metadata(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["default"]["extensions"] = {
            "api": "openai-completions",
            "context_window": 200000,
            "cost": {"input": 1.0, "output": 2.0},
            "input": ["text", "image"],
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # The Fabric northbound ModelConfig collects unknown top-level keys into
        # its serde(flatten) extensions map, so the metadata must serialize as
        # siblings of provider/model -- never under a nested "extensions" key,
        # which would arrive double-nested and unreadable at the adapter.
        dumped = fabric_config.models["default"].model_dump(exclude_none=True)
        assert "extensions" not in dumped
        assert dumped["api"] == "openai-completions"
        assert dumped["context_window"] == 200000
        assert dumped["cost"] == {"input": 1.0, "output": 2.0}
        assert dumped["input"] == ["text", "image"]

    def test_empty_model_extensions_adds_no_metadata(self) -> None:
        config = AgentConfig.model_validate(_example_yaml_config())

        fabric_config = translate_agent_config(config)

        dumped = fabric_config.models["default"].model_dump(exclude_none=True)
        assert "extensions" not in dumped
        assert "api" not in dumped

    def test_model_extensions_may_not_override_declared_fields(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["default"]["extensions"] = {"max_tokens": 4096}
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="max_tokens"):
            translate_agent_config(config)

    def test_model_extensions_collision_lists_every_shadowed_field(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["default"]["extensions"] = {"max_tokens": 4096, "base_url": "http://x"}
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="base_url, max_tokens"):
            translate_agent_config(config)

    def test_model_extensions_may_not_renest_an_extensions_key(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["default"]["extensions"] = {"extensions": {"api": "openai-completions"}}
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="extensions"):
            translate_agent_config(config)

    @pytest.mark.parametrize(
        "skill_settings",
        [
            {"paths": ["skills/review"]},
            {"directories": [{"skill": "skills/review"}], "duplicates": "reject"},
            {"directories": [], "bundled": {"include": []}},
        ],
    )
    def test_translates_shared_capability_sections(self, skill_settings: dict[str, Any]) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["skills"] = skill_settings
        payload["mcp"] = {
            "servers": {
                "repo": {
                    "transport": "stdio",
                    "url": "repo-mcp --root .",
                    "exposure": "fabric_managed",
                    "allowed_tools": ["read_file", "search_files"],
                    "blocked_tools": ["write_file"],
                },
                "disabled": {
                    "transport": "streamable-http",
                    "url": "https://mcp.example.com",
                    "allowed_tools": [],
                    "custom_headers": {"Authorization": "Bearer ${MCP_ACCESS_TOKEN}"},
                },
                "authenticated": {
                    "transport": "streamable-http",
                    "url": "https://mcp.example.com",
                    "authentication": {
                        "type": "service_account",
                        "client_id": "example-client",
                        "client_secret_env": "MCP_CLIENT_SECRET",
                        "token_url": "https://idp.example.com/token",
                        "scopes": ["tools.read"],
                    },
                },
            }
        }
        payload["tools"] = {
            "definitions": {"convert": {"kind": "python", "ref": "example.tools:convert", "settings": {"unit": "m"}}},
            "blocked": ["shell", "browser"],
        }
        payload["harnesses"][payload["default_harness"]]["settings"] = {
            "deepagents": {"middleware": [{"ref": "example.middleware:Counter"}]}
        }
        payload = validate_agent_config(payload["config_format"], payload)
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        skills = fabric_config.skills
        mcp = fabric_config.mcp
        tools = fabric_config.tools
        assert skills is not None
        assert config.skills is not None
        assert fabric_config.harness is not None
        assert mcp is not None
        assert tools is not None
        assert skills.model_dump(exclude_none=True) == config.skills.model_dump(exclude_none=True)
        assert mcp.servers["repo"].transport == "stdio"
        assert mcp.servers["repo"].url == "repo-mcp --root ."
        assert mcp.servers["repo"].exposure == "fabric_managed"
        assert mcp.servers["repo"].allowed_tools == ["read_file", "search_files"]
        assert mcp.servers["repo"].blocked_tools == ["write_file"]
        assert mcp.servers["disabled"].allowed_tools == []
        assert mcp.servers["disabled"].custom_headers == {"Authorization": "Bearer ${MCP_ACCESS_TOKEN}"}
        assert tools.blocked == ["shell", "browser"]

        authentication = mcp.servers["authenticated"].authentication
        assert authentication is not None
        assert authentication.client_secret_env == "MCP_CLIENT_SECRET"
        assert authentication.token_url == "https://idp.example.com/token"
        assert authentication.scopes == ["tools.read"]
        assert tools.definitions["convert"].ref == "example.tools:convert"
        assert tools.definitions["convert"].settings == {"unit": "m"}
        assert fabric_config.harness.settings == payload["harnesses"][payload["default_harness"]]["settings"]

    @pytest.mark.parametrize("tools", [{}, {"enabled": None}, {"enabled": []}, {"enabled": ["execute"]}])
    def test_tools_allowlist_survives_normalization_and_translation(self, tools: dict[str, Any]) -> None:
        payload = _example_yaml_config()
        payload["tools"] = {**tools, "blocked": ["file_write"]}
        normalized = validate_agent_config(payload["config_format"], payload)

        translated = translate_agent_config(AgentConfig.model_validate(normalized))

        assert translated.tools is not None
        assert translated.tools.enabled == tools.get("enabled")
        assert translated.tools.blocked == ["file_write"]

    def test_top_level_prompts_rejected_until_shared_prompt_contract_exists(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["prompts"] = {"system": "prompts/system.md"}
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="Top-level prompts are not translated yet"):
            translate_agent_config(config)

    def test_environment_spec_env_forwarded_platform_values_win(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Simulates a config after an EnvironmentSpec merge: environment.env holds
        # the spec's plaintext vars. Platform-injected runtime values win on key
        # collision.
        monkeypatch.setenv("NHX_WORKSPACE", "runtime-ws")
        monkeypatch.delenv("NEMO_BASE_URL", raising=False)
        monkeypatch.delenv("NHX_BASE_URL", raising=False)
        payload = copy.deepcopy(_example_yaml_config())
        payload["environment"]["env"] = {"CUSTOM": "from-spec", "NHX_WORKSPACE": "spec-should-lose"}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config, harness_name="codex")

        environment = fabric_config.environment
        assert environment is not None
        assert environment.env["CUSTOM"] == "from-spec"
        assert environment.env["NHX_WORKSPACE"] == "runtime-ws"

    def test_environment_mirror_fields_forwarded(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["environment"].update(
            {
                "control_location": "in_env_control",
                "ownership": "fabric_owned",
                "connection": {"url": "http://sandbox"},
                "metadata": {"team": "platform"},
            }
        )
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config, harness_name="codex")

        environment = fabric_config.environment
        assert environment is not None
        assert environment.control_location == "in_env_control"
        assert environment.ownership == "fabric_owned"
        assert environment.connection == {"url": "http://sandbox"}
        assert environment.metadata == {"team": "platform"}

    def test_runtime_constraints_forwarded(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["runtime"] = {"max_turns": 20, "timeout_seconds": 120.5}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.runtime.max_turns == 20
        assert fabric_config.runtime.timeout_seconds == 120.5

    @pytest.mark.parametrize(
        ("kind", "adapter_id"),
        [
            ("claude", "nvidia.fabric.claude"),
            ("codex", "nvidia.fabric.codex"),
            ("deepagents", "nvidia.fabric.langchain.deepagents"),
            ("hermes", "nvidia.fabric.hermes"),
            ("pi", "nvidia.fabric.pi"),
        ],
    )
    def test_supported_harness_kinds_translate_to_adapter_ids(
        self,
        kind: str,
        adapter_id: str,
    ) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "selected"
        payload["harnesses"] = {"selected": {"kind": kind}}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        harness = fabric_config.harness
        assert harness is not None
        assert harness.adapter_id == adapter_id

    def test_every_configured_model_is_forwarded(self) -> None:
        """FabricConfig.models is a keyed map; secondary keys must survive translation."""
        payload = _example_yaml_config()
        payload["models"]["fast"] = {"provider": "openai", "model": "openai/gpt-5.4-mini"}
        payload["models"]["judge"] = {"provider": "openai", "model": "openai/gpt-5.4-judge"}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert set(fabric_config.models) == {"default", "fast", "judge"}
        assert fabric_config.models["fast"].model == "openai/gpt-5.4-mini"
        assert fabric_config.models["judge"].model == "openai/gpt-5.4-judge"

    def test_selected_harness_model_is_published_as_default(self) -> None:
        """harness.model outranks models.default, and lands on the "default" key."""
        payload = _example_yaml_config()
        payload["models"]["fast"] = {"provider": "openai", "model": "openai/gpt-5.4-mini"}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # The hermes harness declares its own model; models.default is shadowed.
        assert fabric_config.models["default"].model == "nvidia/nemotron-3-nano-30b-a3b"
        assert fabric_config.models["fast"].model == "openai/gpt-5.4-mini"

    def test_models_default_is_published_when_the_harness_declares_no_model(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["fast"] = {"provider": "openai", "model": "openai/gpt-5.4-mini"}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.models["default"].model == "openai/gpt-5.4"
        assert fabric_config.models["fast"].model == "openai/gpt-5.4-mini"

    def test_gateway_credential_bound_on_every_routed_model(self) -> None:
        """A secondary IGW-routed model needs its api_key_env too, not just the primary."""
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["fast"] = {
            "provider": "openai",
            "model": "openai/gpt-5.4-mini",
            "base_url": "http://platform:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1",
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.models["fast"].api_key_env == PLATFORM_IGW_API_KEY_ENV
        assert fabric_config.environment is not None
        assert fabric_config.environment.env[PLATFORM_IGW_API_KEY_ENV] == PLATFORM_IGW_API_KEY_PLACEHOLDER

    def test_non_routed_secondary_model_is_left_uncredentialed(self) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "codex"
        payload["models"]["fast"] = {
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-nano-30b-a3b",
            "base_url": "https://integrate.api.nvidia.com/v1",
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.models["fast"].api_key_env is None

    def test_harness_only_model_still_translates_without_a_models_map(self) -> None:
        payload = _example_yaml_config()
        payload["models"] = {}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert set(fabric_config.models) == {"default"}
        assert fabric_config.models["default"].model == "nvidia/nemotron-3-nano-30b-a3b"

    def test_unknown_selected_harness_rejected(self) -> None:
        config = AgentConfig.model_validate(_example_yaml_config())

        with pytest.raises(FabricTranslationError, match="Unknown configured harness 'claude'"):
            translate_agent_config(config, harness_name="claude")

    def test_unsupported_harness_kind_rejected(self) -> None:
        payload = _example_yaml_config()
        payload["harnesses"]["custom"] = {"kind": "custom"}
        payload["default_harness"] = "custom"
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="Unsupported harness kind 'custom'"):
            translate_agent_config(config)

    @pytest.mark.parametrize(
        "adapter_id",
        [
            # A stock ID, accepted whether or not its manifest is installed.
            "nvidia.fabric.claude",
            # Installed manifests with no stock short name.
            "nvidia.fabric.nooa",
            "nvidia.helix.compass.analyst",
        ],
    )
    @pytest.mark.usefixtures("installed_adapter_manifests")
    def test_accepted_adapter_id_passes_through(self, adapter_id: str) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "selected"
        payload["harnesses"] = {"selected": {"kind": adapter_id}}
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.harness is not None
        assert fabric_config.harness.adapter_id == adapter_id

    @pytest.mark.parametrize(
        "kind",
        [
            # A typo in a stock ID.
            "nvidia.fabric.claud",
            # The nvidia.fabric. prefix no longer admits an ID on its own.
            "nvidia.fabric.some.future.adapter",
            "acme.fabric.custom",
            # A directory name, not the ID its manifest declares.
            "compass",
        ],
    )
    @pytest.mark.usefixtures("installed_adapter_manifests")
    def test_unknown_adapter_id_rejected(self, kind: str) -> None:
        payload = _example_yaml_config()
        payload["default_harness"] = "selected"
        payload["harnesses"] = {"selected": {"kind": kind}}
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match=f"Unsupported harness kind {kind!r}"):
            translate_agent_config(config)

    def test_missing_model_rejected(self) -> None:
        payload = _example_yaml_config()
        payload["models"] = {}
        payload["default_harness"] = "codex"
        config = AgentConfig.model_validate(payload)

        with pytest.raises(FabricTranslationError, match="no models.default is configured"):
            translate_agent_config(config)

    def test_an_adapter_that_takes_no_models_needs_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An adapter that reads its models from the run's context takes none, so its config names none."""
        monkeypatch.setattr(translator, "adapter_accepts_models", lambda adapter_id: False)
        payload = _example_yaml_config()
        payload["models"] = {}
        payload["default_harness"] = "codex"
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.models == {}

    def test_an_adapter_that_takes_no_models_records_no_atif_model_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(translator, "adapter_accepts_models", lambda adapter_id: False)
        payload = _example_yaml_config()
        payload["models"] = {}
        payload["default_harness"] = "codex"
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        assert fabric_config.relay is not None
        assert fabric_config.relay.observability is not None
        atif = fabric_config.relay.observability.model_dump(exclude_none=True)["atif"]
        assert "model_name" not in atif

    def test_relay_defaults_pi_runtime_artifacts_when_unset(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["default_harness"] = "pi"
        payload["harnesses"]["pi"] = {"kind": "nvidia.fabric.pi"}
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # Fabric creates the runtime-owned Relay config under runtime.artifacts, so a
        # Relay-enabled Pi agent must have it set or Pi startup fails.
        assert fabric_config.runtime.artifacts == "./artifacts/pi"

    def test_relay_preserves_explicit_pi_runtime_artifacts(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["default_harness"] = "pi"
        payload["harnesses"]["pi"] = {"kind": "nvidia.fabric.pi"}
        payload["runtime"] = {"artifacts": "./custom/artifacts"}
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # An explicitly configured runtime.artifacts is never overwritten.
        assert fabric_config.runtime.artifacts == "./custom/artifacts"

    def test_relay_runtime_artifacts_default_only_applies_to_pi(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # A non-Pi Relay harness (hermes here) does not get the Pi artifacts default.
        assert fabric_config.runtime.artifacts is None

    def test_relay_telemetry_uses_latest_fabric_shape(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        telemetry = fabric_config.telemetry
        assert telemetry is not None
        relay_provider = telemetry.providers["relay"]
        assert not isinstance(relay_provider, dict)
        relay = fabric_config.relay
        assert relay is not None
        observability = relay.observability
        assert observability is not None
        assert relay_provider.config is None
        assert relay.project == "example-agent"
        assert relay.output_dir == "./artifacts/relay"
        assert observability.model_dump(exclude_none=True) == {
            "version": 4,
            "enable_full_payloads": False,
            "atif": {
                "enabled": True,
                "filename_template": "trajectory-{session_id}.atif.json",
                "output_directory": "./artifacts/relay",
                "agent_name": "example-agent",
                "model_name": "nvidia/nemotron-3-nano-30b-a3b",
            },
            "atof": {
                "enabled": True,
                "sinks": [
                    {
                        "type": "file",
                        "output_directory": "./artifacts/relay",
                        "filename": "events.atof.jsonl",
                        "mode": "overwrite",
                    }
                ],
            },
        }

    def test_relay_defaults_pi_extension_path_when_unset(self) -> None:
        from nemo_agents_plugin.fabric.translator import PI_RELAY_EXTENSION_PATH

        payload = copy.deepcopy(_example_yaml_config())
        payload["default_harness"] = "pi"
        payload["harnesses"]["pi"] = {"kind": "nvidia.fabric.pi"}
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # The Pi adapter hard-requires relay_extension_path when Relay is active; the
        # translator defaults it to the image-staged copy so telemetry does not fail.
        assert fabric_config.harness is not None
        assert fabric_config.harness.settings["relay_extension_path"] == PI_RELAY_EXTENSION_PATH

    def test_relay_preserves_explicit_pi_extension_path(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["default_harness"] = "pi"
        payload["harnesses"]["pi"] = {
            "kind": "nvidia.fabric.pi",
            "settings": {"relay_extension_path": "/custom/pi-extension"},
        }
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # An explicitly configured path is never overwritten by the default.
        assert fabric_config.harness is not None
        assert fabric_config.harness.settings["relay_extension_path"] == "/custom/pi-extension"

    def test_relay_extension_default_only_applies_to_pi(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # Only the Pi adapter consumes relay_extension_path; a non-Pi harness (hermes
        # here) must not have it injected.
        assert fabric_config.harness is not None
        assert "relay_extension_path" not in fabric_config.harness.settings

    def test_relay_extension_default_skipped_when_telemetry_disabled(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["default_harness"] = "pi"
        payload["harnesses"]["pi"] = {"kind": "nvidia.fabric.pi"}
        # telemetry.enabled stays False (the _example default)
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        # No Relay, no extension-path default — a plain Pi agent is untouched.
        assert fabric_config.relay is None
        assert fabric_config.harness is not None
        assert "relay_extension_path" not in fabric_config.harness.settings

    def test_relay_telemetry_prefers_platform_registered_agent_name(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        payload["telemetry"]["agent_name"] = "example-agent-hzwy9s"
        payload["telemetry"]["opentelemetry"] = {
            "enabled": True,
            "endpoints": [{"type": "full", "endpoint": "http://otel-collector:4317"}],
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        relay = fabric_config.relay
        assert relay is not None
        observability = relay.observability
        assert observability is not None
        assert observability.model_dump(exclude_none=True)["atif"]["agent_name"] == "example-agent-hzwy9s"
        opentelemetry = observability.opentelemetry
        assert opentelemetry is not None
        assert opentelemetry.endpoints[0].service_name == "example-agent-hzwy9s"

    def test_relay_telemetry_keeps_explicit_atif_agent_name(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        payload["telemetry"]["agent_name"] = "example-agent-hzwy9s"
        payload["telemetry"]["atif"]["agent_name"] = "author-chosen-name"
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        relay = fabric_config.relay
        assert relay is not None
        observability = relay.observability
        assert observability is not None
        assert observability.model_dump(exclude_none=True)["atif"]["agent_name"] == "author-chosen-name"

    def test_relay_atof_endpoint_sinks_translate_to_stream_sinks(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        payload["telemetry"]["atof"] = {
            "enabled": True,
            "endpoints": [
                {
                    "type": "file",
                    "endpoint": "http://localhost:4318/v1/events",
                    "timeout_millis": 3000,
                }
            ],
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        relay = fabric_config.relay
        assert relay is not None
        observability = relay.observability
        assert observability is not None
        assert observability.model_dump(exclude_none=True)["atof"]["sinks"] == [
            {
                "type": "file",
                "output_directory": "./artifacts/relay",
                "mode": "append",
            },
            {
                "type": "stream",
                "url": "http://localhost:4318/v1/events",
                "transport": "http_post",
                "timeout_millis": 3000,
                "field_name_policy": "preserve",
            },
        ]

    def test_relay_opentelemetry_export_translates_to_fabric(self) -> None:
        payload = copy.deepcopy(_example_yaml_config())
        payload["telemetry"]["enabled"] = True
        payload["telemetry"]["opentelemetry"] = {
            "enabled": True,
            "endpoints": [
                {
                    "type": "full",
                    "endpoint": "http://otel-collector:4317",
                    "transport": "grpc",
                    "header_env": {"Authorization": "OTEL_AUTH_HEADER"},
                    "resource_attributes": {"deployment.environment": "test"},
                },
                {
                    "type": "gen_ai",
                    "endpoint": "http://shared-collector:4318/v1/traces",
                    "service_name": "shared-agent-service",
                },
            ],
        }
        config = AgentConfig.model_validate(payload)

        fabric_config = translate_agent_config(config)

        relay = fabric_config.relay
        assert relay is not None
        observability = relay.observability
        assert observability is not None
        opentelemetry = observability.opentelemetry
        assert opentelemetry is not None
        assert opentelemetry.enabled is True
        assert len(opentelemetry.endpoints) == 2
        endpoint = opentelemetry.endpoints[0]
        assert endpoint.type == "full"
        assert endpoint.endpoint == "http://otel-collector:4317"
        assert endpoint.transport == "grpc"
        assert endpoint.header_env == {"Authorization": "OTEL_AUTH_HEADER"}
        assert endpoint.resource_attributes == {"deployment.environment": "test"}
        assert endpoint.service_name == "example-agent"
        assert opentelemetry.endpoints[1].service_name == "shared-agent-service"


def test_auto_wired_intake_telemetry_translates_to_a_relay_http_storage() -> None:
    """The wired dict has to be a shape Fabric accepts, not merely a plausible one.

    The unit tests around ``configure_intake_atif_export`` assert its output
    structurally; this puts that output through the real translator so a field
    Relay does not recognise fails here rather than inside a running job.
    """
    payload = _example_yaml_config()
    # The shared fixture opts out; this is about a config that does not.
    payload.pop("telemetry")
    configure_intake_atif_export(payload, workspace="team-a", base_url="http://127.0.0.1:54321")

    fabric_config = translate_agent_config(AgentConfig.model_validate(payload))

    relay = fabric_config.relay
    assert relay is not None
    observability = relay.observability
    assert observability is not None
    atif = observability.atif
    # Narrowed rather than merely non-None: the field is typed as the model or a
    # raw dict, and the point of this test is that the translator produced the model.
    assert isinstance(atif, RelayAtifConfig)
    assert atif.storage is not None
    storage = atif.storage[0]
    assert isinstance(storage, RelayHttpStorageConfig)
    assert storage.endpoint == "http://127.0.0.1:54321/apis/intake/v2/workspaces/team-a/ingest/atif"
    assert not storage.header_env and not storage.headers, (
        "the proxy at that origin authenticates the export; no credential belongs in the config"
    )
    # Relay identifies the trajectory by these; both come from the agent config.
    assert atif.agent_name == payload["name"]
    assert atif.model_name


@pytest.mark.parametrize("target_id", ["nvidia.nooa.coding-agent", "com.example.workflow"])
def test_workflow_reuses_shared_config_translation(target_id: str) -> None:
    payload = _example_yaml_config()
    payload["default_harness"] = "codex"
    payload["telemetry"]["enabled"] = True
    harness_config = translate_agent_config(AgentConfig.model_validate(payload))
    del payload["default_harness"]
    del payload["harnesses"]
    payload["workflow"] = {"target_id": target_id, "settings": {"limit": 3}}

    workflow_config = translate_agent_config(AgentConfig.model_validate(payload))

    assert workflow_config.harness is None
    assert workflow_config.workflow is not None
    assert workflow_config.workflow.target_id == target_id
    assert workflow_config.workflow.settings == {"limit": 3}
    shared_fields = {"harness", "workflow"}
    assert workflow_config.model_dump(exclude=shared_fields) == harness_config.model_dump(exclude=shared_fields)


def test_workflow_rejects_harness_override() -> None:
    config = AgentConfig.model_validate(
        {
            "config_format": "nemo-agents-spec-v1",
            "name": "workflow-agent",
            "workflow": {"target_id": "nvidia.nooa.coding-agent"},
        }
    )
    with pytest.raises(FabricTranslationError, match="harness override"):
        translate_agent_config(config, harness_name="codex")
    with pytest.raises(FabricTranslationError, match="Workflow requires models.default"):
        translate_agent_config(config)


@pytest.mark.parametrize("kind", ["nooa-bench-agent", "nvidia.fabric.nooa.bench-agent"])
def test_nooa_bench_harness_selection(kind: str) -> None:
    config = AgentConfig.model_validate(
        {
            "config_format": "nemo-agents-spec-v1",
            "name": "nooa-bench",
            "default_harness": "bench",
            "harnesses": {"bench": {"kind": kind}},
            "models": {"default": {"provider": "openai", "model": "test-model"}},
        }
    )
    translated = translate_agent_config(config)
    assert translated.workflow is None
    assert translated.harness is not None
    assert translated.harness.adapter_id == "nvidia.fabric.nooa.bench-agent"
    assert translated.harness.resolution == "preinstalled"


@pytest.mark.parametrize("kind", ["mini-swe-agent", "nvidia.fabric.mini-swe-agent"])
def test_mini_swe_agent_example(kind: str) -> None:
    config = load_agent_config(Path(__file__).parents[2] / "examples/nemo-agent-config/agent-mini-swe-agent.yaml")
    config.harnesses["mini-swe-agent"].kind = kind
    translated = translate_agent_config(config)

    assert translated.workflow is None
    assert translated.harness is not None
    assert translated.harness.adapter_id == "nvidia.fabric.mini-swe-agent"
    assert translated.harness.settings == {"timeout": 30}
    assert translated.harness.resolution == "preinstalled"
    assert translated.runtime is not None
    assert translated.runtime.max_turns == 50
    assert translated.runtime.timeout_seconds == 1800


def test_a_relay_config_persisted_under_fabric_0_4_is_raised_to_the_current_observability_version() -> None:
    """Only the number changed between 3 and 4 for what this translator emits; nothing else is touched."""
    persisted = {"metadata": {"name": "a"}, "relay": {"observability": {"version": 3, "atif": {"enabled": True}}}}

    upgraded = upgrade_relay_observability_version(persisted)

    assert upgraded["relay"]["observability"] == {"version": 4, "atif": {"enabled": True}}
    assert persisted["relay"]["observability"]["version"] == 3


@pytest.mark.parametrize(
    "config",
    [
        {"metadata": {"name": "a"}},
        {"metadata": {"name": "a"}, "relay": {"project": "a"}},
        {"metadata": {"name": "a"}, "relay": {"observability": {"version": 4}}},
    ],
)
def test_a_config_with_nothing_to_raise_is_returned_as_is(config: dict[str, Any]) -> None:
    assert upgrade_relay_observability_version(config) is config
