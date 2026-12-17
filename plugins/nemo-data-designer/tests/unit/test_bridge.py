# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from nemo_data_designer_plugin.jobs import bridge
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.job_usage import HelixJobUsageReporter
from nemo_helix_plugin.jobs.constants import (
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
)

from tests.task_client_identity import task_environment


def test_create_entrypoint_persists_token_usage_to_job_attempt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(NEMO_JOB_WORKSPACE_ENVVAR, "allowed")
    monkeypatch.setenv(NEMO_JOB_ID_ENVVAR, "dd-job")
    monkeypatch.setenv(NEMO_JOB_ATTEMPT_ID_ENVVAR, "attempt-1")
    monkeypatch.setenv(NEMO_JOB_FILESET_ENVVAR, "dd-job-fileset")
    monkeypatch.setenv(EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, str(tmp_path))
    captured: list[JobContext] = []

    with task_environment(monkeypatch, tmp_path, "headers") as capture:

        def _run_step_config(*, ctx: JobContext, client: NemoClient, **_: object) -> int:
            captured.append(ctx)
            capture.clients.append(client)
            return 0

        capture.config_path.write_text(
            json.dumps(
                {
                    "job_config": {"num_records": 1, "config": {"columns": []}},
                    "model_providers": [],
                    "model_configs": [],
                }
            )
        )
        with patch.object(bridge, "run_step_config", side_effect=_run_step_config):
            assert bridge.run() == 0

    [ctx] = captured
    assert isinstance(ctx.usage, HelixJobUsageReporter)
    assert ctx.workspace == "allowed"
    assert ctx.job_id == "dd-job"
    assert ctx.attempt_id == "attempt-1"
