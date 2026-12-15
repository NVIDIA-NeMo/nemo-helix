# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local backend implementation for completed-result evaluator execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from logging import getLogger
from pathlib import Path
from typing import Any

from nhx_evals_sdk.dataset_schemas.common import _MISSING, get_value_at_path
from nhx_evals_sdk.dataset_schemas.compatibility import apply_column_mapping_to_row
from nhx_evals_sdk.datasets.loader import prepare_dataset_rows
from nhx_evals_sdk.execution import benchmark_execution
from nhx_evals_sdk.execution.backends.base import BackendParams
from nhx_evals_sdk.execution.benchmark_execution import evaluate_benchmark as sdk_evaluate_benchmark
from nhx_evals_sdk.execution.metric_execution import (
    _merge_online_hooks,
    evaluate_metric,
    resolve_target_structured_output_mode,
)
from nhx_evals_sdk.execution.utils import prepare_metric_for_execution, unique_metric_keys
from nhx_evals_sdk.inference import PostprocessResponse, PreprocessRequest
from nhx_evals_sdk.metrics.protocol import Metric
from nhx_evals_sdk.resolver_protocols import SecretResolver
from nhx_evals_sdk.resolvers import LocalModelResolver, LocalSecretResolver
from nhx_evals_sdk.session import begin_evaluation_session
from nhx_evals_sdk.values import DatasetInput, FieldMapping, Model
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult, namespace_result
from nhx_evals_sdk.values.results import AggregateFieldName, EvaluationResult
from nhx_evals_sdk.values.retrieval import Retrieval
from nhx_evals_sdk.values.targets import EvalTarget

log = getLogger(__name__)

RowHeaders = Callable[[Sequence[Mapping[str, Any]]], Sequence[Mapping[str, str]] | None]
"""Builds each row's extra agent request headers from all dataset rows, in order; ``None`` sends none.

An exception it raises fails the run before any row is evaluated.
"""


def _row_headers(factory: RowHeaders | None, rows: list[dict[str, Any]]) -> list[dict[str, str]] | None:
    """Run ``factory`` over the rows; headers that don't cover every row are not sent."""
    if factory is None:
        return None
    built = factory(rows)
    if built is None:
        return None
    headers = [dict(row) for row in built]
    if len(headers) != len(rows):
        log.warning("Per-row request headers cover %d of %d rows; sending none.", len(headers), len(rows))
        return None
    return headers


def _prepare_rows(
    dataset: DatasetInput | str | Path,
    params: BackendParams,
    field_mapping: FieldMapping | None,
) -> list[dict[str, Any]]:
    """Load dataset rows, apply sampling limits, and project mapped fields."""
    rows = prepare_dataset_rows(
        dataset,
        None,
        params.limit_samples,
    )
    if field_mapping is None:
        return rows
    mapped = [apply_column_mapping_to_row(row, field_mapping) for row in rows]
    # Reported per mapping entry so the message carries the path, not just the canonical name: the
    # two are easy to confuse when a dataset column shares that name. Checked against the raw rows
    # because a resolved mapping and an unresolved one are indistinguishable after mapping.
    for name, path in field_mapping.mapping().items():
        misses = [index for index, row in enumerate(rows) if get_value_at_path(row, path) is _MISSING]
        if not misses:
            continue
        log.warning(
            "field_mapping %r -> %r resolved nothing on %d of %d rows (first at index %d); those rows leave %r unset.",
            name,
            path,
            len(misses),
            len(rows),
            misses[0],
            name,
        )
    return mapped


class LocalBackend:
    """Local backend that executes metrics in-process."""

    def __init__(self) -> None:
        """Create a local backend with local resolver defaults.

        ``secret_resolver`` is annotated as the protocol rather than the concrete default because
        it is meant to be swapped: the default reads ``os.environ``, which suits a job container
        and not a request handler. It is only ever passed on as a ``SecretResolver``.
        """
        self.secret_resolver: SecretResolver = LocalSecretResolver()
        self.model_resolver = LocalModelResolver()
        self.row_headers: RowHeaders | None = None

    async def _evaluate_one(
        self,
        *,
        metric: Metric,
        metric_key: str,
        params: BackendParams,
        target: EvalTarget,
        prompt_template: str | dict[str, Any] | None,
        aggregate_fields: tuple[AggregateFieldName, ...] | None,
        preprocess_hooks: tuple[PreprocessRequest, ...] | None,
        postprocess_hooks: tuple[PostprocessResponse, ...] | None,
        rows: list[dict[str, Any]],
    ) -> EvaluationResult:
        """Prepare one metric and execute it through the local runtime.

        Args:
            metric: Metric to execute.
            metric_key: Public metric key used to namespace the result.
            params: Validated run configuration for the selected target mode.
            target: Optional model or agent used to generate candidate responses before scoring.
            prompt_template: Optional prompt template for online target generation.
            aggregate_fields: Optional aggregate score fields to keep in the returned result.
            preprocess_hooks: Optional request preprocess hooks for online execution.
            postprocess_hooks: Optional response postprocess hooks for online execution.
            rows: Precomputed dataset rows shared across metrics in the request.

        Returns:
            A namespaced single-metric evaluation result.
        """
        # Preparation runs each metric's preflight, so it belongs inside the session.
        async with begin_evaluation_session(params):
            return await self._evaluate_one_in_session(
                metric=metric,
                metric_key=metric_key,
                params=params,
                target=target,
                prompt_template=prompt_template,
                aggregate_fields=aggregate_fields,
                preprocess_hooks=preprocess_hooks,
                postprocess_hooks=postprocess_hooks,
                rows=rows,
            )

    async def _evaluate_one_in_session(
        self,
        *,
        metric: Metric,
        metric_key: str,
        params: BackendParams,
        target: EvalTarget,
        prompt_template: str | dict[str, Any] | None,
        aggregate_fields: tuple[AggregateFieldName, ...] | None,
        preprocess_hooks: tuple[PreprocessRequest, ...] | None,
        postprocess_hooks: tuple[PostprocessResponse, ...] | None,
        rows: list[dict[str, Any]],
    ) -> EvaluationResult:
        prepared_metric = await prepare_metric_for_execution(
            metric,
            params=params,
            model_resolver=self.model_resolver,
            secret_resolver=self.secret_resolver,
        )

        result = await evaluate_metric(
            metric=prepared_metric,
            target=target,
            rows=rows,
            prompt_template=prompt_template,
            params=params,
            preprocess_hooks=preprocess_hooks,
            postprocess_hooks=postprocess_hooks,
        )

        return namespace_result(metric_key, result, aggregate_fields)

    async def evaluate_dataset(
        self,
        *,
        metrics: Sequence[Metric],
        dataset: DatasetInput | str | Path,
        params: BackendParams,
        target: EvalTarget = None,
        field_mapping: FieldMapping | None = None,
        prompt_template: str | dict[str, Any] | None = None,
        aggregate_fields: tuple[AggregateFieldName, ...] | None = None,
        preprocess_hooks: tuple[PreprocessRequest, ...] | None = None,
        postprocess_hooks: tuple[PostprocessResponse, ...] | None = None,
    ) -> BenchmarkEvaluationResult:
        """Execute multiple metrics locally using the shared streaming pipeline.

        Delegates to :func:`sdk_evaluate_benchmark` so that each dataset row runs
        target inference exactly once, regardless of metric count.

        Args:
            metrics: Metrics to prepare and execute together.
            dataset: Inline dataset rows, a dataset file, or a dataset directory/glob path.
            params: Validated run configuration for the selected target mode.
            target: Optional model or agent used to generate candidate responses before scoring.
            field_mapping: Optional mapping from canonical evaluator fields to dataset columns.
            prompt_template: Optional prompt template for online target generation.
            aggregate_fields: Optional aggregate score fields to keep in the returned result.
            preprocess_hooks: Optional request preprocess hooks for online execution.
            postprocess_hooks: Optional response postprocess hooks for online execution.

        Returns:
            A completed multi-metric result.
        """
        rows = _prepare_rows(dataset, params, field_mapping)
        metric_keys = unique_metric_keys(metrics)
        # Preparation runs each metric's preflight, so it belongs inside the session.
        async with begin_evaluation_session(params):
            return await self._evaluate_dataset_in_session(
                metrics=metrics,
                metric_keys=metric_keys,
                rows=rows,
                params=params,
                target=target,
                prompt_template=prompt_template,
                aggregate_fields=aggregate_fields,
                preprocess_hooks=preprocess_hooks,
                postprocess_hooks=postprocess_hooks,
                row_headers=_row_headers(self.row_headers, rows),
            )

    async def _evaluate_dataset_in_session(
        self,
        *,
        metrics: Sequence[Metric],
        metric_keys: Sequence[str],
        rows: list[dict[str, Any]],
        params: BackendParams,
        target: EvalTarget,
        prompt_template: str | dict[str, Any] | None,
        aggregate_fields: tuple[AggregateFieldName, ...] | None,
        preprocess_hooks: Sequence[PreprocessRequest] | None,
        postprocess_hooks: Sequence[PostprocessResponse] | None,
        row_headers: list[dict[str, str]] | None = None,
    ) -> BenchmarkEvaluationResult:
        prepared_metrics = [
            await prepare_metric_for_execution(
                metric,
                params=params,
                model_resolver=self.model_resolver,
                secret_resolver=self.secret_resolver,
            )
            for metric in metrics
        ]
        metrics_built: list[tuple[str, Metric]] = list(zip(metric_keys, prepared_metrics, strict=True))
        if target is not None and not isinstance(target, Retrieval):
            merged_preprocess_hooks, merged_postprocess_hooks = _merge_online_hooks(
                params=params,
                target=target,
                preprocess_hooks=preprocess_hooks,
                postprocess_hooks=postprocess_hooks,
            )
        else:
            merged_preprocess_hooks = tuple(preprocess_hooks or ())
            merged_postprocess_hooks = tuple(postprocess_hooks or ())
        # This path builds target hooks itself and bypasses evaluate_metric, so it resolves here.
        if isinstance(target, Model):
            await resolve_target_structured_output_mode(
                preprocess_hooks=merged_preprocess_hooks,
                model=target,
                # Attribute lookup, not a bound import: the probe must use the same transport
                # evaluate_benchmark defaults to, including when that binding is swapped.
                inference_fn=benchmark_execution.make_inference_request,
                params=params,
            )
        return await sdk_evaluate_benchmark(
            metrics=metrics_built,
            rows=rows,
            target=target,
            params=params,
            prompt_template=prompt_template,
            preprocess_hooks=merged_preprocess_hooks,
            postprocess_hooks=merged_postprocess_hooks,
            aggregate_fields=aggregate_fields,
            logger=log,
            row_headers=row_headers,
        )
