# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run provenance: target identity via the runner contract, and timings."""

from __future__ import annotations

import json
from typing import cast

import pytest
from nhx_evals_sdk.agent_eval.evaluator import _describe_target
from nhx_evals_sdk.agent_eval.runtimes.sandbox.base import SandboxProvider
from nhx_evals_sdk.agent_eval.trials import AgentTaskRunner, RunnerInfo
from nhx_evals_sdk.values import Model


class _Runner:
    """A minimal runner fulfilling the AgentTaskRunner contract."""

    def runner_info(self) -> RunnerInfo:
        return RunnerInfo(name="gym", kind="runner", version="1.2.3", config={"resources_server": "mcqa"})

    async def run_tasks(self, tasks, config=None):  # pragma: no cover - not exercised here
        return []


class _RunnerMissingInfo:
    """A would-be runner without runner_info — no longer an AgentTaskRunner."""

    async def run_tasks(self, tasks, config=None):  # pragma: no cover - not exercised here
        return []


def test_runner_contract_is_satisfied_and_used() -> None:
    runner = _Runner()
    assert isinstance(runner, AgentTaskRunner)

    info = _describe_target(runner)
    assert (info.name, info.kind, info.version) == ("gym", "runner", "1.2.3")
    assert info.config == {"resources_server": "mcqa"}


def test_runner_info_is_required_by_the_runner_contract() -> None:
    # runner_info is part of AgentTaskRunner, not an optional add-on: a class without it is not a
    # runner, so the evaluator won't dispatch to it and provenance can never be missing.
    assert not isinstance(_RunnerMissingInfo(), AgentTaskRunner)


def test_every_shipped_runner_reports_a_stable_name_and_result_shaping_config() -> None:
    """Every shipped runner: a curated name (not a class name) and the settings that change results.

    Provenance that omits a result-shaping setting is worse than none — two runs that behaved
    differently would record identical metadata — so assert each runner surfaces its own knobs.
    """
    from pathlib import Path

    from nhx_evals_sdk.agent_eval.runtimes.callable_runtime import CallableAgentTaskRunner
    from nhx_evals_sdk.agent_eval.runtimes.docker_sandbox import DockerSandboxAgentRuntime
    from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborAgentTaskRunner, HarborRuntimeConfig

    async def _agent_fn(task):  # pragma: no cover - never called
        return None

    class _Provider:
        """Identity-only stub: runner_info reads `provider.name` and nothing else, so the rest of the
        SandboxProvider protocol is deliberately unimplemented and cast at the call site."""

        name = "docker"

    harness = {"harness": {"adapter_id": "nvidia.fabric.codex"}}
    runners = [
        (CallableAgentTaskRunner(_agent_fn), "callable", {"agent_fn", "parallelism"}),
        (DockerSandboxAgentRuntime(), "docker_sandbox", {"model", "image", "timeout_s", "instructions"}),
        (
            FabricAgentRuntime(config=harness),
            "fabric",
            {"model", "timeout_s", "adapter_id", "skills", "capture_trajectory", "sandbox", "image"},
        ),
        (
            FabricAgentRuntime(config=harness, sandbox=cast(SandboxProvider, _Provider())),
            "fabric",
            {"model", "timeout_s", "adapter_id", "skills", "capture_trajectory", "sandbox", "image"},
        ),
        (
            GymAgentTaskRunner(config=GymRuntimeConfig(agent="a", agent_config="c", resources_server="r")),
            "gym",
            {
                "resources_server",
                "agent",
                "model_type",
                "num_repeats",
                "bind_resources_server",
                "hydra_params",
                "env_secrets",
                "reward_key",
            },
        ),
        (
            HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=Path("/jobs"))),
            "harbor",
            {
                "agent_name",
                "agent_import_path",
                "agent_kwargs",
                "env_secrets",
                "env_vars",
                "effective_agent",
                "n_attempts",
                "jobs_dir",
                "reward_key",
            },
        ),
    ]

    for runner, expected_name, expected_config_keys in runners:
        info = runner.runner_info()
        assert info.name == expected_name, f"{type(runner).__name__} reported {info.name!r}"
        assert info.kind == "runner"
        missing = expected_config_keys - set(info.config)
        assert not missing, f"{expected_name} omits result-shaping config: {sorted(missing)}"


def test_provider_identity_is_stable_not_a_repr() -> None:
    # str(provider) yields a memory address, so two identical runs would record different metadata.
    from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime

    class _Provider:
        """Identity-only stub; see the note in the shipped-runners test above."""

        name = "docker"

    provider = cast(SandboxProvider, _Provider())
    info = FabricAgentRuntime(config={"harness": {"adapter_id": "x"}}, sandbox=provider).runner_info()
    assert info.config["sandbox"] == "docker"
    assert "0x" not in info.config["sandbox"]
    assert FabricAgentRuntime(config={"harness": {"adapter_id": "x"}}).runner_info().config["sandbox"] is None


def test_fabric_records_a_config_supplied_model_not_just_an_explicit_one() -> None:
    # _compose_config only overrides the config's default model when `model=` was passed explicitly, so
    # a config-supplied model is what actually runs. Reporting the constructor arg alone would give two
    # runs with different models identical provenance.
    from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime

    config = {"harness": {"adapter_id": "nvidia.fabric.codex"}, "models": {"default": {"model": "gpt-from-config"}}}

    assert FabricAgentRuntime(config=config).runner_info().config["model"] == "gpt-from-config"
    # An explicit model still wins — that is the precedence _compose_config applies.
    assert FabricAgentRuntime(config=config, model="gpt-explicit").runner_info().config["model"] == "gpt-explicit"
    assert FabricAgentRuntime(config={"harness": {"adapter_id": "x"}}).runner_info().config["model"] is None


def test_fabric_records_whether_trajectory_evidence_was_captured() -> None:
    # With capture off, no relay/ATIF exporter runs and the trial carries no trajectory evidence — so a
    # trajectory-scoring metric sees something different. Both modes must be distinguishable afterwards.
    from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime

    config = {"harness": {"adapter_id": "nvidia.fabric.codex"}}
    assert FabricAgentRuntime(config=config, capture_trajectory=True).runner_info().config["capture_trajectory"] is True
    assert (
        FabricAgentRuntime(config=config, capture_trajectory=False).runner_info().config["capture_trajectory"] is False
    )


def test_model_target_and_imported_trials_are_identified() -> None:
    model = _describe_target(Model(name="gpt-x", url="https://example/v1/chat/completions"))
    assert (model.name, model.kind) == ("gpt-x", "model")

    imported = _describe_target(None)  # trials supplied directly, no target ran
    assert (imported.name, imported.kind) == ("imported", "imported")


def test_harbor_records_the_effective_agent_when_a_custom_import_path_overrides_the_name() -> None:
    # run_job uses agent_import_path when set and ignores agent_name, so recording agent_name alone
    # would give two runs with different custom agents identical provenance.
    from pathlib import Path

    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborAgentTaskRunner, HarborRuntimeConfig

    def _info(**kwargs):
        return HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=Path("/jobs"), **kwargs)).runner_info().config

    custom = _info(agent_import_path="pkg_a:Agent", agent_model_name="model-a")
    assert custom["effective_agent"] == "pkg_a:Agent"
    assert custom["agent_model_name"] == "model-a"

    other = _info(agent_import_path="pkg_b:Agent", agent_model_name="model-b")
    assert other["effective_agent"] != custom["effective_agent"]

    # Built-in agents still resolve through agent_name, defaulting to Harbor's oracle.
    assert _info(agent_name="oracle")["effective_agent"] == "oracle"
    assert _info()["effective_agent"] == "oracle"


def test_gym_redacts_credential_looking_hydra_params() -> None:
    # hydra_params is a free-form Hydra escape hatch forwarded to `gym env start`, and RunnerInfo.config
    # is persisted into the run bundle — so a value that looks like a credential must not be written there.
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig

    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="a",
            agent_config="c",
            resources_server="r",
            hydra_params={
                "model": {"api_key": "sk-should-not-be-recorded", "temperature": 0.7},
                "env": {"HF_TOKEN": "hf_should-not-be-recorded"},
                "agent": {"nested": {"secret": "deep-should-not-be-recorded"}},
                "models": [
                    {"name": "m", "api_key": "sk-in-a-list-should-not-be-recorded"},
                ],
                "api_keys": ["sk-whole-list-should-not-be-recorded"],
            },
        )
    )

    recorded = runner.runner_info().config["hydra_params"]

    assert recorded == {
        "model": {
            "api_key": "<redacted>",
            "temperature": 0.7,  # not credential-shaped, kept verbatim for reproducibility
        },
        "env": {"HF_TOKEN": "<redacted>"},
        # Matching is on the full dotted path, so a credential stays redacted at any depth.
        "agent": {"nested": {"secret": "<redacted>"}},
        # A mapping inside a list reaches Gym just as a nested one does, so it is walked too. The
        # index contributes no path segment: the key marks the credential, not the position.
        "models": [{"name": "m", "api_key": "<redacted>"}],
        # A credential-shaped key wins over descending into it — the whole list goes.
        "api_keys": "<redacted>",
    }
    assert "should-not-be-recorded" not in json.dumps(recorded)


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        # Named by a marker standing as a word in the path.
        ({"env": {"SSH_PRIVATE_KEY": "not-a-real-private-key"}}, ["env.SSH_PRIVATE_KEY"]),
        ({"env": {"AWS_ACCESS_KEY_ID": "not-a-real-access-key"}}, ["env.AWS_ACCESS_KEY_ID"]),
        ({"env": {"KEY_PASSPHRASE": "not-a-real-passphrase"}}, ["env.KEY_PASSPHRASE"]),
        ({"headers": {"Authorization": "Basic not-a-real-authorization-header"}}, ["headers.Authorization"]),
        # Named by the shape of the value, for keys the caller invents.
        ({"env": {"KEYMAT": "-----BEGIN NOT A REAL PRIVATE KEY-----"}}, ["env.KEYMAT"]),
        ({"env": {"CI_JOB": "glpat-not-a-real-token"}}, ["env.CI_JOB"]),
        ({"env": {"S": "xoxp-not-a-real-token"}}, ["env.S"]),
        ({"env": {"T": "ASIANOTAREALKEYVALUE"}}, ["env.T"]),
        ({"env": {"G": "AIzaSyN0TAREALKEYVALUE00000000000000000"}}, ["env.G"]),
        # A prefix that is a bare run of letters collides with real words, so it is matched at its
        # full length: an identifier that merely starts that way is not a key.
        ({"region": "ASIAPACIFICBENCHMARKS2026"}, []),
        ({"region": "ASIA-SOUTHEAST-1-ZONE"}, []),
        ({"author": "AIzawaBenchmarkResults2026"}, []),
        ({"tokenizer": "o200k_base"}, []),
        ({"auth": "basic"}, []),
        # A segment that counts tokens is a budget, not a credential; the plural alone gets no pass.
        ({"max_tokens": "4096"}, []),
        ({"model": {"max_output_tokens": "4096"}}, []),
        ({"env": {"MAX_COMPLETION_TOKENS": "4096"}}, []),
        ({"env": {"API_TOKENS": "an-opaque-bearer-value-0123456789"}}, ["env.API_TOKENS"]),
        ({"env": {"GITHUB_TOKENS": "not-a-real-token-value"}}, ["env.GITHUB_TOKENS"]),
        ({"auth": {"tokens": "not-a-real-token-value"}}, ["auth.tokens"]),
        ({"api_key": {"max_tokens": "sits under a credential key"}}, ["api_key.max_tokens"]),
        # A *_file or *_path key holding a real path says where a credential is kept, not what it is,
        # even when the file is named like the token it holds.
        ({"backend_options": {"token_file": "/etc/sandbox-backend/token"}}, []),
        ({"env": {"API_KEY_PATH": "/run/secrets/api-key"}}, []),
        ({"token_file": "/run/secrets/hf_access_token.txt"}, []),
        ({"token_file": "/run/secrets/token.pem"}, []),
        ({"api_key_file": "/run/secrets/api-key.txt"}, []),
        # Anything else under such a key is still caught: a token, a relative path, a token behind a
        # slash, a single segment, or a base64-looking value.
        ({"backend_options": {"token_file": "an-opaque-bearer-value-0123456789"}}, ["backend_options.token_file"]),
        ({"api_key_file": "secrets/api-key"}, ["api_key_file"]),
        ({"token_file": "/tmp/token nvapi-not-a-real-key"}, ["token_file"]),
        ({"env": {"CI_JOB_FILE": "glpat-not-a-real-token"}}, ["env.CI_JOB_FILE"]),
        ({"token_file": "/nvapi-not-a-real-key-0123456789"}, ["token_file"]),
        ({"token_file": "/run/secrets/nvapi-not-a-real-key-0123456789"}, ["token_file"]),
        ({"token_file": "/run/secrets/nvapi-not-a-real-key-0123456789.txt"}, ["token_file"]),
        ({"api_key_path": "/home/user/ghp_notARealToken0123456789/key"}, ["api_key_path"]),
        ({"password_path": "/hunter2hunter2hunter2"}, ["password_path"]),
        ({"client_secret_file": "/AbCdEf+gh/IjKlMnOpQrStUv=="}, ["client_secret_file"]),
        # A key is checked as written and with its camelCase words split; either form can show the marker.
        (
            {"backend_options": {"clientSecret": "opaque-value", "token_file": "/etc/sandbox-backend/token"}},
            ["backend_options.clientSecret"],
        ),
        ({"backend_options": {"auth": {"accessToken": "opaque-value"}}}, ["backend_options.auth.accessToken"]),
        ({"HFToken": "opaque-value"}, ["HFToken"]),
        ({"passPhrase": "opaque-value"}, ["passPhrase"]),
        ({"APIkey": "opaque-value"}, ["APIkey"]),
        ({"model": {"maxTokens": "4096"}}, []),
        ({"model": {"maxOutputTokens": "4096"}}, []),
    ],
)
def test_credential_shaped_settings_covers_the_credentials_a_caller_can_forward(
    settings: dict[str, object], expected: list[str]
) -> None:
    """The marker and value sets are what stands between a forwarded setting and a durable leak.

    They are shared with :func:`redact_credentials`, so a gap here is both a credential written to a
    harness's own artifacts and one recorded verbatim in the run bundle.
    """
    from nhx_evals_sdk.agent_eval.runtimes.provenance import credential_shaped_settings

    assert credential_shaped_settings(settings) == expected


def test_gym_redacts_a_token_shaped_value_under_an_innocuous_key() -> None:
    # Gym has no rejection guard: `env_vars` and `hydra_params` are recorded, not refused. So a
    # credential under a key the caller invented is caught only by the shape of the value, and
    # redaction has to recognise the same shapes the Harbor config edge refuses.
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig

    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="a",
            agent_config="c",
            resources_server="r",
            env_vars={"MY_SVC_CRED": "nvapi-should-not-be-recorded", "GYM_MODE": "fast"},
            hydra_params={"model": {"creds": ["nvapi-should-not-be-recorded"], "temperature": 0.7}},
        )
    )

    recorded = runner.runner_info().config

    assert recorded["env_vars"] == {"MY_SVC_CRED": "<redacted>", "GYM_MODE": "fast"}
    assert recorded["hydra_params"] == {"model": {"creds": ["<redacted>"], "temperature": 0.7}}
    assert "should-not-be-recorded" not in json.dumps(recorded)


def test_harbor_agent_kwargs_cannot_carry_a_credential_into_the_run_bundle() -> None:
    # Unlike Gym's hydra_params, redacting is not enough here: Harbor persists the same kwargs across
    # its own job dir, which the SDK does not own. So the config refuses the value outright, and what
    # reaches the run bundle is what a caller may safely pass.
    from pathlib import Path

    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborAgentTaskRunner, HarborRuntimeConfig

    with pytest.raises(ValueError, match="extra_env.OPENAI_API_KEY"):
        HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            agent_kwargs={"extra_env": {"OPENAI_API_KEY": "sk-should-not-be-recorded"}},
        )

    runner = HarborAgentTaskRunner(
        config=HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            agent_import_path="pkg:Agent",
            agent_kwargs={"fabric_adapter_id": "nvidia.fabric.codex", "fabric_environment_env": {"HOME": "/root"}},
        )
    )

    recorded = runner.runner_info().config["agent_kwargs"]

    assert recorded == {"fabric_adapter_id": "nvidia.fabric.codex", "fabric_environment_env": {"HOME": "/root"}}


def test_harbor_records_env_secret_refs_not_values(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborAgentTaskRunner, HarborRuntimeConfig
    from nhx_evals_sdk.values.common import SecretRef

    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-recorded")
    runner = HarborAgentTaskRunner(
        config=HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            env_secrets={"OPENAI_API_KEY": SecretRef("openai-api-key")},
            env_vars={"FABRIC_LOG": "debug"},
        )
    )

    recorded = runner.runner_info().config

    assert recorded["env_secrets"] == {"OPENAI_API_KEY": "openai-api-key"}
    assert recorded["env_vars"] == {"FABRIC_LOG": "debug"}
    assert "should-not-be-recorded" not in json.dumps(recorded)


def test_gym_redacts_credential_looking_env_vars() -> None:
    # env_vars needs redaction at least as much as hydra_params: an environment variable is the
    # conventional way to hand a process an API key, so a caller doing the obvious thing would
    # otherwise write one straight into the run bundle.
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig

    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="a",
            agent_config="c",
            resources_server="r",
            env_vars={
                "WMT_TRANSLATION_COMET_PY_CACHE": "/shared/cache",
                "OPENAI_API_KEY": "sk-should-not-be-recorded",
                "HF_TOKEN": "hf_should-not-be-recorded",
                "AWS_SECRET_ACCESS_KEY": "should-not-be-recorded",
                "DB_PASSWORD": "should-not-be-recorded",
            },
        )
    )

    recorded = runner.runner_info().config["env_vars"]

    assert recorded == {
        # The reason the field exists — a cache path is provenance worth keeping verbatim.
        "WMT_TRANSLATION_COMET_PY_CACHE": "/shared/cache",
        "OPENAI_API_KEY": "<redacted>",
        "HF_TOKEN": "<redacted>",
        "AWS_SECRET_ACCESS_KEY": "<redacted>",
        "DB_PASSWORD": "<redacted>",
    }
    assert "should-not-be-recorded" not in json.dumps(recorded)


def test_model_provenance_records_the_endpoint_and_invocation_params() -> None:
    # A name alone is not an identity: the same model served from two URLs, or run at two different
    # temperatures, would otherwise record identical provenance.
    from nhx_evals_sdk.values import RunConfigOnlineModel
    from nhx_evals_sdk.values.params import InferenceParams

    params = RunConfigOnlineModel(inference=InferenceParams(temperature=0.0, max_tokens=256), max_retries=5)
    info = _describe_target(Model(name="gpt-x", url="https://a.example/v1/chat/completions"), params)

    assert (info.name, info.kind) == ("gpt-x", "model")
    assert info.config["url"] == "https://a.example/v1/chat/completions"
    assert info.config["params"]["inference"] == {"temperature": 0.0, "max_tokens": 256}
    assert info.config["params"]["max_retries"] == 5

    # Same name, different endpoint -> distinguishable.
    other = _describe_target(Model(name="gpt-x", url="https://b.example/v1/chat/completions"), params)
    assert other.config["url"] != info.config["url"]


def _load_example(name: str):
    """Import an example runtime module.

    The example runtimes use relative imports, so they are imported as a package with the SDK
    package root on sys.path.
    """
    import importlib
    import sys
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module(f"examples.run_agent_eval.{name}")


def _example_runtimes() -> list[object]:
    workflow = _load_example("workflow_runtime")
    return [workflow.WorkflowAgentRuntime()]


def test_example_runtimes_still_satisfy_the_runner_contract() -> None:
    """Making runner_info required silently breaks any runner that lacks it.

    `AgentTaskRunner` is runtime_checkable and isinstance-dispatched, so a runner without
    `runner_info` stops matching and the evaluator raises "unsupported agent-eval target type" — at
    run time, with nothing at import time to warn you. The shipped runtimes were updated; the example
    runtimes were missed once already, so assert on those too.
    """
    for runtime in _example_runtimes():
        assert isinstance(runtime, AgentTaskRunner), f"{type(runtime).__name__} is no longer an AgentTaskRunner"
        assert runtime.runner_info().name, f"{type(runtime).__name__} reported an empty name"
