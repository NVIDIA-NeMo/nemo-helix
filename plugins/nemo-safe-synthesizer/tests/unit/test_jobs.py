# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.client.errors import PermissionDeniedError as ClientPermissionDeniedError
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_safe_synthesizer.config.replace_pii import LLMConfig, PiiReplacementPlan, ReplacePiiConfig
from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerJobConfig as PluginJobConfig
from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerParameters
from nemo_safe_synthesizer_plugin.jobs import generate
from nemo_safe_synthesizer_plugin.jobs.generate import GenerateJob

DEFAULT_WORKSPACE = "default"
DEFAULT_DATA_SOURCE = "default/test-data#file.csv"


def _client_error(error_cls, status_code: int, detail: str):
    """Build a NemoHTTPError subclass from an httpx.Response, as the typed client raises."""
    request = httpx.Request("GET", "http://test")
    response = httpx.Response(status_code=status_code, json={"detail": detail}, request=request)
    return error_cls(response)


@contextmanager
def _patch_jobs_client(jobs_client: MagicMock, files_client: MagicMock) -> Generator[None, None, None]:
    """Patch the typed clients the compiler derives from the platform client.

    The compiler validates the ``data_source`` fileset via
    ``AsyncFilesClient.from_client(client).get_fileset(...)`` and then resolves
    the pretrained-model adapter via an attempt-scoped Jobs client lookup.
    """
    with (
        patch("nemo_safe_synthesizer_plugin.jobs.generate.AsyncFilesClient.from_client", return_value=files_client),
        patch("nemo_safe_synthesizer_plugin.jobs.generate.AsyncJobsClient.from_client", return_value=jobs_client),
    ):
        yield


@pytest.fixture
def mock_files_client():
    mock_client = MagicMock()
    mock_client.get_fileset = AsyncMock()
    return mock_client


@pytest.fixture
def mock_sdk(mock_files_client):
    return MagicMock()


@pytest.fixture(autouse=True)
def files_client_patch(mock_files_client):
    with patch(
        "nemo_safe_synthesizer_plugin.jobs.generate.AsyncFilesClient.from_client", return_value=mock_files_client
    ):
        yield


@pytest.fixture(autouse=True)
def models_client():
    models_client = MagicMock()
    provider_response = MagicMock()
    provider_response.data.return_value = MagicMock(name="provider")
    models_client.get_provider = AsyncMock(return_value=provider_response)
    models_client.get_provider_route_openai_url = MagicMock(
        return_value="http://nhx-host/apis/inference-gateway/v2/workspaces/default/provider/my-nim/-/v1"
    )
    with patch("nemo_safe_synthesizer_plugin.jobs.generate.AsyncModelsClient.from_client", return_value=models_client):
        yield models_client


def _make_spec(
    data_source: str = DEFAULT_DATA_SOURCE,
    model_provider: str | None = None,
    replace_pii: ReplacePiiConfig | None = None,
):
    if model_provider is not None and replace_pii is None:
        replace_pii = ReplacePiiConfig(llm=LLMConfig(model_id="nvidia/nemotron"))
    return PluginJobConfig(
        data_source=data_source,
        pii_model_provider=model_provider,
        config=SafeSynthesizerParameters(replace_pii=replace_pii),
    )


async def _compile(spec, mock_sdk, *, profile: str | None = None, options: dict | None = None):
    return await GenerateJob.compile(
        workspace=DEFAULT_WORKSPACE,
        spec=spec,
        entity_client=MagicMock(),
        job_name=None,
        async_sdk=mock_sdk,
        profile=profile,
        options=options,
    )


@pytest.mark.asyncio
async def test_job_config_compiler_validates_data_source(mock_sdk, mock_files_client):
    spec = _make_spec(data_source="my-workspace/my-fileset#data.csv")

    await _compile(spec, mock_sdk)

    mock_files_client.get_fileset.assert_awaited_once_with(name="my-fileset", workspace="my-workspace")


@pytest.mark.asyncio
async def test_job_config_compiler_accepts_default_replace_pii_config(mock_sdk):
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "pii_model_provider": "default/my-nim",
            "config": {"replace_pii": {"llm": {"model_id": "nvidia/nemotron"}}},
        }
    )

    result = await _compile(spec, mock_sdk)

    assert spec.config.replace_pii is not None
    assert len(result["steps"]) == 1


@pytest.mark.asyncio
async def test_job_config_compiler_data_source_not_found(mock_sdk, mock_files_client):
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.json.return_value = {"detail": "not found"}
    mock_response.text = "not found"
    mock_files_client.get_fileset.side_effect = ClientNotFoundError(mock_response)

    with pytest.raises(HelixJobCompilationError, match="Could not find fileset"):
        await _compile(_make_spec(), mock_sdk)


@pytest.mark.asyncio
async def test_job_config_compiler_data_source_permission_denied(mock_sdk, mock_files_client):
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.json.return_value = {"detail": "denied"}
    mock_response.text = "denied"
    mock_files_client.get_fileset.side_effect = ClientPermissionDeniedError(mock_response)

    with pytest.raises(PermissionError, match="Access denied to fileset"):
        await _compile(_make_spec(), mock_sdk)


@pytest.mark.asyncio
async def test_job_config_compiler_with_pii_model_provider(mock_sdk, models_client):
    result = await _compile(_make_spec(model_provider="default/my-nim"), mock_sdk)

    models_client.get_provider.assert_awaited_once_with(name="my-nim", workspace="default")
    step = next(iter(result["steps"]))
    assert step["executor"]["provider"] == "gpu"
    env = {e["name"]: e.get("value") for e in step.get("environment", [])}
    assert env["PII_INFERENCE_ENDPOINT_PATH"] == "/apis/inference-gateway/v2/workspaces/default/provider/my-nim/-/v1"


@pytest.mark.asyncio
async def test_job_config_compiler_uses_safe_synthesizer_tasks_image(mock_sdk, monkeypatch):
    monkeypatch.setattr(generate.plugin_config, "container_image", "nhx-safe-synthesizer-tasks")
    monkeypatch.setattr(generate.plugin_config, "container_image_ref", None)
    monkeypatch.setattr(generate, "get_qualified_image", lambda name: f"registry.example.com/nemo/{name}:test-tag")

    result = await _compile(_make_spec(), mock_sdk)

    step = next(iter(result["steps"]))
    assert step["executor"]["provider"] == "gpu"
    assert step["executor"]["container"]["image"] == "registry.example.com/nemo/nhx-safe-synthesizer-tasks:test-tag"
    assert step["executor"]["container"]["entrypoint"] == [
        "python",
        "-m",
        "nemo_safe_synthesizer_plugin.tasks.safe_synthesizer",
    ]


@pytest.mark.asyncio
async def test_job_config_compiler_uses_submitted_profile(mock_sdk, monkeypatch):
    monkeypatch.setattr(generate.plugin_config, "job_executor_profile", "configured-default")

    result = await _compile(_make_spec(), mock_sdk, profile="research")

    step = next(iter(result["steps"]))
    assert step["executor"]["profile"] == "research"


@pytest.mark.asyncio
async def test_job_config_compiler_rejects_submit_options(mock_sdk):
    with pytest.raises(HelixJobCompilationError, match="does not support submit options"):
        await _compile(_make_spec(), mock_sdk, options={"slurm": {"nodes": 4}})


@pytest.mark.asyncio
async def test_job_config_compiler_uses_image_ref_override(mock_sdk, monkeypatch):
    monkeypatch.setattr(generate.plugin_config, "container_image_ref", "nhx-safe-synthesizer-tasks:local")
    get_qualified_image = MagicMock(side_effect=AssertionError("image ref overrides should not be qualified"))
    monkeypatch.setattr(generate, "get_qualified_image", get_qualified_image)

    result = await _compile(_make_spec(), mock_sdk)

    step = next(iter(result["steps"]))
    assert step["executor"]["provider"] == "gpu"
    assert step["executor"]["container"]["image"] == "nhx-safe-synthesizer-tasks:local"
    get_qualified_image.assert_not_called()


@pytest.mark.asyncio
async def test_job_config_compiler_validates_pretrained_model_job(mock_sdk, mock_files_client):
    jobs_client = MagicMock()
    jobs_client.get_job_result = AsyncMock(
        return_value=MagicMock(artifact_url="default/job-results-prior#results/attempt-1/adapter")
    )
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "pretrained_model_job": "prior-safe-synth-job",
            "config": {},
        }
    )

    with _patch_jobs_client(jobs_client, mock_files_client):
        await _compile(spec, mock_sdk)

    jobs_client.get_job_attempt.assert_not_called()
    jobs_client.get_job_result.assert_awaited_once_with(
        name="adapter",
        job="prior-safe-synth-job",
        workspace=DEFAULT_WORKSPACE,
    )


@pytest.mark.asyncio
async def test_plugin_job_config_allows_pretrained_model_job_runtime_config(mock_sdk, mock_files_client):
    jobs_client = MagicMock()
    jobs_client.get_job_result = AsyncMock(
        return_value=MagicMock(artifact_url="default/job-results-prior#results/attempt-1/adapter")
    )
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "pretrained_model_job": "prior-safe-synth-job",
            "config": {},
        }
    )

    with _patch_jobs_client(jobs_client, mock_files_client):
        compiled = await _compile(spec, mock_sdk)
    step = next(iter(compiled["steps"]))
    reparsed = PluginJobConfig.model_validate(step["config"])

    assert "pretrained_model" not in step["config"]["config"].get("training", {})
    assert reparsed.pretrained_model_job == "prior-safe-synth-job"


def test_task_job_config_allows_pretrained_model_job_with_missing_training():
    job_config = MagicMock()
    job_config.pretrained_model_job = "prior-safe-synth-job"
    job_config.model_dump.return_value = {
        "data_source": DEFAULT_DATA_SOURCE,
        "pretrained_model_job": "prior-safe-synth-job",
        "config": {"generation": {"num_records": 25}},
    }

    runtime_config = generate._task_job_config(job_config)

    assert runtime_config["config"] == {"generation": {"num_records": 25}}


def test_task_job_config_allows_pretrained_model_job_with_non_dict_training():
    job_config = MagicMock()
    job_config.pretrained_model_job = "prior-safe-synth-job"
    job_config.model_dump.return_value = {
        "data_source": DEFAULT_DATA_SOURCE,
        "pretrained_model_job": "prior-safe-synth-job",
        "config": {"training": "local-adapter"},
    }

    runtime_config = generate._task_job_config(job_config)

    assert runtime_config["config"]["training"] == "local-adapter"


def test_task_job_config_preserves_pretrained_model_without_pretrained_model_job():
    job_config = MagicMock()
    job_config.pretrained_model_job = None
    job_config.model_dump.return_value = {
        "data_source": DEFAULT_DATA_SOURCE,
        "config": {"training": {"pretrained_model": "HuggingFaceTB/SmolLM3-3B"}},
    }

    runtime_config = generate._task_job_config(job_config)

    assert runtime_config["config"]["training"]["pretrained_model"] == "HuggingFaceTB/SmolLM3-3B"


@pytest.mark.asyncio
async def test_job_config_compiler_pretrained_model_job_not_found(mock_sdk, mock_files_client):
    jobs_client = MagicMock()
    jobs_client.get_job_result = AsyncMock(side_effect=_client_error(ClientNotFoundError, 404, "not found"))
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "pretrained_model_job": "other-ws/prior-safe-synth-job",
            "config": {"enable_replace_pii": False},
        }
    )

    with _patch_jobs_client(jobs_client, mock_files_client):
        with pytest.raises(HelixJobCompilationError, match="Could not find adapter result"):
            await _compile(spec, mock_sdk)


def test_plugin_job_config_prefers_pretrained_model_job_over_conflicting_source(caplog):
    with caplog.at_level(logging.WARNING):
        result = PluginJobConfig.model_validate(
            {
                "data_source": DEFAULT_DATA_SOURCE,
                "pretrained_model_job": "prior-safe-synth-job",
                "config": {"training": {"pretrained_model": "some-other-model"}},
            }
        )

    assert result.pretrained_model_job == "prior-safe-synth-job"
    assert result.config.training.pretrained_model == "HuggingFaceTB/SmolLM3-3B"
    assert any(
        "pretrained_model_job" in record.message and "pretrained_model" in record.message for record in caplog.records
    )


def test_plugin_job_config_pretrained_model_job_matches_default_no_warning(caplog):
    with caplog.at_level(logging.WARNING):
        result = PluginJobConfig.model_validate(
            {
                "data_source": DEFAULT_DATA_SOURCE,
                "pretrained_model_job": "prior-safe-synth-job",
                "config": {"training": {"pretrained_model": "HuggingFaceTB/SmolLM3-3B"}},
            }
        )

    assert result.pretrained_model_job == "prior-safe-synth-job"
    assert result.config.training.pretrained_model == "HuggingFaceTB/SmolLM3-3B"
    assert not any(
        "pretrained_model_job" in record.message and "pretrained_model" in record.message for record in caplog.records
    )


def test_plugin_job_config_pretrained_model_job_alone_no_warning(caplog):
    with caplog.at_level(logging.WARNING):
        result = PluginJobConfig.model_validate(
            {
                "data_source": DEFAULT_DATA_SOURCE,
                "pretrained_model_job": "prior-safe-synth-job",
                "config": {},
            }
        )

    assert result.pretrained_model_job == "prior-safe-synth-job"
    assert result.config.training.pretrained_model == "HuggingFaceTB/SmolLM3-3B"
    assert not any(
        "pretrained_model_job" in record.message and "pretrained_model" in record.message for record in caplog.records
    )


@pytest.mark.asyncio
async def test_job_config_compiler_pii_model_provider_wrong_format(mock_sdk):
    with pytest.raises(HelixJobCompilationError, match="Expected 'workspace/provider_name'"):
        await _compile(_make_spec(model_provider="no-slash-here"), mock_sdk)


def test_plugin_job_config_enable_flags():
    spec = PluginJobConfig.model_validate(
        {"data_source": "default/data#file.csv", "config": {"enable_synthesis": False, "enable_replace_pii": False}}
    )

    assert spec.enable_synthesis is False
    assert spec.config.replace_pii is None


def test_plugin_job_config_enable_flags_schema():
    schema = PluginJobConfig.model_json_schema()
    config_schema = schema["$defs"]["SafeSynthesizerParameters"]

    assert "enable_synthesis" not in schema["properties"]
    assert "enable_synthesis" in config_schema["properties"]
    assert "enable_replace_pii" in config_schema["properties"]


@pytest.mark.asyncio
async def test_job_config_compiler_requires_a_provider_for_pii_discovery(mock_sdk, models_client):
    spec = _make_spec(replace_pii=ReplacePiiConfig())

    with pytest.raises(HelixJobCompilationError, match="Set pii_model_provider"):
        await _compile(spec, mock_sdk)

    models_client.get_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_job_config_compiler_requires_the_discovery_model_id(mock_sdk):
    spec = _make_spec(model_provider="default/my-nim", replace_pii=ReplacePiiConfig())

    with pytest.raises(HelixJobCompilationError, match="replace_pii.llm.model_id"):
        await _compile(spec, mock_sdk)


@pytest.mark.asyncio
async def test_job_config_compiler_allows_an_inline_plan_without_a_provider(mock_sdk, models_client):
    spec = _make_spec(replace_pii=ReplacePiiConfig(replacement_plan=PiiReplacementPlan()))

    await _compile(spec, mock_sdk)

    models_client.get_provider.assert_not_awaited()


def test_plugin_job_config_default_pii_replacement_discovers_its_plan():
    spec = PluginJobConfig.model_validate({"data_source": "default/data#file.csv", "config": {}})

    assert spec.config.replace_pii is not None
    assert spec.config.replace_pii.replacement_plan == "auto_discovery"
    assert spec.pii_model_provider is None


@pytest.mark.parametrize("plan", ["/etc/hosts", "plan.yaml"])
def test_plugin_job_config_rejects_a_replacement_plan_file(plan):
    with pytest.raises(ValueError, match="A job cannot read a plan file"):
        PluginJobConfig.model_validate(
            {"data_source": DEFAULT_DATA_SOURCE, "config": {"replace_pii": {"replacement_plan": plan}}}
        )


def test_plugin_job_config_loads_a_stored_pii_v2_spec():
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "config": {"replace_pii": {"globals": {"locales": ["en_US"]}, "steps": [{"rows": {"update": []}}]}},
        }
    )

    assert spec.uses_removed_pii_v2_config is True
    assert spec.model_dump()["config"]["replace_pii"] == {"schema_version": 3}
    assert "uses_removed_pii_v2_config" not in spec.model_dump()


@pytest.mark.asyncio
async def test_job_config_compiler_rejects_a_new_pii_v2_job(mock_sdk):
    spec = PluginJobConfig.model_validate(
        {
            "data_source": DEFAULT_DATA_SOURCE,
            "pii_model_provider": "default/my-nim",
            "config": {"replace_pii": {"steps": [], "llm": {"model_id": "nvidia/nemotron"}}},
        }
    )

    with pytest.raises(HelixJobCompilationError, match="removed in PII replacement v3"):
        await _compile(spec, mock_sdk)
