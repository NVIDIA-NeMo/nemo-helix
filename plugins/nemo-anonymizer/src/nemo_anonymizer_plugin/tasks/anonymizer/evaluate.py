# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymizer evaluate task — judges a saved run result inside the nhx-tasks container."""

from __future__ import annotations

import dataclasses
import io
import logging
import tarfile
from pathlib import Path

import pandas as pd
from anonymizer.config.anonymizer_config import resolve_effective_detection_labels
from anonymizer.engine.ndd.adapter import FailedRecord
from anonymizer.interface.anonymizer import Anonymizer
from anonymizer.interface.results import AnonymizerResult
from data_designer_nemo.token_usage import capture_data_designer_token_usage
from nemo_anonymizer_plugin.app.errors import AnonymizerInternalError
from nemo_anonymizer_plugin.app.gliner_detector import with_unserved_gliner_detector
from nemo_anonymizer_plugin.app.task_config import AnonymizerRequest, EvaluateStepConfig, resolve_evaluate_models
from nemo_anonymizer_plugin.app.upstream_logging import preserve_root_logging
from nemo_anonymizer_plugin.sdk.display import ORIGINAL_TEXT_COLUMN_ATTR
from nemo_anonymizer_plugin.sdk.job_results import AnonymizerJobResults
from nemo_anonymizer_plugin.tasks.anonymizer.run import (
    ARTIFACTS_RESULT_NAME,
    _configure_logging,
    _get_ctx,
    _get_required_env,
    resolve_provider_endpoints,
    write_result_artifacts,
)
from nemo_helix_plugin.client.adapter import client_from_platform
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client_provider import get_task_nemo_client
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.archive import safe_extract_tar
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR

logger = logging.getLogger(__name__)


def evaluate(client: NemoClient | None = None) -> int:
    try:
        service_client = client or get_task_nemo_client("anonymizer")
        return evaluate_step_config(_load_step_config(), ctx=_get_ctx(service_client), client=service_client)
    except Exception:
        logger.exception("Anonymizer evaluate task failed")
        return 1


def evaluate_step_config(
    step_config: EvaluateStepConfig,
    *,
    ctx: JobContext,
    client: NemoClient | None = None,
) -> int:
    try:
        return _evaluate_with_step_config(client, step_config, ctx=ctx)
    except Exception:
        logger.exception("Anonymizer evaluate task failed")
        return 1


def _evaluate_with_step_config(
    service_client: NemoClient | None,
    step_config: EvaluateStepConfig,
    *,
    ctx: JobContext,
) -> int:
    _configure_logging()
    if service_client is None:
        raise RuntimeError("Remote anonymizer evaluate task requires a NeMo Helix SDK.")
    if not step_config.model_configs_yaml:
        raise RuntimeError("Remote anonymizer evaluate task requires resolved model_configs.")

    storage_path = ctx.storage.persistent
    dd_providers = resolve_provider_endpoints(service_client, step_config.dd_model_providers, ctx.workspace)
    source_artifacts_dir = _download_run_artifacts(
        service_client,
        workspace=ctx.workspace,
        job=step_config.request.job,
        job_id=step_config.source_job_id,
        output_path=ctx.storage.ephemeral / "source",
    )
    source = AnonymizerJobResults(source_artifacts_dir)
    source_result = _load_run_result(source, step_config.source_request)

    model_configs_yaml, model_providers = with_unserved_gliner_detector(
        model_configs_yaml=step_config.model_configs_yaml,
        dd_providers=dd_providers,
        selected_models=resolve_evaluate_models(step_config.request, step_config.source_request)[1],
    )
    with preserve_root_logging():
        anonymizer = Anonymizer(
            model_configs=model_configs_yaml,
            model_providers=model_providers,
            artifact_path=storage_path / "anonymizer-artifacts",
        )
    logger.info("Evaluating anonymizer run %r", step_config.request.job)
    with capture_data_designer_token_usage(ctx.usage):
        evaluated = anonymizer.evaluate(source_result, config=step_config.request.config)
    evaluated = dataclasses.replace(
        evaluated,
        failed_records=[*_load_run_failed_records(source), *evaluated.failed_records],
    )

    artifacts_dir = storage_path / "artifacts"
    write_result_artifacts(evaluated, artifacts_dir, original_text_column=source_result.resolved_text_column)
    ctx.results.save(ARTIFACTS_RESULT_NAME, artifacts_dir)

    logger.info(
        "Anonymizer evaluate task complete (records=%d, failures=%d)",
        len(evaluated.dataframe),
        len(evaluated.failed_records),
    )
    return 0


def _download_run_artifacts(client: NemoClient, *, workspace: str, job: str, job_id: str, output_path: Path) -> Path:
    jobs = client_from_platform(client, JobsClient)
    current_id = jobs.get_job(workspace=workspace, name=job).data().id
    if current_id != job_id:
        raise AnonymizerInternalError(
            f"Anonymizer run job {job!r} was replaced after this evaluation was submitted; submit a new evaluation."
        )
    archive = jobs.download_job_result(workspace=workspace, job=job, name=ARTIFACTS_RESULT_NAME).read()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        safe_extract_tar(tar, output_path, error_cls=AnonymizerInternalError)
    return output_path / ARTIFACTS_RESULT_NAME


def _load_run_result(saved: AnonymizerJobResults, source_request: AnonymizerRequest) -> AnonymizerResult:
    trace = saved.load_trace()
    config = source_request.config
    return AnonymizerResult(
        dataframe=_with_python_values(saved.load_dataset()),
        trace_dataframe=_with_python_values(trace),
        resolved_text_column=trace.attrs.get(ORIGINAL_TEXT_COLUMN_ATTR, source_request.data.text_column),
        failed_records=[],
        replace_method=config.replace,
        rewrite_config=config.rewrite.privacy_goal if config.rewrite is not None else None,
        entity_labels=config.detect.entity_labels,
        excluded_entity_labels=config.detect.excluded_entity_labels,
        effective_entity_labels=resolve_effective_detection_labels(
            config.detect.entity_labels,
            regex_rules=config.detect.regex_rules,
            excluded_entity_labels=config.detect.excluded_entity_labels,
        ),
        data_summary=source_request.data.data_summary,
    )


def _load_run_failed_records(saved: AnonymizerJobResults) -> list[FailedRecord]:
    return [
        FailedRecord(record_id=str(record["record_id"]), step=str(record["step"]), reason=str(record["reason"]))
        for record in saved.load_failed_records()
    ]


def _with_python_values(frame: pd.DataFrame) -> pd.DataFrame:
    # Match the library's in-memory frames: None/dict/list cells, not pd.NA or pyarrow scalars.
    records = pd.DataFrame(frame.to_dict("records"), columns=frame.columns).astype(object)
    return records.where(records.notna(), None)


def _load_step_config() -> EvaluateStepConfig:
    with open(_get_required_env(NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR), "r") as f:
        return EvaluateStepConfig.model_validate_json(f.read())
