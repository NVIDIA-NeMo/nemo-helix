# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymizer task — runs inside the nhx-tasks container."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
from anonymizer.engine.constants import COL_REPLACEMENT_APPLICATION
from anonymizer.interface.anonymizer import Anonymizer
from anonymizer.interface.results import AnonymizerResult
from data_designer.config.models import ModelProvider as DDModelProvider
from data_designer_nemo.model_provider import (
    get_nhx_provider,
    parse_provider_reference,
)
from data_designer_nemo.token_usage import capture_data_designer_token_usage
from nemo_anonymizer_plugin.app.gliner_anonymizer import build_gliner_anonymizer
from nemo_anonymizer_plugin.app.gliner_detector import (
    caller_supplied_entity_detector,
    ensure_gliner_weights,
    gliner_caches_under,
    stop_gliner_runtime,
)
from nemo_anonymizer_plugin.app.input import prepare_anonymizer_input
from nemo_anonymizer_plugin.app.task_config import AnonymizerStepConfig
from nemo_anonymizer_plugin.app.upstream_logging import preserve_root_logging
from nemo_anonymizer_plugin.sdk.job_results import JSON_COLUMNS_METADATA_KEY
from nemo_helix_plugin.client.adapter import client_from_platform
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client_provider import get_task_nemo_client
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import HelixJobResults, job_storage_context_from_env
from nemo_helix_plugin.job_usage import HelixJobUsageReporter
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import (
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
)
from nemo_helix_plugin.models.client import ModelsClient

logger = logging.getLogger(__name__)

ARTIFACTS_RESULT_NAME = "artifacts"
_TASK_LOG_HANDLER_MARKER = "_nemo_anonymizer_task_handler"


def run(sdk: NemoClient | None = None) -> int:
    try:
        service_sdk = sdk or get_task_nemo_client("anonymizer")
        return run_step_config(_load_step_config(), ctx=_get_ctx(service_sdk), sdk=service_sdk)
    except Exception:
        logger.exception("Anonymizer task failed")
        return 1


def run_step_config(
    step_config: AnonymizerStepConfig,
    *,
    ctx: JobContext,
    sdk: NemoClient | None = None,
) -> int:
    try:
        return _run_with_step_config(sdk, step_config, ctx=ctx)
    except Exception:
        logger.exception("Anonymizer task failed")
        return 1


def _run_with_step_config(
    service_sdk: NemoClient | None,
    step_config: AnonymizerStepConfig,
    *,
    ctx: JobContext,
) -> int:
    _configure_logging()
    if service_sdk is None:
        raise RuntimeError("Remote anonymizer task requires a NeMo Helix SDK.")

    storage_path = ctx.storage.persistent
    workspace = ctx.workspace

    request = step_config.request
    if not step_config.model_configs_yaml:
        raise RuntimeError("Remote anonymizer task requires resolved model_configs.")
    dd_providers = resolve_provider_endpoints(service_sdk, step_config.dd_model_providers, workspace)
    prepared_input = prepare_anonymizer_input(
        request.data,
        sdk=service_sdk,
        workspace=workspace,
        allow_local_paths=False,
    )

    def _log_download_start() -> None:
        logger.info("Downloading PII detector model (~1.7G, first run only); subsequent runs load from cache")

    use_in_process_detector = not caller_supplied_entity_detector(request.selected_models)
    try:
        with gliner_caches_under(ctx.storage.ephemeral / "model-cache"):
            if use_in_process_detector:
                ensure_gliner_weights(service_sdk, on_download_start=_log_download_start)
            with preserve_root_logging():
                if use_in_process_detector:
                    anonymizer = build_gliner_anonymizer(
                        model_configs_yaml=step_config.model_configs_yaml,
                        dd_providers=dd_providers,
                        artifact_path=storage_path / "anonymizer-artifacts",
                    )
                else:
                    anonymizer = Anonymizer(
                        model_configs=step_config.model_configs_yaml,
                        model_providers=dd_providers,
                        artifact_path=storage_path / "anonymizer-artifacts",
                    )
            logger.info("Running anonymizer pipeline")
            with capture_data_designer_token_usage(ctx.usage):
                result = anonymizer.run(config=request.config, data=prepared_input.input)
    finally:
        prepared_input.cleanup()
        if use_in_process_detector:
            stop_gliner_runtime()

    artifacts_dir = storage_path / "artifacts"
    write_result_artifacts(
        result,
        artifacts_dir,
        original_text_column=_get_original_text_column(result.trace_dataframe, request.data.text_column),
    )
    ctx.results.save(ARTIFACTS_RESULT_NAME, artifacts_dir)

    logger.info(
        "Anonymizer task complete (records=%d, failures=%d)",
        len(result.dataframe),
        len(result.failed_records or []),
    )
    return 0


def write_result_artifacts(
    result: AnonymizerResult,
    artifacts_dir: Path,
    *,
    original_text_column: str,
) -> None:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    dataset, dataset_json_columns = _encode_fieldless_structs(result.dataframe)
    dataset.to_parquet(artifacts_dir / "dataset.parquet", index=False)
    trace, trace_json_columns = _encode_fieldless_structs(_encode_skipped_span_label_counts(result.trace_dataframe))
    trace.to_parquet(artifacts_dir / "trace.parquet", index=False)
    metadata: dict[str, object] = {"original_text_column": original_text_column}
    if dataset_json_columns or trace_json_columns:
        metadata[JSON_COLUMNS_METADATA_KEY] = {"dataset": dataset_json_columns, "trace": trace_json_columns}
    with open(artifacts_dir / "metadata.json", "w", encoding="utf-8") as f:
        json.dump(metadata, f)
    if result.failed_records:
        with open(artifacts_dir / "failed_records.json", "w", encoding="utf-8") as f:
            json.dump(
                [
                    {
                        "record_id": getattr(r, "record_id", None),
                        "step": getattr(r, "step", None),
                        "reason": getattr(r, "reason", None),
                    }
                    for r in result.failed_records
                ],
                f,
                indent=2,
            )


def resolve_provider_endpoints(
    sdk: NemoClient,
    dd_model_providers: list[dict[str, Any]],
    workspace: str,
) -> list[DDModelProvider] | None:
    """Re-resolve provider endpoints in the task environment.

    The ``ModelProvider.endpoint`` URL captured at API time may resolve to a
    different in-cluster URL inside the task pod (matches what DD does).
    """
    if not dd_model_providers:
        return None
    models = client_from_platform(sdk, ModelsClient)
    refreshed: list[DDModelProvider] = []
    for raw in dd_model_providers:
        provider = DDModelProvider.model_validate(raw)
        provider_workspace, provider_name = parse_provider_reference(provider.name, workspace)
        nhx_provider = get_nhx_provider(sdk, provider_workspace, provider_name)
        provider.endpoint = models.get_provider_route_openai_url(nhx_provider)
        refreshed.append(provider)
    return refreshed


def _configure_logging() -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for module in ("anonymizer", "data_designer", "nemo_anonymizer_plugin"):
        module_logger = logging.getLogger(module)
        handler = _get_task_log_handler(module_logger)
        if handler is None:
            handler = logging.StreamHandler()
            setattr(handler, _TASK_LOG_HANDLER_MARKER, True)
            module_logger.addHandler(handler)
        handler.setFormatter(formatter)
        module_logger.setLevel(logging.INFO)
        module_logger.propagate = False


def _get_task_log_handler(module_logger: logging.Logger) -> logging.Handler | None:
    for handler in module_logger.handlers:
        if getattr(handler, _TASK_LOG_HANDLER_MARKER, False):
            return handler
    return None


def _encode_skipped_span_label_counts(trace_dataframe: pd.DataFrame) -> pd.DataFrame:
    """JSON-encode the nested ``skipped_span_label_counts`` mapping for Parquet.

    ``ReplacementApplication`` carries ``skipped_span_label_counts`` as a nested dict.
    When no spans were skipped it is ``{}`` on every row, and Arrow infers a struct
    with no child fields, which Parquet cannot write ("Cannot write struct type ...
    with no child field"). Encoding to a JSON string yields the same Arrow type
    regardless of content.

    This mirrors the encoding the upstream library applies in
    ``anonymizer.engine.rewrite.rewrite_generation._prepare_rewrite_tagged_text``.
    Upstream exposes the decode half as a reusable function but keeps the encode half
    inline in a private row function, so the one ``json.dumps`` line is duplicated
    here. ``AnonymizerJobResults.load_trace`` undoes it with upstream's
    ``restore_empty_skipped_span_label_counts``; keep the two sides in step.
    """
    if COL_REPLACEMENT_APPLICATION not in trace_dataframe.columns:
        return trace_dataframe

    def _encode(value: object) -> object:
        if not isinstance(value, dict):
            return value
        counts = value.get("skipped_span_label_counts")
        if isinstance(counts, str):
            return value
        return {**value, "skipped_span_label_counts": json.dumps(counts, sort_keys=True)}

    encoded = trace_dataframe.copy(deep=False)
    encoded[COL_REPLACEMENT_APPLICATION] = trace_dataframe[COL_REPLACEMENT_APPLICATION].map(_encode)
    return encoded


def _encode_fieldless_structs(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """JSON-encode object columns whose inferred Arrow type has a struct with no fields, which Parquet rejects."""
    encoded = frame
    encoded_columns: list[str] = []
    for column in frame.columns:
        if not _holds_nested_values(frame[column]):
            continue
        try:
            arrow_type = pa.array(frame[column], from_pandas=True).type
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            continue
        if _has_fieldless_struct(arrow_type):
            if encoded is frame:
                encoded = frame.copy(deep=False)
            encoded[column] = frame[column].map(_json_or_null)
            encoded_columns.append(str(column))
    return encoded, encoded_columns


def _holds_nested_values(series: pd.Series) -> bool:
    if series.dtype != object:
        return False
    first_valid = series.first_valid_index()
    return first_valid is not None and isinstance(series[first_valid], dict | list)


def _json_or_null(value: object) -> str | None:
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    return json.dumps(value, default=str)


def _has_fieldless_struct(arrow_type: pa.DataType) -> bool:
    if pa.types.is_struct(arrow_type):
        fields = [arrow_type.field(i) for i in range(arrow_type.num_fields)]
        return not fields or any(_has_fieldless_struct(field.type) for field in fields)
    if pa.types.is_list(arrow_type) or pa.types.is_large_list(arrow_type) or pa.types.is_fixed_size_list(arrow_type):
        return _has_fieldless_struct(arrow_type.value_type)
    if pa.types.is_map(arrow_type):
        return _has_fieldless_struct(arrow_type.key_type) or _has_fieldless_struct(arrow_type.item_type)
    return False


def _get_original_text_column(trace_dataframe: object, fallback: str) -> str:
    attrs = getattr(trace_dataframe, "attrs", {})
    if isinstance(attrs, dict):
        value = attrs.get("original_text_column")
        if isinstance(value, str) and value:
            return value
    return fallback


def _load_step_config() -> AnonymizerStepConfig:
    with open(_get_required_env(NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR), "r") as f:
        return AnonymizerStepConfig.model_validate_json(f.read())


def _get_ctx(sdk: NemoClient) -> JobContext:
    workspace = _get_workspace()
    job_name = _get_job_name()
    attempt_id = _get_required_env(NEMO_JOB_ATTEMPT_ID_ENVVAR)
    client = client_from_platform(sdk, NemoClient)
    storage = StoragePaths(
        ephemeral=Path(_get_required_env(EPHEMERAL_TASK_STORAGE_PATH_ENVVAR)),
        persistent=Path(_get_required_env(PERSISTENT_JOB_STORAGE_PATH_ENVVAR)),
    )
    fileset_name, artifact_base_path = job_storage_context_from_env()
    results = HelixJobResults(
        workspace=workspace,
        job_name=job_name,
        client=client,
        attempt_id=attempt_id,
        fileset_name=fileset_name,
        artifact_base_path=artifact_base_path,
    )
    return JobContext(
        workspace=workspace,
        job_id=job_name,
        attempt_id=attempt_id,
        storage=storage,
        results=results,
        usage=HelixJobUsageReporter(
            job_name=job_name,
            attempt_id=attempt_id,
            workspace=workspace,
            jobs_client=JobsClient.from_client(client),
        ),
    )


def _get_job_name() -> str:
    return _get_required_env(NEMO_JOB_ID_ENVVAR)


def _get_workspace() -> str:
    return _get_required_env(NEMO_JOB_WORKSPACE_ENVVAR)


def _get_required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required job environment variable: {name}")
    return value
