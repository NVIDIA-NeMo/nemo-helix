# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import io
import logging
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import data_designer.config as dd
import httpx
import nemo_anonymizer_plugin.tasks.anonymizer.evaluate as evaluate_task_module
import pandas as pd
import pytest
import yaml
from anonymizer.config.anonymizer_config import AnonymizerConfig, Detect, EvaluateConfig, Rewrite
from anonymizer.config.models import EvaluateModelSelection, RewriteModelSelection
from anonymizer.config.regex import RegexRule
from anonymizer.config.replace_strategies import Redact, Substitute
from anonymizer.engine.constants import (
    COL_DETECTION_VALID,
    COL_ENTITY_COVERAGE,
    COL_JUDGE_EVALUATION,
    COL_MISSED_ENTITIES,
    COL_TYPE_FIDELITY_VALID,
)
from anonymizer.engine.ndd.adapter import FailedRecord
from anonymizer.interface.factory import GLINER_MODEL_ALIAS
from anonymizer.interface.results import AnonymizerResult
from nemo_anonymizer_plugin.app import context as context_module
from nemo_anonymizer_plugin.app.input import AnonymizerInputSpec
from nemo_anonymizer_plugin.app.model_configs import SelectedModelsOverrides
from nemo_anonymizer_plugin.app.task_config import (
    AnonymizerRequest,
    AnonymizerStepConfig,
    EvaluateRequest,
    EvaluateStepConfig,
)
from nemo_anonymizer_plugin.jobs import evaluate as evaluate_job_module
from nemo_anonymizer_plugin.jobs.evaluate import EvaluateJob
from nemo_anonymizer_plugin.sdk.job_results import AnonymizerJobResults
from nemo_anonymizer_plugin.sdk.resources import AnonymizerResource
from nemo_anonymizer_plugin.service import EVALUATE_JOB_SOURCE, RUN_JOB_SOURCE, AnonymizerService
from nemo_anonymizer_plugin.tasks.anonymizer.run import write_result_artifacts
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.providers import CPUExecutionProvider
from nemo_helix_plugin.jobs.schemas import HelixJobStatus

_RUN_JOB_ID = "job-run-1"
_MODEL_CONFIGS_YAML = "model_configs:\n- alias: judge\n  model: test/model\n  provider: provider\n"


def _selections(alias: str = "judge", *, evaluate: dict[str, str] | None = None) -> SelectedModelsOverrides:
    return SelectedModelsOverrides(
        detection={"entity_validator": alias, "entity_augmenter": alias},
        replace={"replacement_generator": alias},
        evaluate=dict.fromkeys(EvaluateModelSelection.model_fields, alias) if evaluate is None else evaluate,
    )


def _run_request(
    config: AnonymizerConfig, *, selected_models: SelectedModelsOverrides | None = None
) -> AnonymizerRequest:
    return AnonymizerRequest(
        config=config,
        data=AnonymizerInputSpec(
            source="inputs#records.csv",
            text_column="bio",
            data_summary="Short biographies",
        ),
        model_configs=[dd.ModelConfig(alias="judge", model="test/model", provider="provider")],
        selected_models=selected_models or _selections(),
    )


def _run_job(request: AnonymizerRequest, *, status: HelixJobStatus = HelixJobStatus.COMPLETED) -> SimpleNamespace:
    step_config = AnonymizerStepConfig(request=request, model_configs_yaml=_MODEL_CONFIGS_YAML, dd_model_providers=[])
    return SimpleNamespace(
        id=_RUN_JOB_ID, source=RUN_JOB_SOURCE, status=status, spec=step_config.model_dump(mode="json")
    )


def _patch_jobs_client(monkeypatch: pytest.MonkeyPatch, get_job: AsyncMock) -> None:
    jobs = SimpleNamespace(get_job=get_job)
    monkeypatch.setattr(evaluate_job_module.AsyncJobsClient, "from_client", staticmethod(lambda _client: jobs))


def _returning(job: SimpleNamespace) -> AsyncMock:
    return AsyncMock(return_value=Mock(data=Mock(return_value=job)))


async def _to_spec(request: EvaluateRequest) -> EvaluateStepConfig:
    return await EvaluateJob.to_spec(
        request,
        workspace="team-a",
        entity_client=object(),
        async_sdk=AsyncMock(spec=AsyncNemoClient),
        is_local=False,
    )


@pytest.fixture
def provider_registry(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    registry = AsyncMock(return_value=None)
    monkeypatch.setattr(context_module, "make_model_provider_registry", registry)
    return registry


async def test_evaluate_to_spec_inherits_models_and_config_from_run_job(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
) -> None:
    run_request = _run_request(AnonymizerConfig(replace=Substitute()))
    get_job = _returning(_run_job(run_request))
    _patch_jobs_client(monkeypatch, get_job)

    step_config = await _to_spec(EvaluateRequest(job="anon-run-1"))

    get_job.assert_awaited_once_with(workspace="team-a", name="anon-run-1")
    assert step_config.source_job_id == _RUN_JOB_ID
    assert isinstance(step_config.source_request.config.replace, Substitute)
    assert step_config.source_request.data.text_column == "bio"
    rendered = yaml.safe_load(step_config.model_configs_yaml)
    assert rendered["selected_models"] == _selections().model_dump(exclude_none=True)
    provider_registry.assert_awaited_once()


async def test_evaluate_to_spec_adds_request_models_to_run_job_pool(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
) -> None:
    _patch_jobs_client(monkeypatch, _returning(_run_job(_run_request(AnonymizerConfig(replace=Substitute())))))
    request = EvaluateRequest(
        job="anon-run-1",
        model_configs=[dd.ModelConfig(alias="other", model="test/other", provider="provider")],
        selected_models=SelectedModelsOverrides(
            evaluate=dict.fromkeys(EvaluateModelSelection.model_fields, "other"),
        ),
    )

    step_config = await _to_spec(request)

    rendered = yaml.safe_load(step_config.model_configs_yaml)
    assert [mc["alias"] for mc in rendered["model_configs"]] == ["other", "judge"]
    assert rendered["selected_models"]["detection"]["entity_validator"] == "judge"
    assert rendered["selected_models"]["evaluate"]["entity_coverage_judge"] == "other"


async def test_evaluate_to_spec_request_model_replaces_run_model_with_same_alias(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
) -> None:
    _patch_jobs_client(monkeypatch, _returning(_run_job(_run_request(AnonymizerConfig(replace=Redact())))))
    request = EvaluateRequest(
        job="anon-run-1",
        model_configs=[dd.ModelConfig(alias="judge", model="test/bigger", provider="provider")],
    )

    step_config = await _to_spec(request)

    rendered = yaml.safe_load(step_config.model_configs_yaml)
    assert [(mc["alias"], mc["model"]) for mc in rendered["model_configs"]] == [("judge", "test/bigger")]


async def test_evaluate_to_spec_layers_evaluate_overrides_on_run_selections(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
) -> None:
    run_selections = _selections()
    run_selections.detection = {"entity_validator": "judge", "entity_augmenter": "judge"}
    run_request = _run_request(AnonymizerConfig(replace=Substitute()), selected_models=run_selections)
    _patch_jobs_client(monkeypatch, _returning(_run_job(run_request)))
    request = EvaluateRequest(
        job="anon-run-1",
        selected_models=SelectedModelsOverrides(evaluate={"entity_coverage_judge": "judge"}),
    )

    step_config = await _to_spec(request)

    rendered = yaml.safe_load(step_config.model_configs_yaml)["selected_models"]
    assert rendered["detection"] == run_selections.detection
    assert rendered["replace"] == run_selections.replace
    assert rendered["evaluate"] == run_selections.evaluate


_SHARED_ROLES = SelectedModelsOverrides(
    detection={"entity_validator": "worker", "entity_augmenter": "worker", "latent_detector": "worker"},
    replace={"replacement_generator": "worker"},
)


@pytest.mark.parametrize(
    ("config", "run_selections", "judge"),
    [
        pytest.param(
            AnonymizerConfig(rewrite=Rewrite()),
            _SHARED_ROLES.model_copy(
                update={
                    "rewrite": dict.fromkeys(RewriteModelSelection.model_fields, "worker") | {"evaluator": "grader"}
                }
            ),
            "grader",
            id="rewrite-evaluator",
        ),
        pytest.param(
            AnonymizerConfig(replace=Redact()),
            _SHARED_ROLES.model_copy(
                update={"detection": {**(_SHARED_ROLES.detection or {}), "entity_validator": ["grader", "worker"]}}
            ),
            "grader",
            id="entity-validator-pool",
        ),
    ],
)
async def test_evaluate_to_spec_defaults_unset_judges_to_run_models(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
    config: AnonymizerConfig,
    run_selections: SelectedModelsOverrides,
    judge: str,
) -> None:
    run_request = _run_request(config, selected_models=run_selections)
    run_request.model_configs = [
        dd.ModelConfig(alias=alias, model="test/model", provider="provider") for alias in ("worker", "grader")
    ]
    _patch_jobs_client(monkeypatch, _returning(_run_job(run_request)))
    request = EvaluateRequest(
        job="anon-run-1", selected_models=SelectedModelsOverrides(evaluate={"rewrite_judge": "worker"})
    )

    step_config = await _to_spec(request)

    judges = yaml.safe_load(step_config.model_configs_yaml)["selected_models"]["evaluate"]
    assert judges == dict.fromkeys(EvaluateModelSelection.model_fields, judge) | {"rewrite_judge": "worker"}


@pytest.mark.parametrize(
    ("config", "evaluate_config", "missing_role"),
    [
        pytest.param(AnonymizerConfig(replace=Redact()), EvaluateConfig(), "entity_coverage_judge", id="replace"),
        pytest.param(AnonymizerConfig(rewrite=Rewrite()), EvaluateConfig(), "rewrite_judge", id="rewrite"),
        pytest.param(
            AnonymizerConfig(replace=Redact()),
            EvaluateConfig(compute_detection_validity=True),
            "detection_validity_judge",
            id="detection-validity",
        ),
    ],
)
async def test_evaluate_to_spec_rejects_judge_roles_missing_from_model_pool(
    monkeypatch: pytest.MonkeyPatch,
    provider_registry: AsyncMock,
    config: AnonymizerConfig,
    evaluate_config: EvaluateConfig,
    missing_role: str,
) -> None:
    roles = {role: "judge" for role in EvaluateModelSelection.model_fields} | {missing_role: "absent"}
    run_request = _run_request(config, selected_models=_selections(evaluate=roles))
    _patch_jobs_client(monkeypatch, _returning(_run_job(run_request)))

    with pytest.raises(HelixJobCompilationError, match=missing_role):
        await _to_spec(EvaluateRequest(job="anon-run-1", config=evaluate_config))
    provider_registry.assert_not_awaited()


async def test_evaluate_to_spec_rejects_unfinished_run_job(monkeypatch: pytest.MonkeyPatch) -> None:
    run_job = _run_job(_run_request(AnonymizerConfig(replace=Redact())), status=HelixJobStatus.ACTIVE)
    _patch_jobs_client(monkeypatch, _returning(run_job))

    with pytest.raises(HelixJobCompilationError, match="only completed runs can be evaluated"):
        await _to_spec(EvaluateRequest(job="anon-run-1"))


async def test_evaluate_to_spec_rejects_missing_run_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_jobs_client(monkeypatch, AsyncMock(side_effect=NotFoundError(httpx.Response(404, text="missing"))))

    with pytest.raises(HelixJobCompilationError, match="not found in workspace 'team-a'"):
        await _to_spec(EvaluateRequest(job="anon-run-1"))


async def test_evaluate_to_spec_rejects_job_that_is_not_an_anonymizer_run(monkeypatch: pytest.MonkeyPatch) -> None:
    evaluate_job = SimpleNamespace(
        id="job-eval-0",
        source=EVALUATE_JOB_SOURCE,
        status=HelixJobStatus.COMPLETED,
        spec={"request": {"job": "anon-run-0"}},
    )
    _patch_jobs_client(monkeypatch, _returning(evaluate_job))

    with pytest.raises(HelixJobCompilationError, match="is not an anonymizer run job"):
        await _to_spec(EvaluateRequest(job="anon-eval-1"))


async def test_evaluate_to_spec_reports_unreadable_run_job_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    run_job = _run_job(_run_request(AnonymizerConfig(replace=Redact())))
    run_job.spec = {**run_job.spec, "model_configs_yaml": None}
    _patch_jobs_client(monkeypatch, _returning(run_job))

    with pytest.raises(HelixJobCompilationError, match=r"(?s)has a spec this version cannot read.*model_configs_yaml"):
        await _to_spec(EvaluateRequest(job="anon-run-1"))


async def test_evaluate_compile_runs_evaluate_task_command() -> None:
    step_config = EvaluateStepConfig(
        request=EvaluateRequest(job="anon-run-1"),
        source_job_id=_RUN_JOB_ID,
        source_request=_run_request(AnonymizerConfig(replace=Redact())),
        model_configs_yaml=_MODEL_CONFIGS_YAML,
        dd_model_providers=[],
    )

    spec = await EvaluateJob.compile(
        workspace="team-a",
        spec=step_config,
        entity_client=object(),
        job_name="anon-eval-1",
        async_sdk=AsyncMock(spec=AsyncNemoClient),
    )

    executor = spec.steps[0].executor
    assert isinstance(executor, CPUExecutionProvider)
    assert executor.container.command == ["nemo_anonymizer_plugin.tasks.evaluate"]
    assert importlib.util.find_spec("nemo_anonymizer_plugin.tasks.evaluate.__main__") is not None
    assert EvaluateStepConfig.model_validate(spec.steps[0].config) == step_config


def test_write_result_artifacts_encodes_judge_columns_with_no_struct_fields(tmp_path: Path) -> None:
    judged = pd.DataFrame(
        {
            "bio": ["Alice", "Bob"],
            COL_JUDGE_EVALUATION: [{}, {}],
            COL_MISSED_ENTITIES: [[{}], []],
            COL_ENTITY_COVERAGE: [0.5, None],
        }
    )
    judged.loc[1, COL_JUDGE_EVALUATION] = float("nan")
    result = AnonymizerResult(dataframe=judged, trace_dataframe=judged, resolved_text_column="bio", failed_records=[])

    write_result_artifacts(result, tmp_path, original_text_column="bio")

    assert pd.read_parquet(tmp_path / "dataset.parquet")[COL_JUDGE_EVALUATION].tolist() == ["{}", None]
    saved = AnonymizerJobResults(tmp_path)
    dataset = saved.load_dataset()
    assert dataset[COL_JUDGE_EVALUATION].tolist() == [{}, None]
    assert dataset[COL_MISSED_ENTITIES].tolist() == [[{}], []]
    assert dataset["bio"].tolist() == ["Alice", "Bob"]
    assert dataset[COL_ENTITY_COVERAGE].tolist()[0] == 0.5
    assert saved.load_trace()[COL_JUDGE_EVALUATION].tolist() == [{}, None]


def test_load_trace_reads_nested_struct_with_all_null_field(tmp_path: Path) -> None:
    observations = [
        {"observations": [{"value": "Alice", "native_score": None}, {"value": "EMP-482913", "native_score": None}]},
        {"observations": [{"value": "Bob", "native_score": None}]},
    ]
    trace = pd.DataFrame({"bio": ["Alice EMP-482913", "Bob"], "_augmentation_detection_result": observations})
    result = AnonymizerResult(dataframe=trace, trace_dataframe=trace, resolved_text_column="bio", failed_records=[])

    write_result_artifacts(result, tmp_path, original_text_column="bio")

    loaded = AnonymizerJobResults(tmp_path).load_trace()
    assert loaded["_augmentation_detection_result"].tolist() == observations
    assert loaded["bio"].tolist() == ["Alice EMP-482913", "Bob"]


def _saved_run_archive(tmp_path: Path) -> bytes:
    run_dir = tmp_path / "run-job"
    write_result_artifacts(
        AnonymizerResult(
            dataframe=pd.DataFrame(
                {"bio": ["Alice lives in Paris", "Bob"], "bio_replaced": ["Maria lives in Rome", None]}
            ),
            trace_dataframe=pd.DataFrame(
                {
                    "bio": ["Alice lives in Paris", "Bob"],
                    "bio_replaced": ["Maria lives in Rome", None],
                    "final_entities": [[{"value": "Alice", "label": "first_name"}], None],
                }
            ),
            resolved_text_column="bio",
            failed_records=[FailedRecord(record_id="0", step="detection", reason="parse error")],
        ),
        run_dir / "artifacts",
        original_text_column="bio",
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(run_dir / "artifacts", arcname="artifacts")
    return buffer.getvalue()


def _evaluated_result() -> AnonymizerResult:
    judged = pd.DataFrame(
        {
            "bio": ["Alice lives in Paris", "Bob works at Acme"],
            "bio_replaced": ["Maria lives in Rome", "Tom works at Initech"],
            COL_ENTITY_COVERAGE: [0.5, None],
            COL_MISSED_ENTITIES: [[{"value": "Paris", "label": "city", "reasoning": "kept"}], None],
            COL_DETECTION_VALID: [True, None],
            COL_TYPE_FIDELITY_VALID: [False, None],
            COL_JUDGE_EVALUATION: [{"privacy": {"score": 2, "reasoning": "ok"}}, None],
        }
    )
    return AnonymizerResult(
        dataframe=judged,
        trace_dataframe=judged,
        resolved_text_column="bio",
        failed_records=[FailedRecord(record_id="1", step="entity_coverage_judge", reason="timeout")],
    )


def _evaluate_saved_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_request: AnonymizerRequest,
    *,
    current_run_job_id: str = _RUN_JOB_ID,
) -> dict[str, object]:
    captured: dict[str, object] = {}
    jobs_client = Mock()
    jobs_client.get_job.return_value.data.return_value.id = current_run_job_id
    jobs_client.download_job_result.return_value.read.return_value = _saved_run_archive(tmp_path)
    captured["jobs_client"] = jobs_client

    class FakeAnonymizer:
        def __init__(self, *, model_configs: str, model_providers: object, artifact_path: Path) -> None:
            captured["model_configs"] = model_configs

        def evaluate(self, output: AnonymizerResult, *, config: EvaluateConfig) -> AnonymizerResult:
            captured["output"] = output
            captured["config"] = config
            return _evaluated_result()

    monkeypatch.setattr(evaluate_task_module, "client_from_platform", lambda _sdk, _cls: jobs_client)
    monkeypatch.setattr(evaluate_task_module, "Anonymizer", FakeAnonymizer)
    storage = StoragePaths(ephemeral=tmp_path / "ephemeral", persistent=tmp_path / "persistent")
    ctx = JobContext(workspace="team-a", storage=storage, results=LocalJobResults(root=tmp_path / "results"))
    step_config = EvaluateStepConfig(
        request=EvaluateRequest(job="anon-run-1", config=EvaluateConfig(compute_detection_validity=True)),
        source_job_id=_RUN_JOB_ID,
        source_request=source_request,
        model_configs_yaml=_MODEL_CONFIGS_YAML,
        dd_model_providers=[],
    )
    loggers = {name: logging.getLogger(name) for name in ("anonymizer", "data_designer", "nemo_anonymizer_plugin")}
    logger_state = {name: (list(lg.handlers), lg.level, lg.propagate) for name, lg in loggers.items()}

    try:
        captured["exit_code"] = evaluate_task_module.evaluate_step_config(
            step_config, ctx=ctx, client=Mock(spec=NemoClient)
        )
    finally:
        for name, (handlers, level, propagate) in logger_state.items():
            loggers[name].handlers = handlers
            loggers[name].setLevel(level)
            loggers[name].propagate = propagate
    return captured


def test_evaluate_step_config_judges_saved_run_and_persists_null_scores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _evaluate_saved_run(tmp_path, monkeypatch, _run_request(AnonymizerConfig(replace=Substitute())))

    assert captured["exit_code"] == 0
    jobs_client = cast(Mock, captured["jobs_client"])
    jobs_client.download_job_result.assert_called_once_with(workspace="team-a", job="anon-run-1", name="artifacts")
    model_configs = yaml.safe_load(cast(str, captured["model_configs"]))
    assert model_configs["selected_models"]["detection"]["entity_detector"] == GLINER_MODEL_ALIAS
    assert captured["config"] == EvaluateConfig(compute_detection_validity=True)
    source = captured["output"]
    assert isinstance(source, AnonymizerResult)
    assert isinstance(source.replace_method, Substitute)
    assert source.rewrite_config is None
    assert source.resolved_text_column == "bio"
    assert source.data_summary == "Short biographies"
    assert source.trace_dataframe["final_entities"].iloc[0] == [{"value": "Alice", "label": "first_name"}]
    assert source.trace_dataframe["final_entities"].iloc[1] is None
    assert source.dataframe["bio_replaced"].iloc[1] is None

    saved = AnonymizerJobResults(tmp_path / "results" / "artifacts")
    dataset = saved.load_dataset()
    assert dataset[COL_ENTITY_COVERAGE].iloc[0] == 0.5
    assert dataset[COL_DETECTION_VALID].iloc[0] is True
    assert dataset[COL_TYPE_FIDELITY_VALID].iloc[0] is False
    for column in (COL_ENTITY_COVERAGE, COL_DETECTION_VALID, COL_TYPE_FIDELITY_VALID, COL_JUDGE_EVALUATION):
        assert pd.isna(dataset[column].iloc[1]), column
    assert saved.load_failed_records() == [
        {"record_id": "0", "step": "detection", "reason": "parse error"},
        {"record_id": "1", "step": "entity_coverage_judge", "reason": "timeout"},
    ]
    assert saved.load_trace().attrs["original_text_column"] == "bio"


def test_evaluate_step_config_passes_custom_regex_and_excluded_labels_to_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AnonymizerConfig(
        replace=Redact(),
        detect=Detect(
            regex_rules=[RegexRule(label="employee_id", pattern=r"EMP-\d{6}")],
            excluded_entity_labels=["first_name"],
        ),
    )

    captured = _evaluate_saved_run(tmp_path, monkeypatch, _run_request(config))

    source = cast(AnonymizerResult, captured["output"])
    assert source.entity_labels is None
    assert source.effective_entity_labels is not None
    assert "employee_id" in source.effective_entity_labels
    assert "first_name" not in source.effective_entity_labels


def test_evaluate_step_config_refuses_run_job_replaced_after_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _evaluate_saved_run(
        tmp_path,
        monkeypatch,
        _run_request(AnonymizerConfig(replace=Substitute())),
        current_run_job_id="job-run-2",
    )

    assert captured["exit_code"] == 1
    cast(Mock, captured["jobs_client"]).download_job_result.assert_not_called()
    assert "output" not in captured


def test_evaluate_step_config_keeps_caller_supplied_entity_detector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_models = _selections()
    selected_models.detection = {"entity_detector": "judge"}
    source_request = _run_request(AnonymizerConfig(replace=Redact()), selected_models=selected_models)

    captured = _evaluate_saved_run(tmp_path, monkeypatch, source_request)

    assert captured["exit_code"] == 0
    assert captured["model_configs"] == _MODEL_CONFIGS_YAML


def test_service_mounts_evaluate_job_with_its_own_source() -> None:
    specs = AnonymizerService().get_routers()
    paths = {route.path for spec in specs for route in spec.router.routes if hasattr(route, "path")}

    assert {"/jobs/run", "/jobs/evaluate", "/jobs/evaluate/{name}"} <= paths
    assert EVALUATE_JOB_SOURCE != "nemo-anonymizer-plugin"


def test_sdk_evaluate_uses_evaluate_job_collection_path() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={"id": "platform-job-eval", "name": "anon-eval-1", "status": "completed"})

    platform = NemoClient(
        base_url="https://platform.test",
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    resource = AnonymizerResource(platform)

    resource.evaluate(EvaluateRequest(job="anon-run-1"))
    resource.get_job_resource("anon-eval-1", collection="evaluate").get_job_status()

    assert calls == [
        ("POST", "https://platform.test/apis/anonymizer/v2/workspaces/default/jobs/evaluate"),
        ("GET", "https://platform.test/apis/anonymizer/v2/workspaces/default/jobs/evaluate/anon-eval-1"),
        ("GET", "https://platform.test/apis/anonymizer/v2/workspaces/default/jobs/evaluate/platform-job-eval/status"),
    ]
