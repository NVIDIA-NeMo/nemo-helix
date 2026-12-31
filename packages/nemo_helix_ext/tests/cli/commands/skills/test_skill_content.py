# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for skill content loading.

The platform's own bundled skills are exposed through the same ``nemo.skills``
entry-point mechanism that third-party plugins use, so these tests exercise the
public ``load_skills()`` API rather than any "built-in" branch.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from nemo_helix_ext.cli.commands.skills.base import Skill
from nemo_helix_ext.cli.commands.skills.registry import _load_skills_cached, load_skills

KNOWN_SKILL_PRECONDITIONS = frozenset(
    {
        "agent_config_exists",
        "agent_design_complete",
        "ethos_exists",
        "agents_plugin_available",
        "clickhouse_ready",
        "evaluator_sdk_available",
        "guardrails_plugin_available",
        "nemo_cli_available",
        "nemo_setup_complete",
        "platform_running",
        "provider_registered",
        "secrets_configured",
        "user_confirmation_required",
        "workspace_exists",
    }
)


def setup_function() -> None:
    """Drop both registry caches before every test.

    See ``test_cli.py`` and ``test_registry.py`` for the same pattern — earlier
    tests (here or elsewhere) may have pinned ``discover_entry_points``'s
    ``@cache`` with a value computed under monkeypatch, which would otherwise
    bleed into these tests and make the platform's skills appear empty.
    """
    from nemo_helix_plugin.discovery import discover_entry_points as _discover_eps

    _load_skills_cached.cache_clear()
    _discover_eps.cache_clear()


def _run_try_agent_verification(resp: str, rc: int, path: str | None = None) -> str:
    content = load_skills()["nemo-try-agent"].content
    script = content.split("## Verification", maxsplit=1)[1].split("```bash\n", maxsplit=1)[1].split("```")[0]
    env = {**os.environ, "RESP": resp, "RC": str(rc)}
    if path is not None:
        env["PATH"] = path
    result = subprocess.run(
        [shutil.which("bash") or "bash", "-c", script], env=env, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class TestSkillDataclass:
    def test_skill_has_required_fields(self):
        skill = Skill(
            name="test",
            description="A test skill",
            version="0.1",
            content="# Test",
            raw="---\nname: test\n---\n# Test",
        )
        assert skill.name == "test"
        assert skill.description == "A test skill"
        assert skill.version == "0.1"
        assert skill.content == "# Test"
        assert skill.preconditions == []

    def test_skill_has_source_dir(self):
        skill = Skill(
            name="test",
            description="A test skill",
            version="0.1",
            content="# Test",
            raw="---\nname: test\n---\n# Test",
            source_dir=Path("/fake/path"),
        )
        assert skill.source_dir == Path("/fake/path")


class TestLoadHelixSkills:
    """The platform's bundled skills must always be loadable via ``load_skills()``."""

    def test_returns_dict_of_skills(self):
        skills = load_skills()
        assert isinstance(skills, dict)
        assert len(skills) > 0

    def test_contains_expected_skills(self):
        skills = load_skills()
        # Canonical platform skills must remain present — adding new ones is free.
        expected = {"inference", "nemo-setup"}
        assert expected <= skills.keys()

    def test_setup_skill_keeps_install_cli_only_and_uses_verified_nemotron_defaults(self):
        skill = load_skills()["nemo-setup"]
        normalized = " ".join(skill.content.split())

        assert "Install is CLI-only." in normalized
        assert 'uv tool install "nemo-helix[all]"' in normalized
        assert "make bootstrap" in normalized
        assert "LISTEN_OK" in normalized
        assert "nvidia-nemotron-3-5-super-vl-120b-a12b" in normalized
        assert "nvidia-nemotron-3-5-lightning-30b-a3b" in normalized
        assert '"$NEMO_BIN" setup --auto --no-start-services' in normalized
        assert "--workspace default" not in normalized
        assert "write-capable retry" in normalized
        assert "OTHER_NEMO_SERVICES" in normalized
        assert "SAVED_DATA_DIR" in skill.content
        assert "INSECURE_URL_CREDENTIALS" in skill.content
        assert "-K -" in skill.content
        assert "--cacert" in normalized
        assert "client_certificate_authority_from_env" in skill.content
        assert "display_url" in skill.content
        assert 'echo "Platform: $NHX_URL"' not in skill.content
        assert "except FileNotFoundError:" not in skill.content

    def test_onboarding_skills_support_global_cli_installs(self):
        skills = load_skills()
        for name in ("nemo-setup", "nemo-skill-selection", "nemo-status", "nemo-try-agent"):
            content = skills[name].content
            assert "command -v nemo" in content, f"{name} must support global CLI installs without .venv"
            assert "os.path.realpath" not in content, f"{name} must resolve symlinks without ambient python3"
            if name != "nemo-try-agent":
                assert "CDPATH=" in content, f"{name} must suppress CDPATH when resolving NEMO_BIN_DIR"
                assert "display_url" in content, f"{name} must redact platform URLs before printing"
                assert "INSECURE_URL_CREDENTIALS" in content, f"{name} must reject plain-HTTP URL credentials"
                assert "client_certificate_authority_from_env" in content, (
                    f"{name} must honor CLI CA bundle precedence for probes"
                )

    def test_platform_skills_do_not_reference_retired_setup_skill_names_or_steps(self):
        stale_patterns = (
            re.compile(r"route(?:[^.\n]*)\bto `setup`"),
            re.compile(r"`setup`/`nemo-status`"),
            re.compile(r"`nemo-setup`\s+Step\s+[34]"),
            re.compile(r"reinstall the four workspace packages"),
        )
        offenders: list[str] = []
        for name, skill in load_skills().items():
            if skill.source_plugin != "platform":
                continue
            for pattern in stale_patterns:
                if pattern.search(skill.content):
                    offenders.append(f"{name}: {pattern.pattern}")
        assert not offenders, f"Found stale setup skill references: {offenders}"

    def test_each_skill_has_valid_fields(self):
        for name, skill in load_skills().items():
            assert skill.name == name
            assert len(skill.description) > 0
            assert len(skill.version) > 0
            assert len(skill.content) > 0

    def test_content_has_frontmatter_stripped(self):
        for skill in load_skills().values():
            assert not skill.content.startswith("---")

    def test_raw_has_frontmatter(self):
        for skill in load_skills().values():
            assert skill.raw.startswith("---")

    def test_each_skill_has_source_dir(self):
        for skill in load_skills().values():
            assert skill.source_dir is not None
            assert skill.source_dir.is_dir()
            assert (skill.source_dir / "SKILL.md").exists()

    def test_platform_skills_declare_known_preconditions(self):
        skills_with_preconditions = []
        for name, skill in load_skills().items():
            if skill.source_plugin != "platform":
                continue
            if skill.preconditions:
                skills_with_preconditions.append(name)
            unknown = set(skill.preconditions) - KNOWN_SKILL_PRECONDITIONS
            assert not unknown, f"{name} has unknown preconditions: {sorted(unknown)}"
        assert skills_with_preconditions

    def test_build_agent_references_are_packaged(self):
        skill = load_skills()["nemo-build-agent"]
        assert skill.source_dir is not None
        assert (skill.source_dir / "references" / "fabric-deep-agents.md").is_file()
        assert (skill.source_dir / "references" / "testing-and-signoff.md").is_file()
        assert (skill.source_dir / "references" / "packaging.md").is_file()

    def test_build_agent_uses_agents_plugin_harness_dependency(self):
        skill = load_skills()["nemo-build-agent"]
        content = " ".join(skill.content.split())
        assert "base NeMo Agents plugin supplies the selected harness adapter" in content
        assert "corresponding extra supplies its runtime dependencies" in content
        assert "Do not add a separate Deep Agents version constraint" in content
        assert "If the NeMo Agents plugin, adapter and Deep Agents harness are already" in content
        assert 'uv tool install --force "nemo-helix[nemo-agents-plugin-deepagents]"' in content
        assert 'uv pip install "nemo-helix[nemo-agents-plugin-deepagents]"' in content
        assert "uv sync --package nemo-agents-plugin --extra deepagents" in content

    def test_build_agent_covers_plugin_dependency_failure_paths(self):
        skill = load_skills()["nemo-build-agent"]
        content = " ".join(skill.content.split())
        assert "If the plugin is absent" in content
        assert "ask for approval before" in content
        assert "valid adapter-only installation" in content
        assert "If the adapter is absent while the plugin imports successfully" in content
        assert "Do not install the harness independently" in content

    def test_agent_config_distinguishes_adapters_from_harness_runtimes(self):
        content = " ".join(load_skills()["nemo-agent-config"].content.split())
        assert "supplies the adapter implementations, not the third-party harness runtimes" in content
        assert "A missing harness is a valid adapter-only installation" in content
        assert "nemo-helix[nemo-agents-plugin-claude]" in content
        assert "nemo-helix[nemo-agents-plugin-codex]" in content
        assert "nemo-helix[nemo-agents-plugin-deepagents]" in content
        assert "No plugin extra; set `ADAPTER_PYTHON`" in content
        assert "Do not mutate a `uv tool` environment with `uv pip install`" in content
        assert "packaged Docker or Kubernetes image can provide the harness independently" in content

    def test_build_agent_defers_registration_until_after_local_gates(self):
        content = load_skills()["nemo-build-agent"].content
        normalized = " ".join(content.split())

        assert "do not run its `nemo agents register` registration step" in normalized
        assert "This build workflow owns registration after every pre-registration gate has passed" in normalized
        assert "do not run it earlier solely to validate the config" in normalized
        assert content.index("## Test before registration") < content.index("## Register and deploy")

    def test_build_agent_registration_uses_confirmed_workspace_and_environment(self):
        skill = load_skills()["nemo-build-agent"]
        assert skill.source_dir is not None
        packaging = (skill.source_dir / "references" / "packaging.md").read_text()
        create_command, deployments = packaging.split("## Deploy through OpenShell", maxsplit=1)[0].split(
            "nemo agents deploy", maxsplit=1
        )
        selected_environment, no_environment = deployments.split("If no AgentEnvironment was selected", maxsplit=1)

        assert packaging.count("nemo agents deploy") == 2
        assert "If an AgentEnvironment was selected" in packaging
        assert '--workspace "$WORKSPACE"' in create_command
        assert '--workspace "$WORKSPACE"' in selected_environment
        assert '--environment "$AGENT_ENVIRONMENT"' in selected_environment
        assert "AGENT_ENVIRONMENT=" not in no_environment
        assert "--environment" not in no_environment
        assert '--workspace "$WORKSPACE"' in no_environment

    def test_retrieval_recipes_references_are_packaged(self):
        skill = load_skills()["nemo-retrieval-recipes"]
        assert skill.source_dir is not None
        for relative in (
            "references/sdg.md",
            "references/embed.md",
            "references/rerank.md",
        ):
            assert (skill.source_dir / relative).is_file(), relative
        assert "nemo data-designer create" in skill.content
        assert "retrieve-eval" in skill.content

    def test_retrieval_recipes_stage1_handoff_is_documented(self):
        """Stage 1 publishes one fileset that both Automodel and retrieve-eval read."""
        skill = load_skills()["nemo-retrieval-recipes"]
        assert skill.source_dir is not None
        sdg = (skill.source_dir / "references" / "sdg.md").read_text()

        assert "NHX_BASE_URL" in sdg
        assert "generation_result.json" in sdg
        assert "generation_file" in sdg
        assert "query_counts" in sdg
        assert "must use their exact key sets" in sdg
        assert "training-only" not in skill.content
        assert "empty neg_doc" in sdg
        assert "enable_mining: true" in sdg
        assert "train_n_passages" in sdg

    def test_model_selection_benchmark_cache_is_packaged(self):
        skill = load_skills()["nemo-model-selection"]
        assert skill.source_dir is not None
        assert (skill.source_dir / "references" / "benchmark_cache.json").is_file()

    @pytest.mark.skipif(shutil.which("jq") is None, reason="try-agent verification requires jq")
    @pytest.mark.parametrize(
        ("resp", "rc", "verdict"),
        [
            ('{"choices": [{"message": {"content": "Reset it in the portal."}}]}', 0, "OK"),
            ('{"status": "succeeded", "response": "Hello", "error": null}', 0, "OK"),
            ("The answer is 42.", 0, "OK"),
            ("[2026-12-18 07:57:00] INFO Workflow result: 42", 0, "OK"),
            (r"\boxed{42}", 0, "OK"),
            ('"  \\n"', 0, "EMPTY_RESPONSE"),
            ('{"choices": []}', 0, "EMPTY_RESPONSE"),
            ('{"choices": [{"message": {"content": ""}}]}', 0, "EMPTY_RESPONSE"),
            ('{"choices": [{"message": {"content": "  \\n"}}]}', 0, "EMPTY_RESPONSE"),
            ('{"choices": [{"message": {"content": null}}]}', 0, "EMPTY_RESPONSE"),
            ('{"status": "succeeded", "response": ""}', 0, "EMPTY_RESPONSE"),
            ('{"status": "succeeded", "output": {}}', 0, "EMPTY_RESPONSE"),
            ('{"status": "failed", "response": "partial", "error": null}', 0, "INVOKE_ERROR"),
            ('{"status": false, "response": "ok"}', 0, "INVOKE_ERROR"),
            ('{"error": false, "response": "ok"}', 0, "INVOKE_ERROR"),
            ('{"status": "succeeded", "response": "ok", "error": {"message": "boom"}}', 0, "INVOKE_ERROR"),
            ('{"error": {"message": "boom"}}', 0, "INVOKE_ERROR"),
            ("[]", 0, "INVOKE_ERROR"),
            ('[{"error": "boom"}]', 0, "INVOKE_ERROR"),
            ("false", 0, "INVOKE_ERROR"),
            ('{"choices": "invalid"}', 0, "INVOKE_ERROR"),
            ('{"choices": [{"message": {"content": "hi"', 0, "INVOKE_ERROR"),
            ('[{"error": "boom"}', 0, "INVOKE_ERROR"),
            ('{"status": "succeeded", "response": "ok"}\n{"status": "failed", "response": "x"}', 0, "INVOKE_ERROR"),
            ("", 0, "EMPTY_RESPONSE"),
            (" \n", 0, "EMPTY_RESPONSE"),
            ('{"choices": [{"message": {"content": "answer"}}]}', 1, "INVOKE_FAILED (exit 1)"),
        ],
    )
    def test_try_agent_verification_rejects_empty_answers_and_errors(self, resp: str, rc: int, verdict: str):
        assert _run_try_agent_verification(resp, rc) == verdict

    def test_try_agent_verification_fails_closed_without_jq(self):
        resp = '{"choices": [{"message": {"content": ""}}]}'
        assert _run_try_agent_verification(resp, 0, path="") == "VERIFY_UNAVAILABLE (install jq)"

    def test_returns_new_dict_each_call(self):
        """Verify callers can't corrupt the cached data."""
        skills1 = load_skills()
        skills1.pop("inference")
        skills2 = load_skills()
        assert skills1 is not skills2
        assert "inference" in skills2

    def test_platform_skills_do_not_clobber_configured_base_url(self):
        """Platform skills must not unconditionally overwrite ``NHX_BASE_URL``.

        Regression guard: a skill that runs a bare
        ``export NHX_BASE_URL=http://localhost:8080`` clobbers a user's already
        configured *remote* platform. Skills should default to a local URL only
        when the var is unset (the ``${NHX_BASE_URL:=...}`` / ``${NHX_BASE_URL:-...}``
        idioms), so an existing remote is respected.
        """
        # A literal assignment (``export NHX_BASE_URL=http://...``) clobbers.
        # The parameter-expansion default forms (``${NHX_BASE_URL:=...}`` and
        # ``${NHX_BASE_URL:-...}``) are non-destructive and allowed.
        # A literal assignment to a concrete URL clobbers, whether or not it is
        # prefixed with ``export`` (``export NHX_BASE_URL=http://...`` or a bare
        # ``NHX_BASE_URL=http://...``). The parameter-expansion default forms
        # (``${NHX_BASE_URL:=...}`` and ``${NHX_BASE_URL:-...}``, with or without
        # a leading ``:`` no-op) are non-destructive and allowed.
        clobber = re.compile(r"(?:export\s+)?NHX_BASE_URL=(?!\"?\$\{NHX_BASE_URL:)")
        # A line carrying this inline marker is a deliberate, documented override
        # (e.g. the explicit "user selects the local Platform" path in
        # nemo-try-agent) and is intentionally exempt — the guard still catches
        # any *other* clobbering line in the same skill.
        allow_marker = "nhx-base-url-allow"
        offenders: list[str] = []
        for name, skill in load_skills().items():
            if skill.source_plugin != "platform":
                continue
            for match in clobber.finditer(skill.raw):
                line_start = skill.raw.rfind("\n", 0, match.start()) + 1
                line_end = skill.raw.find("\n", match.start())
                line_text = skill.raw[line_start : line_end if line_end != -1 else None]
                if allow_marker in line_text:
                    continue
                line = skill.raw[: match.start()].count("\n") + 1
                offenders.append(f"{name}:{line}")
        assert not offenders, (
            "Platform skills unconditionally overwrite NHX_BASE_URL, clobbering a "
            f"configured remote: {offenders}. Use "
            "': \"${NHX_BASE_URL:=http://localhost:8080}\"' so an existing value is respected."
        )
