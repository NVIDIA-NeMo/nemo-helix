# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Describing a live runner as the target spec that reproduces it as a job."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import Mock

import pytest
from nemo_evals.api.fields import TasksetRef
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_spec import (
    AgentEvalInputSpec,
    GymAgentSource,
    GymPlacement,
    GymRunnerTarget,
    HarborBuiltinAgentSource,
    HarborImportedAgentSource,
    HarborModelName,
    HarborRunnerTarget,
)
from nemo_evals.jobs.runner_targets import UnsubmittableRunnerError, runner_to_target
from nemo_evals.sdk.resources import Evaluator
from nemo_helix_plugin.evals.client import EvaluatorClient
from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
    HarborAgentTaskRunner,
    HarborEnvironmentConfig,
    HarborRuntimeConfig,
)
from nhx_evals_sdk.values import SecretRef
from pydantic import ValidationError

#: Target fields a runtime config cannot supply, so a round-trip cannot check them here: ``kind``
#: discriminates the target union. The placement supplies the environment, agent instance and Gym version.
#: ``resolved_config`` is what submit-time resolution of a registered agent writes; a live runner never has one.
#: ``docker`` asks the deployment for a Docker-enabled sandboxed Gym host; a local runner uses its own machine's.
WIRE_ONLY_TARGET_FIELDS = {"kind", "environment", "agent_ref_name", "gym_version", "resolved_config", "docker"}

#: The runtime's three agent-selection fields become the target's one ``source``.
HARBOR_AGENT_VALUES = {
    "agent_name": "codex",
    "agent_import_path": "custom_agent:Agent",
    "agent_model_name": "model",
}
HARBOR_CARRIED_VALUES = {
    "agent_kwargs": {"temperature": 0.2},
    # A bare ref travels as-is; the platform resolves it in the job's workspace.
    "env_secrets": {"OPENAI_API_KEY": "openai-api-key"},
    "env_vars": {"FABRIC_LOG": "debug"},
    "n_attempts": 2,
    "n_concurrent_trials": 3,
    "max_retries": 2,
    "artifacts": ["/app/output"],
    "trace_dir": "/app/traces",
    "reward_key": "score",
    "agent_setup_timeout_multiplier": 12.0,
    "agent_timeout_multiplier": 5.0,
    "verifier_timeout_multiplier": 3.0,
}
HARBOR_REJECTED_VALUES = {
    "job_name": "existing-job",
    "force_rerun": True,
    "quiet": False,
    "agent_dir": Path("local-agent"),
    "timeout_multiplier": 2.0,
    "environment_build_timeout_multiplier": 2.0,
    "environment": HarborEnvironmentConfig(import_path="custom.environment:Environment"),
    # Local directories: a submitted run names a skills FileSet on its source instead.
    "skills": [Path("local-skills")],
}
#: Travels on the agent's source, whether the agent is built in or imported.
HARBOR_SOURCE_VALUES = {"mcp_servers": [{"name": "docs", "transport": "sse", "url": "https://mcp.example.com/sse"}]}


@pytest.mark.parametrize(
    ("kind", "flat", "source"),
    [
        ("fabric", {"config": {"harness": {"adapter_id": "x"}}, "model": "p/m"}, {"agent": "calc"}),
        ("harbor", {"agent_name": "codex", "agent_model_name": "m"}, {"name": "oracle"}),
        ("harbor", {"agent_import_path": "x:Y"}, {"import_path": "a:B"}),
        ("harbor", {"agent_name": None}, {"agent": "calc"}),
        ("harbor", {"model_name": "m"}, {"name": "oracle"}),
        (
            "gym",
            {"agent": "a", "agent_config": "c.yaml", "agent_ref_name": "x"},
            {"component": "a", "config": "c.yaml"},
        ),
    ],
)
@pytest.mark.parametrize("mixed", [False, True], ids=["flat", "mixed"])
@pytest.mark.parametrize("explicit_kind", [True, False], ids=["explicit-kind", "default-kind"])
def test_flat_runner_fields_point_submitters_to_source(
    kind: str, flat: dict, source: dict, mixed: bool, explicit_kind: bool
) -> None:
    target = dict(flat)
    if explicit_kind:
        target["kind"] = kind
    if mixed:
        target["source"] = source
    with pytest.raises(ValidationError) as exc:
        AgentEvalInputSpec.model_validate({"tasks": "suite", "target": target})
    [error] = exc.value.errors()
    assert error["loc"] == ("target", "source")
    assert "target.source" in error["msg"]
    assert error["input"] is None


@pytest.mark.parametrize(
    ("kind", "endpoint"),
    [
        ("model", {"name": "example", "url": "https://example.com"}),
        ("agent", {"format": "nemo_agent_toolkit", "name": "example", "url": "https://example.com"}),
    ],
)
def test_endpoint_targets_can_still_omit_kind(kind: str, endpoint: dict) -> None:
    spec = AgentEvalInputSpec.model_validate({"tasks": "suite", "target": {kind: endpoint}})
    assert spec.target is not None and spec.target.kind == kind


class _OfflinePath(Path):
    """A path that fails the test if anything inspects or creates it on the local filesystem."""

    def exists(self, *, follow_symlinks: bool = True) -> bool:
        raise AssertionError("local filesystem accessed")

    def mkdir(self, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        raise AssertionError("local filesystem modified")


def test_harbor_configuration_survives_submission_without_local_storage(tmp_path):
    config = HarborRuntimeConfig.model_validate(
        {"jobs_dir": _OfflinePath(tmp_path / "jobs"), **HARBOR_AGENT_VALUES, **HARBOR_CARRIED_VALUES}
    )
    assert isinstance(config.jobs_dir, _OfflinePath)
    runner = HarborAgentTaskRunner(config=config)
    # Conversion must not inspect the caller's filesystem or start Harbor.
    target = runner_to_target(runner)
    assert isinstance(target, HarborRunnerTarget)
    assert target.model_dump(mode="json") == {
        "kind": "harbor",
        "source": {"import_path": "custom_agent:Agent", "model_name": "model"},  # the import path wins
        **HARBOR_CARRIED_VALUES,
        "closed_book": False,
    }


_FAKE_KEY = "sk-not-a-real-key-0123456789"


@pytest.mark.parametrize(
    ("env_vars", "message"),
    [
        ({"X": "${WORKER_VAR}"}, "looks like a ${NAME} template"),
        ({"MODEL_CREDS": _FAKE_KEY}, "look like plaintext credentials"),
        ({"OPENAI_API_KEY": "x"}, "appear in both env_vars and env_secrets"),
    ],
)
def test_harbor_invalid_env_vars_surface_their_own_message_without_the_value(tmp_path, env_vars, message):
    # `model_copy` skips validators, so the target's own validation is what refuses it.
    config = HarborRuntimeConfig(
        jobs_dir=tmp_path, env_secrets={"OPENAI_API_KEY": SecretRef("openai-api-key")}
    ).model_copy(update={"env_vars": env_vars})

    with pytest.raises(UnsubmittableRunnerError, match=re.escape(message)) as excinfo:
        runner_to_target(HarborAgentTaskRunner(config=config))

    assert _FAKE_KEY not in str(excinfo.value)
    assert _FAKE_KEY not in str(excinfo.value.__cause__)


def test_nested_harbor_target_error_does_not_echo_the_value():
    with pytest.raises(ValidationError) as excinfo:
        AgentEvalInputSpec.model_validate(
            {"tasks": TasksetRef("suite"), "target": {"kind": "harbor", "env_vars": {"MODEL_CREDS": _FAKE_KEY}}}
        )
    assert "plaintext credentials" in str(excinfo.value)
    assert _FAKE_KEY not in str(excinfo.value)


def test_a_harbor_runner_without_an_import_path_submits_its_built_in_agent(tmp_path):
    runner = HarborAgentTaskRunner(
        config=HarborRuntimeConfig(jobs_dir=tmp_path, agent_name="codex", agent_model_name="m")
    )
    assert runner_to_target(runner).source == HarborBuiltinAgentSource(name="codex", model=HarborModelName(name="m"))
    with pytest.raises(UnsubmittableRunnerError, match="selects no agent"):
        runner_to_target(HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=tmp_path, agent_name=None)))


def test_every_harbor_runtime_field_has_a_submission_policy():
    assert set(HarborRuntimeConfig.model_fields) == (
        set(HARBOR_AGENT_VALUES)
        | set(HARBOR_CARRIED_VALUES)
        | set(HARBOR_REJECTED_VALUES)
        | set(HARBOR_SOURCE_VALUES)
        | {"jobs_dir"}
    )


def test_an_agents_mcp_servers_travel_on_its_source(tmp_path):
    def runner(**agent: object) -> HarborAgentTaskRunner:
        return HarborAgentTaskRunner(
            config=HarborRuntimeConfig.model_validate({"jobs_dir": tmp_path, **agent, **HARBOR_SOURCE_VALUES})
        )

    for agent in ({"agent_name": "codex"}, {"agent_import_path": "custom_agent:Agent"}):
        target = runner_to_target(runner(**agent))
        assert isinstance(target, HarborRunnerTarget)
        assert target.model_dump(mode="json")["source"]["mcp_servers"] == [
            {**HARBOR_SOURCE_VALUES["mcp_servers"][0], "command": None, "args": []}
        ]
    # The submit-time refusal, here: every trial of an agent that takes no MCP servers would fail.
    with pytest.raises(UnsubmittableRunnerError, match="doesn't support MCP servers"):
        runner_to_target(runner(agent_name="oracle"))


def test_an_agent_given_no_mcp_servers_is_not_asked_what_it_supports(monkeypatch):
    """Reading an agent's capabilities imports its module, which a source that gives it nothing must not pay for."""

    def lookup(name: str) -> None:
        raise ImportError(f"the module of {name} was imported")

    monkeypatch.setattr("nemo_evals.jobs.agent_spec.harbor_agent_capabilities", lookup)

    assert HarborBuiltinAgentSource(name="terminus-2").mcp_servers == []


def test_an_agent_whose_module_cannot_be_imported_is_refused(monkeypatch):
    """An import error raised as it is gets past validation and comes back as a server error."""

    def lookup(name: str) -> None:
        raise ImportError("No module named 'litellm'")

    monkeypatch.setattr("nemo_evals.jobs.agent_spec.harbor_agent_capabilities", lookup)

    with pytest.raises(ValidationError, match="'terminus-2' can't be loaded.*No module named 'litellm'"):
        HarborBuiltinAgentSource.model_validate({"name": "terminus-2", **HARBOR_SOURCE_VALUES})


@pytest.mark.parametrize(
    ("source", "serialized"),
    [
        (HarborBuiltinAgentSource(name="codex", mcp_servers=[]), {"name": "codex", "model": None}),
        (HarborImportedAgentSource(import_path="x:Y", mcp_servers=[]), {"import_path": "x:Y", "model_name": None}),
    ],
)
def test_a_source_without_mcp_servers_serializes_as_it_did_before_the_field(source, serialized):
    """A task Job rebuilt from an older plan runs on that plan's dispatcher image, which refuses the field."""
    assert source.model_dump(mode="json") == serialized
    assert type(source).model_validate(serialized) == source


@pytest.mark.parametrize("source", [{"name": "codex"}, {"import_path": "x:Y"}])
@pytest.mark.parametrize(
    ("servers", "message"),
    [
        (
            [{"name": "docs", "url": "https://a.example"}, {"name": "docs", "url": "https://b.example"}],
            "repeated: docs",
        ),
        # Assembled, so the secrets scan doesn't read the source line as a URL holding a credential.
        ([{"name": "docs", "url": "https://user:" + _FAKE_KEY + "@mcp.example.com/sse"}], "can't hold a credential"),
    ],
)
def test_every_agent_source_checks_its_mcp_servers_without_echoing_them(source, servers, message):
    model = HarborBuiltinAgentSource if "name" in source else HarborImportedAgentSource
    with pytest.raises(ValidationError, match=message) as excinfo:
        model.model_validate({**source, "mcp_servers": servers})
    assert "input_value" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("agent", "server", "refusal"),
    [
        (
            "vibe",
            {"name": "docs", "url": "https://mcp.example.com/sse"},
            "'vibe' can't use MCP server 'docs' over `sse`",
        ),
        ("vibe", {"name": "docs", "transport": "http", "url": "https://mcp.example.com/mcp"}, None),
        ("codex", {"name": "docs", "url": "https://mcp.example.com/sse"}, None),
        (
            "openhands",
            {"name": "probe", "transport": "stdio", "command": "python", "args": ["-c", 'print("hello")']},
            "'openhands' can't take MCP server 'probe'",
        ),
        ("openhands", {"name": "probe", "transport": "stdio", "command": "python", "args": ["-m", "probe"]}, None),
        (
            "openhands-sdk",
            {"name": "probe", "transport": "stdio", "command": "python", "args": ["-c", 'print("hello")']},
            None,
        ),
    ],
)
def test_an_mcp_server_the_agent_fails_on_in_every_trial_is_refused(agent, server, refusal):
    """Harbor 0.24 says both agents support MCP servers: vibe then refuses `sse`, and openhands writes a
    quoted value into its TOML config unescaped."""
    body = {"name": agent, "mcp_servers": [server]}
    if refusal is None:
        assert HarborBuiltinAgentSource.model_validate(body).mcp_servers[0].name == server["name"]
    else:
        with pytest.raises(ValidationError, match=refusal):
            HarborBuiltinAgentSource.model_validate(body)


def test_harbor_unset_trial_concurrency_stays_optional_on_the_wire():
    target = runner_to_target(HarborAgentTaskRunner(config=HarborRuntimeConfig(agent_name="oracle")))
    assert isinstance(target, HarborRunnerTarget)
    assert target.n_concurrent_trials is None
    assert target.model_dump(mode="json")["n_concurrent_trials"] is None


def test_harbor_config_dump_round_trip_makes_trial_concurrency_explicit():
    config = HarborRuntimeConfig.model_validate(HarborRuntimeConfig(agent_name="oracle").model_dump())
    target = runner_to_target(HarborAgentTaskRunner(config=config))
    assert isinstance(target, HarborRunnerTarget)
    assert target.n_concurrent_trials == 4


def test_harbor_trial_concurrency_still_rejects_zero():
    with pytest.raises(ValidationError):
        HarborRunnerTarget(n_concurrent_trials=0)


def test_harbor_optional_trial_concurrency_keeps_the_openapi_nullable_marker():
    schema = HarborRunnerTarget.model_json_schema()["properties"]["n_concurrent_trials"]
    assert schema["nullable"] is True


def test_harbor_submit_rejects_flat_options_for_the_installed_fabric_agent(monkeypatch):
    config = HarborRuntimeConfig(
        agent_import_path="nhx_evals_sdk.agent_eval.runtimes.harbor.fabric_installed_agent:FabricInstalledAgent",
        agent_kwargs={"fabric_telemetry": "none", "fabric_max_turns": 3},
    )
    evaluator = Evaluator(client=EvaluatorClient(base_url="http://test", workspace="default"))
    create_job = Mock()
    monkeypatch.setattr(evaluator._executor, "create_agent_eval", create_job)
    with pytest.raises(
        ValidationError, match=r"agent_kwargs\.fabric_max_turns.*agent_kwargs\.fabric_telemetry.*fabric_config"
    ):
        evaluator.submit(tasks=TasksetRef("suite"), target=HarborAgentTaskRunner(config=config))
    create_job.assert_not_called()


@pytest.mark.parametrize("field,value", HARBOR_REJECTED_VALUES.items())
def test_harbor_rejects_settings_the_job_cannot_preserve(tmp_path, monkeypatch, field, value):
    config = HarborRuntimeConfig(jobs_dir=tmp_path, agent_import_path="custom_agent:Agent", **{field: value})
    evaluator = Evaluator(client=EvaluatorClient(base_url="http://test", workspace="default"))
    create_job = Mock()
    monkeypatch.setattr(evaluator._executor, "create_agent_eval", create_job)
    with pytest.raises(UnsubmittableRunnerError, match=field):
        evaluator.submit(tasks=TasksetRef("suite"), target=HarborAgentTaskRunner(config=config))
    create_job.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("dataset_path", "dataset"), ("task_names", []), ("job_dir", "job"), ("run_job", Mock())],
)
def test_harbor_rejects_local_execution_overrides(tmp_path, monkeypatch, field, value):
    runner = HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=tmp_path), **{field: value})
    evaluator = Evaluator(client=EvaluatorClient(base_url="http://test", workspace="default"))
    create_job = Mock()
    monkeypatch.setattr(evaluator._executor, "create_agent_eval", create_job)
    with pytest.raises(UnsubmittableRunnerError, match=field):
        evaluator.submit(tasks=TasksetRef("suite"), target=runner)
    create_job.assert_not_called()


def test_harbor_offline_runner_requires_saved_trial_rescoring(tmp_path):
    with pytest.raises(UnsubmittableRunnerError, match="config"):
        runner_to_target(HarborAgentTaskRunner(job_dir=tmp_path))


def test_harbor_refuses_gym_placement(tmp_path):
    with pytest.raises(UnsubmittableRunnerError, match="GymPlacement"):
        runner_to_target(HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=tmp_path)), GymPlacement())


def test_harbor_revalidates_mutated_configuration(tmp_path):
    config = HarborRuntimeConfig(jobs_dir=tmp_path)
    config.n_attempts = 0
    with pytest.raises(UnsubmittableRunnerError) as raised:
        runner_to_target(HarborAgentTaskRunner(config=config))
    assert isinstance(raised.value.__cause__, ValidationError)


def _configured() -> GymRuntimeConfig:
    """A config with every field set away from its default.

    Defaults would let a dropped field pass by coincidence — the target would carry the same value
    the runner had, for the wrong reason.
    """
    return GymRuntimeConfig(
        agent="simple_agent",
        agent_config="responses_api_agents/simple_agent/configs/simple_agent.yaml",
        resources_server="gdpval",
        model_type="openai_model",
        bind_resources_server=False,
        hydra_params={"simple_agent": {"responses_api_agents": {"x": 1}}},
        env_vars={"WMT_TRANSLATION_COMET_PY_CACHE": "/shared/cache"},
        env_secrets={"NVIDIA_API_KEY": SecretRef("evals/nvidia-api-key")},
        num_repeats=3,
        concurrency=7,
        startup_timeout_s=1800.0,
        collection_timeout_s=3600.0,
        shutdown_grace_s=45.0,
        reward_key="score",
        scoring="external",
    )


def test_a_gym_runner_describes_itself_as_a_submittable_target() -> None:
    # The point of the conversion: an evaluation someone got working locally becomes a job spec
    # without retyping its configuration — which is where the subtle divergences come from.
    config = _configured()

    target = runner_to_target(GymAgentTaskRunner(config=config))

    assert isinstance(target, GymRunnerTarget)
    assert target.kind == "gym"
    # Every runtime field arrives, unchanged. What is excluded is the set with no runtime
    # counterpart, listed in one place so a new wire-only field is a deliberate addition here
    # rather than a puzzling failure.
    assert target.model_dump(exclude=WIRE_ONLY_TARGET_FIELDS | {"source"}) == config.model_dump(
        exclude={"agent", "agent_config"}
    )
    assert target.source == GymAgentSource(component=config.agent, config=config.agent_config)


def test_gym_runner_submission_carries_refs_but_not_custom_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    class Resolver:
        def env_var_for(self, secret_ref: SecretRef, env_name: str) -> str:
            return "PRIVATE_SRC"

    monkeypatch.setenv("PRIVATE_SRC", "private-value")
    config = GymRuntimeConfig(
        agent="a", agent_config="a.yaml", resources_server="r", env_secrets={"KEY": SecretRef("ws/key")}
    )
    target = runner_to_target(GymAgentTaskRunner(config=config, secret_resolver=Resolver()))
    assert target.env_secrets == {"KEY": SecretRef("ws/key")}
    serialized = target.model_dump_json()
    assert "private-value" not in serialized
    assert "PRIVATE_SRC" not in serialized


def test_every_field_actually_travels_rather_than_defaulting() -> None:
    # Guards the failure this conversion exists to prevent: a field silently dropped, so the
    # submitted job runs something different from what was tested. Asserting values differ from
    # their defaults is what makes the round-trip above meaningful.
    config = _configured()
    defaults = {
        name: field.get_default(call_default_factory=True) for name, field in GymRuntimeConfig.model_fields.items()
    }
    carried = runner_to_target(GymAgentTaskRunner(config=config)).model_dump(exclude=WIRE_ONLY_TARGET_FIELDS)

    indistinguishable = [name for name, value in carried.items() if value == defaults.get(name)]
    assert not indistinguishable, (
        f"these fields match their defaults, so carrying them is untested: {indistinguishable}"
    )


def test_the_config_read_back_is_the_one_the_runner_holds() -> None:
    # The conversion reads `runner.config`, not `runner_info()`, because the latter redacts
    # credential-shaped values — rebuilding from it would submit `<redacted>` as a real setting.
    config = GymRuntimeConfig(
        agent="a",
        agent_config="c",
        resources_server="r",
        env_vars={"OPENAI_API_KEY": "sk-real-value", "HTTPS_PROXY": "http://proxy:8080"},
    )
    runner = GymAgentTaskRunner(config=config)

    target = runner_to_target(runner)

    assert runner.runner_info().config["env_vars"]["OPENAI_API_KEY"] == "<redacted>"
    assert isinstance(target, GymRunnerTarget)
    assert target.env_vars["OPENAI_API_KEY"] == "sk-real-value"


def test_configuration_with_no_json_form_is_refused_rather_than_failing_at_submit() -> None:
    """`hydra_params` and `env_vars` are typed loosely enough to hold anything.

    A callable survives `GymRuntimeConfig` construction and only fails inside
    `model_dump(mode="json")` when the spec is posted — a `PydanticSerializationError` raised from
    the transport, naming neither the runner nor the field. This module promises to refuse what
    cannot travel, so the refusal has to happen here.
    """
    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="a",
            agent_config="c",
            resources_server="r",
            hydra_params={"callback": lambda value: value},
        )
    )

    with pytest.raises(UnsubmittableRunnerError) as excinfo:
        runner_to_target(runner)

    message = str(excinfo.value)
    assert "JSON" in message, "the message should say what is wrong with the value"
    assert "hydra_params" in message, "and name the fields that are free-form"


def test_an_unsupported_runner_is_refused_by_name() -> None:
    # Only Gym has a target today. A runner with no wire form must say so rather than produce a
    # spec that silently runs something else.
    class _Unsupported:
        def runner_info(self):  # pragma: no cover - never reached
            raise NotImplementedError

        async def run_tasks(self, tasks, config=None):  # pragma: no cover - never reached
            return []

    with pytest.raises(UnsubmittableRunnerError) as excinfo:
        runner_to_target(_Unsupported())

    message = str(excinfo.value)
    assert "_Unsupported" in message, "the message must name the runner that could not be converted"
    # Points at the alternative rather than dead-ending.
    assert "AgentEvaluator()" in message


def test_a_custom_environment_run_with_a_secret_is_submittable_from_a_runner() -> None:
    """A FileSet environment and a model credential, arriving from the runner and the placement.

    A sandboxed deployment refuses credential-shaped plaintext in ``env_vars``, so this combination
    is what a real custom-environment evaluation needs, and both halves have to reach one target.
    """
    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="simple_agent",
            agent_config="responses_api_agents/simple_agent/configs/simple_agent.yaml",
            resources_server="gdpval",
            env_secrets={"NVIDIA_API_KEY": SecretRef("evals/nvidia-api-key")},
        )
    )
    placement = GymPlacement(
        gym_version="1.2.3+fix.1",
        environment=FilesetRef(root="evals/gdpval-env"),
        agent_ref_name="gdpval_simple_agent",
    )

    target = runner_to_target(runner, placement)

    assert isinstance(target, GymRunnerTarget)
    assert target.environment is not None and target.environment.root == "evals/gdpval-env"
    assert target.env_secrets["NVIDIA_API_KEY"].root == "evals/nvidia-api-key"
    assert target.agent_ref_name == "gdpval_simple_agent"
    assert target.agent_config == "responses_api_agents/simple_agent/configs/simple_agent.yaml"
    spec = AgentEvalInputSpec(tasks=TasksetRef("gdpval"), target=target)
    assert spec.model_dump(mode="json")["target"]["gym_version"] == "1.2.3+fix.1"


def test_a_runner_submitted_without_a_placement_keeps_its_own_agent_config() -> None:
    target = runner_to_target(GymAgentTaskRunner(config=_configured()))

    assert isinstance(target, GymRunnerTarget)
    assert target.agent_config == "responses_api_agents/simple_agent/configs/simple_agent.yaml"
    assert target.environment is None
    assert target.agent_ref_name is None
    assert "gym_version" not in target.model_dump()


@pytest.mark.parametrize("version", ["", " 1", "1.*", "registry.example/gym:latest", "git+https://example.com/gym"])
def test_gym_version_requires_a_build_name(version: str) -> None:
    with pytest.raises(ValidationError, match="gym_version"):
        GymPlacement(gym_version=version)
    with pytest.raises(ValidationError, match="gym_version"):
        GymRunnerTarget(source=GymAgentSource(component="agent", config="c"), gym_version=version)


def test_a_placement_for_a_runner_that_cannot_be_placed_is_refused() -> None:
    # Ignoring a placement aimed at the wrong runner would submit a job without the environment.
    class _Unsupported:
        def runner_info(self):  # pragma: no cover - never reached
            raise NotImplementedError

        async def run_tasks(self, tasks, config=None):  # pragma: no cover - never reached
            return []

    with pytest.raises(UnsubmittableRunnerError, match="GymPlacement"):
        runner_to_target(_Unsupported(), GymPlacement(environment=FilesetRef(root="ws/env")))


def test_a_hand_written_target_cannot_name_a_variable_both_ways_either() -> None:
    # Same rule as GymRuntimeConfig, because a hand-written spec never passes through one.
    with pytest.raises(ValidationError, match="GYM_MODEL_KEY"):
        GymRunnerTarget(
            source=GymAgentSource(component="simple_agent", config="c"),
            resources_server="mcqa",
            env_vars={"GYM_MODEL_KEY": "plaintext"},
            env_secrets={"GYM_MODEL_KEY": SecretRef("evals/nvidia-api-key")},
        )


def test_gym_startup_timeout_default_covers_server_dependency_installs() -> None:
    # Local runs and submitted jobs must time out alike.
    target = GymRunnerTarget(source=GymAgentSource(component="simple_agent", config="c"), resources_server="mcqa")
    config = GymRuntimeConfig(agent="simple_agent", agent_config="c")

    assert target.startup_timeout_s == 600.0
    assert config.startup_timeout_s == target.startup_timeout_s
