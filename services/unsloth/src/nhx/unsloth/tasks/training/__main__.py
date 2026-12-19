# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Training container entrypoint.

Reads a :class:`~nhx.unsloth.app.jobs.training.schemas.TrainingStepConfig`
from the platform Jobs envelope (``NEMO_JOB_STEP_CONFIG_FILE_PATH``)
and runs :func:`~nhx.unsloth.tasks.training.backends.unsloth_sft.train_sft`
against the paths the file_io download step populated.

The container ENTRYPOINT bakes::

    ENTRYPOINT ["/opt/venv/bin/python"]
    CMD ["-m", "nhx.unsloth.tasks.training"]

Heavy ML imports (``unsloth``, ``torch``, ``transformers``) are
deferred to ``train_sft`` so the parent process (and pytest collection
on a CPU box without unsloth) can import this module.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from nemo_helix_plugin.jobs.constants import PAUSE_EXIT_CODE

logger = logging.getLogger(__name__)


def _read_step_config() -> dict | None:
    """Load the JSON step config the platform Jobs runner injects."""
    env_var = "NEMO_JOB_STEP_CONFIG_FILE_PATH"
    config_path = os.environ.get(env_var)
    if not config_path:
        logger.error(
            f"{env_var} is not set. The training container expects the platform Jobs "
            "runner to mount the step config file path."
        )
        return None
    path = Path(config_path)
    if not path.is_file():
        logger.error(f"Step config file does not exist: {path}")
        return None
    return json.loads(path.read_text())


def _report_failure(exception: Exception) -> None:
    """Report the classified failure, so a rerun can tell whether it would fail the same way."""
    from nhx.customization_common.service.context import NHXJobContext
    from nhx.customization_common.training.errors.classifier import classify_exception, failure_status_details
    from nhx.unsloth.tasks.training.progress import JobsServiceProgressReporter

    error = classify_exception(exception)
    try:
        reporter = JobsServiceProgressReporter(NHXJobContext.from_env())
        try:
            reporter.report_error(dict(error.to_error_details()), failure_status_details(error))
        finally:
            reporter.close()
    except Exception:
        # The exit code still fails the step.
        logger.exception("Could not report the training failure")


def _run_training(raw: dict) -> dict:
    """Validate the step config, prepare the container's directories, and train."""
    # Local imports so the parent process (e.g. CLI discovery, pytest
    # collection) does not pay the ML import cost.
    from nemo_helix_plugin.job_context import JobContext, StoragePaths
    from nemo_helix_plugin.job_results import LocalJobResults
    from nhx.customization_common.service.path_utils import get_job_storage_path_from_env, remap_job_storage_path
    from nhx.unsloth.app.jobs.training.schemas import TrainingStepConfig
    from nhx.unsloth.tasks.training.backends.unsloth_sft import train_sft

    config = TrainingStepConfig.model_validate(raw)
    spec = config.spec

    persistent_root = get_job_storage_path_from_env()
    storage = StoragePaths(
        ephemeral=persistent_root / "ephemeral",
        persistent=persistent_root,
    )
    storage.ephemeral.mkdir(parents=True, exist_ok=True)
    storage.persistent.mkdir(parents=True, exist_ok=True)

    # Container runs don't currently publish ``ctx.results`` and ``train_sft``
    # doesn't touch it; anything saved would land under persistent storage.
    ctx = JobContext(
        workspace=os.environ.get("NEMO_JOB_WORKSPACE", "default"),
        storage=storage,
        results=LocalJobResults(storage.persistent / "results"),
        job_id=os.environ.get("NEMO_JOB_ID"),
    )

    if spec.hardware.gpus is not None:
        os.environ.setdefault("CUDA_VISIBLE_DEVICES", spec.hardware.gpus)
        logger.info(f"Container: CUDA_VISIBLE_DEVICES={os.environ.get('CUDA_VISIBLE_DEVICES')}")

    # Unsloth compiles patched modules into a cache dir that defaults to
    # ``unsloth_compiled_cache`` relative to the CWD. The container's WORKDIR
    # (/app) is root-owned and we run as a non-root user, so that write fails
    # (it falls back to a temp dir, but logs an error and loses cache reuse).
    # Point the compile cache and HF cache at the job's writable ephemeral
    # storage. ``unsloth_zoo`` reads ``UNSLOTH_COMPILE_LOCATION`` at import
    # time, so this must run before ``train_sft`` triggers ``import unsloth``.
    compile_cache = storage.ephemeral / "unsloth_compiled_cache"
    compile_cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("UNSLOTH_COMPILE_LOCATION", str(compile_cache))
    hf_home = storage.ephemeral / "hf"
    hf_home.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(hf_home))
    logger.info(
        f"Container: UNSLOTH_COMPILE_LOCATION={os.environ['UNSLOTH_COMPILE_LOCATION']} HF_HOME={os.environ['HF_HOME']}"
    )

    def _storage_path(value: str | None) -> str | None:
        if value is None:
            return None
        return str(remap_job_storage_path(persistent_root, value))

    return train_sft(
        spec,
        ctx,
        model_path=_storage_path(config.model_path),
        dataset_path=_storage_path(config.dataset_path),
        output_path=_storage_path(config.output_path),
        checkpoint_path=_storage_path(config.checkpoint_path),
    )


def main() -> int:
    """Run the unsloth training step inside a submit container."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    raw = _read_step_config()
    if raw is None:
        sys.stderr.write(
            "nhx.unsloth.tasks.training requires NEMO_JOB_STEP_CONFIG_FILE_PATH. "
            "Submit via `nemo customization unsloth --job-json <job.json>` so the "
            "platform Jobs runner populates this for you.\n",
        )
        return 2

    from nhx.customization_common.service.context import NHXJobContext
    from nhx.customization_common.training.pause import SigtermPauseGuard
    from nhx.unsloth.app.constants import SERVICE_NAME

    SigtermPauseGuard(NHXJobContext.from_env(), SERVICE_NAME).install()
    try:
        result = _run_training(raw)
    except Exception as e:
        logger.exception("Unsloth training step failed")
        _report_failure(e)
        return 1

    if result.get("paused"):
        logger.info(f"Training stopped for a pause: {json.dumps(result, default=str)}")
        # Tells the Jobs service the pause checkpoint is written.
        return PAUSE_EXIT_CODE
    logger.info(f"Training step completed: {json.dumps(result, default=str)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
