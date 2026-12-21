# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import sys
from typing import Any

from nemo_helix_plugin.client_provider import get_task_nemo_client
from nemo_helix_plugin.jobs.constants import NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR
from nemo_helix_plugin.tasks.dispatcher import build_ctx_from_env
from pydantic import BaseModel


def run_job_module(job_cls: type[Any], spec_cls: type[BaseModel]) -> int:
    with open(os.environ[NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR], encoding="utf-8") as handle:
        spec = spec_cls.model_validate_json(handle.read())
    client = get_task_nemo_client("data-designer")
    ctx = build_ctx_from_env(client)
    result = job_cls().run(spec.model_dump(mode="json"), ctx=ctx, sdk=client)
    exit_code = result.get("exit_code") if isinstance(result, dict) else 1
    return exit_code if isinstance(exit_code, int) else 1


if __name__ == "__main__":
    sys.exit(1)
