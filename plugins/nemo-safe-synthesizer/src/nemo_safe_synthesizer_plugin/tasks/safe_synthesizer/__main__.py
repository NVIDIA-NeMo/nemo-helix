# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Batch task entry point for the safe-synthesizer service.

This module serves as the entry point for the safe-synthesizer batch task,
which generates synthetic data using the Nemo Safe Synthesizer SDK.
"""

import os

# Disable PyTorch inductor remote cache to avoid Redis warnings from vLLM.
# These must be set before any PyTorch imports.
os.environ.setdefault("TORCHINDUCTOR_FX_GRAPH_REMOTE_CACHE", "0")
os.environ.setdefault("TORCHINDUCTOR_AUTOTUNE_REMOTE_CACHE", "0")

import json
import logging
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pandas as pd
from datasets import Dataset, DatasetDict, load_dataset
from filesets import FilesetFileSystem, parse_fileset_ref
from nemo_helix_plugin.client.auth_proxy_server import platform_auth_proxy
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client_provider import get_nemo_client
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.job_results import job_storage_context_from_env
from nemo_helix_plugin.job_usage import HelixJobUsageReporter
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import (
    DEFAULT_TASK_STORAGE_PATH,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
)
from nemo_helix_plugin.jobs.file_manager import FilesetFileManager, TmpDirPath
from nemo_helix_plugin.jobs.schemas import FileStorageType, HelixJobResultCreateRequest
from nemo_safe_synthesizer.config.evaluation_report_data import EvaluationReportData
from nemo_safe_synthesizer.config.internal_results import SafeSynthesizerResults
from nemo_safe_synthesizer.errors import ParameterError
from nemo_safe_synthesizer.observability import initialize_observability
from nemo_safe_synthesizer.sdk.library_builder import SafeSynthesizer
from nemo_safe_synthesizer_plugin.job_config import (
    PII_INFERENCE_ENDPOINT_PATH_ENVVAR,
    SafeSynthesizerJobConfig,
    parse_pretrained_model_job_ref,
)
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.adapter_resolution import (
    embed_run_config_in_adapter,
    is_adapter_reuse_requested,
    run_generation_from_prior_adapter,
)
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.jsonl_loader import load_jsonl_file
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.logging_setup import configure_logging
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.model_init import init_models_sync
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.pii_inference import (
    PiiInference,
    inference_environment,
    pii_replay_needs_local_llm,
)

configure_logging(os.environ.get("LOG_LEVEL", "INFO"))

logger = logging.getLogger("safe_synthesizer")


def download_from_fileset(fileset_url: str) -> pd.DataFrame:
    """Download a dataset from a fileset and load it as a DataFrame."""
    workspace = os.environ.get(NEMO_JOB_WORKSPACE_ENVVAR, "default")
    workspace, fileset_name, _ = parse_fileset_ref(fileset_url, workspace_fallback=workspace)
    client = get_nemo_client()

    file_manager = FilesetFileManager(
        workspace=workspace,
        fileset_name=fileset_name,
        filesystem=FilesetFileSystem(client=FilesClient.from_client(client)),
        ensure_fileset_exists=False,
    )

    logger.info("Downloading dataset from fileset: %s", fileset_url)
    tmp_dir_path = file_manager.download_from_url(fileset_url)
    local_path = tmp_dir_path.path

    try:
        if not local_path.exists():
            raise FileNotFoundError(f"Failed to download file from fileset. File not found at: {local_path}")
        if local_path.stat().st_size == 0:
            raise ValueError(f"Downloaded file is empty: {local_path}")
        return _load_file_as_dataframe(local_path)
    finally:
        tmp_dir_path.cleanup_tmp_dir()


def _load_file_as_dataframe(local_path: Path) -> pd.DataFrame:
    """Load a local file as a DataFrame based on extension."""
    suffix = local_path.suffix.lower()
    if suffix == ".csv":
        logger.info("Loading CSV file: %s", local_path)
        return pd.read_csv(local_path)
    elif suffix == ".parquet":
        logger.info("Loading Parquet file: %s", local_path)
        return pd.read_parquet(local_path)
    elif suffix == ".jsonl":
        logger.info("Loading JSONL file: %s", local_path)
        return load_jsonl_file(str(local_path))
    elif suffix == ".json":
        logger.info("Loading JSON file: %s", local_path)
        return pd.read_json(local_path)
    return _load_local_dataset(str(local_path))


def _load_local_dataset(path: str) -> pd.DataFrame:
    """Load a dataset from a local path using JSONL repair or HuggingFace datasets."""
    jsonl_files = []
    other_files = []

    if os.path.isdir(path):
        for filename in os.listdir(path):
            filepath = os.path.join(path, filename)
            if os.path.isfile(filepath):
                if filename.endswith(".jsonl"):
                    jsonl_files.append(filepath)
                elif filename.endswith((".csv", ".parquet", ".json")):
                    other_files.append(filepath)
    elif os.path.isfile(path):
        if path.endswith(".jsonl"):
            jsonl_files.append(path)
        else:
            other_files.append(path)

    if jsonl_files:
        if len(jsonl_files) > 1:
            logger.warning("Multiple JSONL files found (%d), using the first one", len(jsonl_files))
        return load_jsonl_file(jsonl_files[0])

    hf_dataset = load_dataset(path=path)
    if isinstance(hf_dataset, DatasetDict):
        if len(hf_dataset) > 1:
            logger.warning("Multiple datasets found (%d), using the first one", len(hf_dataset))
        hf_dataset = hf_dataset[list(hf_dataset.keys())[0]]
    if not isinstance(hf_dataset, Dataset):
        raise ValueError(f"Expected a dataset at {path!r}, got {type(hf_dataset).__name__}")
    return cast(pd.DataFrame, hf_dataset.to_pandas())


def _upload_report_data(
    report_data: EvaluationReportData,
    *,
    file_manager: FilesetFileManager,
    client: NemoClient,
    workspace: str,
    job_id: str,
    attempt_id: str,
    results_path: str,
) -> None:
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            report_data_path = Path(temp_dir) / "evaluation_report_data.json"
            report_data_path.write_text(report_data.model_dump_json(), encoding="utf-8")
            artifact_url = file_manager.upload(report_data_path, f"{results_path}/evaluation-report-data")
        _create_job_result(client, workspace, job_id, attempt_id, "evaluation-report-data", artifact_url)
    except Exception:
        logger.exception("Failed to publish evaluation report data; skipping the evaluation-report-data result")


def upload_results(result: SafeSynthesizerResults, adapter_path: Path | None = None):
    """Upload job results to the files service using FilesetFileManager."""
    job_id = os.environ.get(NEMO_JOB_ID_ENVVAR)
    if not job_id:
        raise ValueError(f"{NEMO_JOB_ID_ENVVAR} is not set")
    attempt_id = os.environ.get(NEMO_JOB_ATTEMPT_ID_ENVVAR)
    if not attempt_id:
        raise ValueError(f"{NEMO_JOB_ATTEMPT_ID_ENVVAR} is not set")

    workspace = os.environ.get(NEMO_JOB_WORKSPACE_ENVVAR, "default")
    client = get_nemo_client()
    fileset_name, artifact_base_path = job_storage_context_from_env()
    results_path = f"{artifact_base_path}/results/{attempt_id}" if artifact_base_path else f"results/{attempt_id}"
    file_manager = FilesetFileManager(
        workspace=workspace,
        fileset_name=fileset_name,
        filesystem=FilesetFileSystem(client=FilesClient.from_client(client)),
        ensure_fileset_exists=False,
    )
    file_manager.validate_storage()

    jobs_client = JobsClient.from_client(client)
    completion_tokens = result.summary.num_completion_tokens
    if completion_tokens is not None:
        HelixJobUsageReporter(
            job_name=job_id,
            attempt_id=attempt_id,
            workspace=workspace,
            jobs_client=jobs_client,
        ).report_totals(output_tokens=completion_tokens)

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        if result.synthetic_data is None:
            raise ValueError("Safe Synthesizer did not produce synthetic data")
        result_csv_path = temp_path / "result.csv"
        result.synthetic_data.to_csv(result_csv_path, index=False)
        artifact_url = file_manager.upload(result_csv_path, f"{results_path}/synthetic-data")
        _create_job_result(client, workspace, job_id, attempt_id, "synthetic-data", artifact_url)

        summary_json_path = temp_path / "summary.json"
        with open(summary_json_path, "w", encoding="utf-8") as f:
            json.dump(result.summary.model_dump(), f)
        artifact_url = file_manager.upload(summary_json_path, f"{results_path}/summary")
        _create_job_result(client, workspace, job_id, attempt_id, "summary", artifact_url)

        if result.evaluation_report_html:
            report_html_path = temp_path / "report.html"
            with open(report_html_path, "w", encoding="utf-8") as f:
                f.write(result.evaluation_report_html)
            artifact_url = file_manager.upload(report_html_path, f"{results_path}/evaluation-report")
            _create_job_result(client, workspace, job_id, attempt_id, "evaluation-report", artifact_url)

    if adapter_path is not None and adapter_path.exists():
        embed_run_config_in_adapter(adapter_path)
        artifact_url = file_manager.upload(adapter_path, f"{results_path}/adapter")
        _create_job_result(client, workspace, job_id, attempt_id, "adapter", artifact_url)

    if result.evaluation_report_data is not None:
        _upload_report_data(
            result.evaluation_report_data,
            file_manager=file_manager,
            client=client,
            workspace=workspace,
            job_id=job_id,
            attempt_id=attempt_id,
            results_path=results_path,
        )


def _create_job_result(
    client: NemoClient,
    workspace: str,
    job_name: str,
    attempt_id: str,
    result_name: str,
    artifact_url: str,
):
    """Create a job result record."""
    JobsClient.from_client(client).create_job_result(
        name=result_name,
        job=job_name,
        workspace=workspace,
        body=HelixJobResultCreateRequest(
            attempt_id=attempt_id,
            artifact_url=artifact_url,
            artifact_storage_type=FileStorageType.FILESET,
        ),
    )
    logger.info("Created job result: %s", result_name)


def _resolve_pretrained_model(
    job_config: SafeSynthesizerJobConfig,
    *,
    workspace: str,
    client: NemoClient | None = None,
) -> tuple[TmpDirPath | None, Path | None]:
    """Download a prior job's adapter artifact from Files when ``pretrained_model_job`` is set."""
    if not job_config.pretrained_model_job:
        return None, None

    if client is None:
        client = get_nemo_client()

    model_workspace, model_job = parse_pretrained_model_job_ref(
        job_config.pretrained_model_job,
        workspace_fallback=workspace,
    )
    try:
        jobs = JobsClient.from_client(client)
        adapter_result = jobs.get_job_result(
            name="adapter",
            job=model_job,
            workspace=model_workspace,
        ).data()
    except Exception as e:
        raise RuntimeError(
            f"Failed to resolve adapter result for pretrained_model_job={job_config.pretrained_model_job!r}"
        ) from e

    fileset_workspace, fileset_name, _ = parse_fileset_ref(
        adapter_result.artifact_url,
        workspace_fallback=model_workspace,
    )
    file_manager = FilesetFileManager(
        workspace=fileset_workspace,
        fileset_name=fileset_name,
        filesystem=FilesetFileSystem(client=FilesClient.from_client(client)),
        ensure_fileset_exists=False,
    )
    tmp_dir_path = file_manager.download_from_url(adapter_result.artifact_url)
    adapter_path = tmp_dir_path.path
    logger.info(
        "Resolved pretrained_model_job %s to adapter artifact at %s",
        job_config.pretrained_model_job,
        adapter_path,
    )
    return tmp_dir_path, adapter_path


def _pii_model_id(job_config: SafeSynthesizerJobConfig) -> str | None:
    replace_pii = job_config.config.replace_pii
    if replace_pii is None:
        return None
    return replace_pii.llm.model_id


@contextmanager
def _pii_inference(job_config: SafeSynthesizerJobConfig) -> Generator[PiiInference | None, None, None]:
    """Route PII inference to the job's model provider as the job's own identity."""
    endpoint_path = os.environ.get(PII_INFERENCE_ENDPOINT_PATH_ENVVAR)
    if not endpoint_path:
        yield None
        return
    model_id = _pii_model_id(job_config)
    if not model_id:
        logger.warning(
            f"{PII_INFERENCE_ENDPOINT_PATH_ENVVAR} is set but config.replace_pii.llm.model_id is not. "
            "PII inference will not use the model provider."
        )
        yield None
        return

    with platform_auth_proxy() as proxy_origin:
        if proxy_origin is not None:
            base_url = proxy_origin
        else:
            models_url = os.environ.get("NHX_MODELS_URL")
            if not models_url:
                logger.warning(
                    f"{PII_INFERENCE_ENDPOINT_PATH_ENVVAR} is set but NHX_MODELS_URL is not available. "
                    "PII inference may not work correctly."
                )
                yield None
                return
            base_url = models_url.rstrip("/")
        endpoint_url = base_url + endpoint_path
        logger.info("Configured PII inference endpoint: %s", endpoint_url)
        yield PiiInference(endpoint_url=endpoint_url, model_id=model_id)


def _validate_flat_tabular_data(data: pd.DataFrame) -> None:
    """Reject non-tabular input with a clear, actionable error.

    Safe Synthesizer expects one scalar value per cell. Nested values (lists or
    dicts, e.g. from a JSON/JSONL fileset with array fields) otherwise crash deep
    inside preflight with an opaque ``TypeError: unhashable type: 'list'``. Naming
    the offending columns here turns that into something the user can act on.
    """
    nested_columns = [
        str(column)
        for column in data.columns
        # Only object-dtype columns can hold Python containers; skip the rest.
        if data[column].dtype == object and data[column].map(lambda value: isinstance(value, (list, dict, set))).any()
    ]
    if nested_columns:
        raise ParameterError(
            "Input data is not flat tabular: column(s) "
            f"{', '.join(nested_columns)} contain nested list/dict values. "
            "Safe Synthesizer expects one scalar value per cell — flatten these "
            "columns or serialize them to strings (e.g. JSON) before running."
        )


def run_config(
    job_config: SafeSynthesizerJobConfig,
    data_source: pd.DataFrame,
    save_path: Path,
    *,
    adapter_location: str | Path | None = None,
    pii_inference: PiiInference | None = None,
) -> tuple[SafeSynthesizerResults, Path | None]:
    """Run NSS against a validated config and already-loaded data source."""
    _validate_flat_tabular_data(data_source)
    enable_synthesis: bool = job_config.enable_synthesis
    logger.info("enable_synthesis=%s", enable_synthesis)
    logger.info("Nemo Safe Synthesizer task job config: %s", job_config.model_dump_json(indent=2))
    logger.info("Using save_path: %s", save_path)

    http_backoff = None
    original_max_retries = None
    try:
        from huggingface_hub.utils._http import http_backoff

        if http_backoff.__kwdefaults__ is not None:
            original_max_retries = http_backoff.__kwdefaults__.get("max_retries")
            http_backoff.__kwdefaults__["max_retries"] = 0

        if enable_synthesis and is_adapter_reuse_requested(job_config):
            location = adapter_location or job_config.config.training.pretrained_model
            return run_generation_from_prior_adapter(
                job_config,
                data_source,
                save_path,
                adapter_location=str(location) if location is not None else None,
                pii_inference=pii_inference,
            )

        nss_config = job_config.config
        if not enable_synthesis:
            disabled_checks = list(nss_config.preflight.disabled_checks)
            if "dataset.size" not in disabled_checks:
                disabled_checks.append("dataset.size")
            # Auto-config resolution rebuilds from exclude_unset=True. Patch both
            # sections explicitly so overrides survive even with a sparse spec.
            nss_config = nss_config.with_config_patch(
                {
                    "data": {"holdout": 0, "max_holdout": 0},
                    "preflight": {"disabled_checks": disabled_checks},
                }
            )

        if pii_replay_needs_local_llm(nss_config, pii_inference):
            nss_config = nss_config.with_config_patch({"evaluation": {"pii_replay_enabled": False}})

        ss: SafeSynthesizer = SafeSynthesizer(
            config=nss_config, save_path=save_path, inference=inference_environment(pii_inference)
        ).with_data_source(data_source)
        if enable_synthesis:
            ss.run()
        else:
            ss.process_data()
            total_time = time.monotonic() - (ss._total_start or time.monotonic())
            pii_replaced_df = getattr(ss, "_training_df", None)
            if pii_replaced_df is None:
                # Older upstream builds used _train_df; keep a fallback so the
                # task does not depend on exactly one NSS internals name.
                pii_replaced_df = getattr(ss, "_train_df", None)
            if pii_replaced_df is None:
                raise RuntimeError("process_data() completed but processed training data is unavailable")
            from nemo_safe_synthesizer.results import make_nss_results

            ss.results = make_nss_results(generate_results=pii_replaced_df, total_time=total_time)
    finally:
        if http_backoff is not None and http_backoff.__kwdefaults__ is not None and original_max_retries is not None:
            http_backoff.__kwdefaults__["max_retries"] = original_max_retries

    adapter_path = ss._workdir.adapter_path if ss._workdir and enable_synthesis else None
    if adapter_path is not None:
        embed_run_config_in_adapter(adapter_path)
    return ss.results, adapter_path


def run_from_env() -> None:
    """Run in the platform task-container environment."""
    initialize_observability()
    workspace = os.environ.get(NEMO_JOB_WORKSPACE_ENVVAR, "default")
    client = get_nemo_client()
    logger.info("Initializing model weights from Files API...")
    results = init_models_sync()
    failed = [m for m, success in results.items() if not success]
    if failed:
        logger.warning("Some models failed to download: %s", failed)
    else:
        logger.info("Successfully initialized %d model(s)", len(results))

    data_source_url = os.environ.get("DATA_SOURCE")
    if data_source_url is None:
        raise ValueError("DATA_SOURCE is not set")

    data_source = download_from_fileset(fileset_url=data_source_url)
    config_file_path = os.environ.get(NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR)
    if not config_file_path:
        raise ValueError(f"{NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR} is not set")
    with open(config_file_path, "r", encoding="utf-8") as f:
        raw_job_config: dict = json.load(f)

    job_config = SafeSynthesizerJobConfig.model_validate(raw_job_config)
    save_path = Path(os.environ.get(EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, DEFAULT_TASK_STORAGE_PATH))
    pretrained_model_tmp, adapter_path = _resolve_pretrained_model(job_config, workspace=workspace, client=client)
    try:
        with _pii_inference(job_config) as pii_inference:
            result, adapter_path = run_config(
                job_config,
                data_source,
                save_path,
                adapter_location=adapter_path,
                pii_inference=pii_inference,
            )
        upload_results(result=result, adapter_path=adapter_path)
    finally:
        if pretrained_model_tmp is not None:
            pretrained_model_tmp.cleanup_tmp_dir()


def main(argv: list[str] | None = None) -> None:
    """Run the task entry point from the platform task-container environment."""
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        raise SystemExit(
            "Safe Synthesizer task subcommands are not supported. "
            "Create Safe Synthesizer jobs through the platform Jobs service."
        )
    run_from_env()


if __name__ == "__main__":
    main()
