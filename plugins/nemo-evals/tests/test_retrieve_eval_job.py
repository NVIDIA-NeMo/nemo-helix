# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.retrieve_eval import (
    EVAL_RESULTS_FILE_NAME,
    EVAL_RESULTS_RESULT_NAME,
    RetrievalInputSpec,
    RetrieveEvalInputSpec,
    RetrieveEvalJob,
    RetrieveEvalSpec,
)
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.evals.types import RetrieveEvalJob as ClientRetrieveEvalJob
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nemo_helix_plugin.jobs.api_factory import CPUExecutionProviderSpec
from nemo_helix_plugin.jobs.constants import PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nhx_evals_sdk.metrics.retrieval import RetrievalNDCGMetric, RetrievalRecallMetric
from nhx_evals_sdk.retrieval.beir import BeirDataset
from nhx_evals_sdk.retrieval.nim_ranking import NimRankingError
from nhx_evals_sdk.values.models import Model, ModelRef, RankingInference
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.results import AggregatedMetricResult, AggregateRangeScore
from nhx_evals_sdk.values.retrieval import Retrieval
from pydantic import ValidationError
from pytest_mock import MockerFixture


def _beir_dataset(mocker: MockerFixture, *, dropped_qrel_rows: int = 0) -> BeirDataset:
    dataset = mocker.Mock(spec=BeirDataset)
    dataset.dropped_qrel_rows = dropped_qrel_rows
    return dataset


def _context(tmp_path: Path) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "ephemeral", persistent=tmp_path / "persistent")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(
        workspace="default",
        storage=storage,
        results=LocalJobResults(root=storage.persistent / "results"),
    )


def _spec() -> RetrieveEvalSpec:
    return RetrieveEvalSpec(
        dataset=FilesetRef("default/retrieval-data"),
        target=Retrieval(embeddings=Model(url="https://igw.example.test/v1/chat/completions", name="embed")),
        k=[1, 10],
    )


def test_typed_retrieve_eval_job_matches_canonical_server_payload() -> None:
    retrieval = Retrieval(
        embeddings=Model(
            url="https://igw.example.test/v1",
            name="embedder",
            served_model_name="provider/embedder",
        ),
        reranker=Model(
            url="https://igw.example.test/v1",
            name="reranker",
            served_model_name="provider/reranker",
            inference=RankingInference(contract="hosted-rerank-v1", path="rerank"),
        ),
        embedding_in_flight=3,
        query_prefix="",
        passage_prefix="document: ",
    )
    spec = RetrieveEvalSpec(dataset=FilesetRef("default/beir"), target=retrieval, baseline=retrieval)
    payload = spec.model_dump(mode="json")

    job = ClientRetrieveEvalJob.model_validate({"name": "retrieval", "spec": payload})

    assert job.spec.model_dump(mode="json") == payload


def _async_platform() -> AsyncNemoClient:
    return AsyncNemoClient(base_url="http://platform.test", workspace="default")


def _result(*, ndcg: float = 0.75, recall: float = 1.0) -> BenchmarkEvaluationResult:
    return BenchmarkEvaluationResult(
        row_scores=[],
        aggregate_scores=AggregatedMetricResult(
            scores=[
                AggregateRangeScore(
                    name="retrieval-ndcg.ndcg_cut_10",
                    count=2,
                    nan_count=0,
                    mean=ndcg,
                ),
                AggregateRangeScore(
                    name="retrieval-recall.recall_10",
                    count=2,
                    nan_count=0,
                    mean=recall,
                ),
                AggregateRangeScore(
                    name="retrieval-precision.P_10",
                    count=2,
                    nan_count=0,
                    mean=0.1,
                ),
                AggregateRangeScore(
                    name="retrieval-map.map_cut_10",
                    count=2,
                    nan_count=0,
                    mean=0.7,
                ),
            ]
        ),
        per_metric={},
    )


@pytest.mark.parametrize("k", [[], [0], [1, 1]])
def test_input_spec_rejects_invalid_cutoffs(k: list[int]) -> None:
    with pytest.raises(ValidationError):
        RetrieveEvalInputSpec(dataset=FilesetRef("default/data"), target=_spec().target.embeddings, k=k)


async def test_to_spec_forwards_retrieval_pipeline_fields() -> None:
    submit = RetrieveEvalInputSpec(
        dataset=FilesetRef("default/data"),
        target=RetrievalInputSpec(
            embeddings=_spec().target.embeddings,
            first_stage_k=50,
            truncate_long_documents=None,
            batch_size=16,
            embedding_in_flight=3,
            embedding_dimensions=1024,
            query_prefix="query:",
            passage_prefix="passage:",
        ),
    )

    canonical = await RetrieveEvalJob.to_spec(
        submit,
        workspace="default",
        entity_client=object(),
        async_sdk=_async_platform(),
        is_local=True,
    )

    assert isinstance(canonical, RetrieveEvalSpec)
    assert canonical.target.first_stage_k == 50
    assert canonical.target.truncate_long_documents is None
    assert canonical.target.batch_size == 16
    assert canonical.target.embedding_in_flight == 3
    assert canonical.target.embedding_dimensions == 1024
    assert canonical.target.query_prefix == "query:"
    assert canonical.target.passage_prefix == "passage:"


async def test_to_spec_preflights_and_stamps_reranker_model_ref(mocker: MockerFixture) -> None:
    resolved = Model(
        url="https://igw.example.test/model/reranker/-/v1",
        name="reranker",
        served_model_name="publisher/reranker",
    )
    stamped = resolved.model_copy(update={"inference": RankingInference(contract="hosted-rerank-v1", path="/rerank")})
    resolve = mocker.patch(
        "nemo_evals.jobs.retrieve_eval.HelixMetricModelResolver.resolve_model",
        new=mocker.AsyncMock(return_value=resolved),
    )
    mocker.patch("nemo_evals.jobs.retrieve_eval.client_from_platform")
    ranker = mocker.patch("nemo_evals.jobs.retrieve_eval.NimRankingClient")
    ranker.return_value.preflight = mocker.AsyncMock(return_value=stamped)
    submit = RetrieveEvalInputSpec(
        dataset=FilesetRef("default/data"),
        target=RetrievalInputSpec(
            embeddings=_spec().target.embeddings,
            reranker=ModelRef("default/reranker"),
        ),
    )

    canonical = await RetrieveEvalJob.to_spec(
        submit,
        workspace="default",
        entity_client=object(),
        async_sdk=_async_platform(),
        is_local=False,
    )

    resolve.assert_awaited_once()
    ranker.return_value.preflight.assert_awaited_once()
    assert isinstance(canonical, RetrieveEvalSpec)
    assert canonical.target.reranker == stamped


async def test_to_spec_rejects_incompatible_reranker_model_ref(mocker: MockerFixture) -> None:
    resolved = Model(url="https://igw.example.test/v1", name="reranker")
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.HelixMetricModelResolver.resolve_model",
        new=mocker.AsyncMock(return_value=resolved),
    )
    mocker.patch("nemo_evals.jobs.retrieve_eval.client_from_platform")
    ranker = mocker.patch("nemo_evals.jobs.retrieve_eval.NimRankingClient")
    ranker.return_value.preflight = mocker.AsyncMock(side_effect=NimRankingError("no compatible ranking contract"))
    submit = RetrieveEvalInputSpec(
        dataset=FilesetRef("default/data"),
        target=RetrievalInputSpec(
            embeddings=_spec().target.embeddings,
            reranker=ModelRef("default/reranker"),
        ),
    )

    with pytest.raises(ValueError, match="Reranker ModelRef 'default/reranker'.*no compatible"):
        await RetrieveEvalJob.to_spec(
            submit,
            workspace="default",
            entity_client=object(),
            async_sdk=_async_platform(),
            is_local=False,
        )


def test_truncation_json_schema_marks_null_as_allowed() -> None:
    schema = RetrievalInputSpec.model_json_schema()["properties"]["truncate_long_documents"]
    assert schema.get("nullable") is True
    assert schema.get("enum") == ["end", "start"] or any(
        member.get("enum") == ["end", "start"] for member in schema.get("anyOf", []) if isinstance(member, dict)
    )


async def test_compile_builds_cpu_retrieve_eval_task() -> None:
    job = await RetrieveEvalJob.compile(
        workspace="default",
        spec=_spec(),
        entity_client=object(),
        job_name=None,
        async_sdk=_async_platform(),
    )

    step = job.steps[0]
    assert step.name == "retrieve-eval"
    assert isinstance(step.executor, CPUExecutionProviderSpec)
    assert step.executor.container.command == ["nemo_evals.tasks.retrieve_eval"]
    environment = step.environment
    assert environment is not None
    assert any(variable.name == PERSISTENT_JOB_STORAGE_PATH_ENVVAR for variable in environment)


def test_run_validates_fileset_and_persists_nemotron_keys(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    downloaded = tmp_path / "downloaded"
    download = mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=downloaded,
    )
    dataset = _beir_dataset(mocker)
    load = mocker.patch("nemo_evals.jobs.retrieve_eval.load_beir_dataset", return_value=dataset)
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(return_value=_result())
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    sdk = mocker.Mock(spec=NemoClient)

    output = RetrieveEvalJob().run(_spec().model_dump(mode="json"), ctx=ctx, client=sdk)

    download.assert_called_once()
    load.assert_called_once_with(downloaded)
    assert evaluator.run.await_count == 1
    assert evaluator.run.call_args.kwargs["dataset"] is dataset
    assert isinstance(evaluator.run.call_args.kwargs["target"], Retrieval)
    assert output["eval_results"] == {
        "ndcg_cut_10": 0.75,
        "recall_10": 1.0,
        "P_10": 0.1,
        "map_cut_10": 0.7,
        "dropped_qrel_rows": 0,
    }
    assert json.loads((ctx.storage.persistent / EVAL_RESULTS_FILE_NAME).read_text()) == output["eval_results"]
    assert (ctx.storage.persistent / "results" / EVAL_RESULTS_RESULT_NAME).exists()


def test_run_reports_relative_baseline_scores(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.load_beir_dataset",
        return_value=_beir_dataset(mocker),
    )
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(
        side_effect=[
            _result(ndcg=0.75, recall=0.9),
            _result(ndcg=0.5, recall=0.75),
        ]
    )
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    spec = _spec().model_copy(
        update={"baseline": Retrieval(embeddings=Model(url="https://igw.example.test/v1", name="baseline"))}
    )

    output = RetrieveEvalJob().run(
        spec.model_dump(mode="json"),
        ctx=ctx,
        client=mocker.Mock(spec=NemoClient),
    )

    assert evaluator.run.await_count == 2
    assert output["relative"] == pytest.approx({"ndcg_cut_10": 0.5, "recall_10": 0.2})


def test_run_scores_baseline_concurrently(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.load_beir_dataset",
        return_value=_beir_dataset(mocker),
    )
    in_flight = 0
    max_in_flight = 0

    async def _run(**kwargs: object) -> BenchmarkEvaluationResult:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        target = kwargs["target"]
        assert isinstance(target, Retrieval)
        if target.embeddings.name == "embed":
            return _result(ndcg=0.75, recall=0.9)
        return _result(ndcg=0.5, recall=0.75)

    evaluator = mocker.Mock()
    evaluator.run = _run
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    spec = _spec().model_copy(
        update={"baseline": Retrieval(embeddings=Model(url="https://igw.example.test/v1", name="baseline"))}
    )

    RetrieveEvalJob().run(spec.model_dump(mode="json"), ctx=ctx, client=mocker.Mock(spec=NemoClient))

    assert max_in_flight == 2


def test_run_includes_cutoff_10_when_baseline_omits_it(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.load_beir_dataset",
        return_value=_beir_dataset(mocker),
    )
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(
        side_effect=[
            _result(ndcg=0.75, recall=0.9),
            _result(ndcg=0.5, recall=0.75),
        ]
    )
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    spec = _spec().model_copy(
        update={
            "k": [1],
            "baseline": Retrieval(embeddings=Model(url="https://igw.example.test/v1", name="baseline")),
        }
    )

    output = RetrieveEvalJob().run(
        spec.model_dump(mode="json"),
        ctx=ctx,
        client=mocker.Mock(spec=NemoClient),
    )

    metrics = evaluator.run.call_args_list[0].kwargs["metrics"]
    ndcg = next(metric for metric in metrics if isinstance(metric, RetrievalNDCGMetric))
    recall = next(metric for metric in metrics if isinstance(metric, RetrievalRecallMetric))
    assert 10 in ndcg.k
    assert 10 in recall.k
    assert output["relative"] == pytest.approx({"ndcg_cut_10": 0.5, "recall_10": 0.2})


def test_run_records_started_at_before_evaluation(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.load_beir_dataset",
        return_value=_beir_dataset(mocker),
    )
    started = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    mocker.patch("nemo_evals.jobs.retrieve_eval.datetime", wraps=datetime).now.return_value = started
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(return_value=_result())
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)

    RetrieveEvalJob().run(_spec().model_dump(mode="json"), ctx=ctx, client=mocker.Mock(spec=NemoClient))

    metadata = json.loads((ctx.storage.persistent / "artifacts" / "run-metadata.json").read_text())
    assert metadata["started_at"] == started.isoformat()
    evaluator.run.assert_awaited_once()


def test_run_passes_the_declared_typed_client_for_fileset_refs(tmp_path: Path, mocker: MockerFixture) -> None:
    """The sync job entrypoint uses the typed client declared by the job."""
    download = mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch("nemo_evals.jobs.retrieve_eval.load_beir_dataset", return_value=_beir_dataset(mocker))
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(return_value=_result())
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    client = NemoClient(base_url="http://platform.test", workspace="dev", http_client=httpx.Client())
    ctx = _context(tmp_path)

    output = RetrieveEvalJob().run(
        _spec().model_dump(mode="json"),
        ctx=ctx,
        client=client,
    )

    assert download.call_args.kwargs["client"] is client
    assert output["eval_results"]["ndcg_cut_10"] == 0.75
    assert output["eval_results"]["dropped_qrel_rows"] == 0


def test_run_includes_dropped_qrel_rows_in_eval_results(tmp_path: Path, mocker: MockerFixture) -> None:
    ctx = _context(tmp_path)
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.download_dataset_sync",
        return_value=tmp_path / "downloaded",
    )
    mocker.patch(
        "nemo_evals.jobs.retrieve_eval.load_beir_dataset",
        return_value=_beir_dataset(mocker, dropped_qrel_rows=1),
    )
    evaluator = mocker.Mock()
    evaluator.run = mocker.AsyncMock(return_value=_result())
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)

    output = RetrieveEvalJob().run(_spec().model_dump(mode="json"), ctx=ctx, client=mocker.Mock(spec=NemoClient))

    assert output["eval_results"]["dropped_qrel_rows"] == 1
    assert json.loads((ctx.storage.persistent / EVAL_RESULTS_FILE_NAME).read_text())["dropped_qrel_rows"] == 1
