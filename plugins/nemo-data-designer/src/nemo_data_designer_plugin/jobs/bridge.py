# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import os
import sys

from nemo_data_designer_plugin.jobs.run import run_step_config
from nemo_data_designer_plugin.jobs.spec import DataDesignerStepConfig
from nemo_helix_plugin.client_provider import get_task_nemo_client
from nemo_helix_plugin.jobs.constants import NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR
from nemo_helix_plugin.tasks.dispatcher import build_ctx_from_env


def run() -> int:
    step_config = _get_step_config()
    client = get_task_nemo_client("data-designer")
    ctx = build_ctx_from_env(client)

    return run_step_config(
        step_config=step_config,
        ctx=ctx,
        client=client,
    )


def _get_step_config() -> DataDesignerStepConfig:
    with open(os.environ[NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR], "r") as f:
        return DataDesignerStepConfig.model_validate_json(f.read())


if __name__ == "__main__":
    sys.exit(run())
