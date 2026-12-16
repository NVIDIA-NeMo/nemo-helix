#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Gym starts the policy server from a writable copy. Both the project and its
# editable nemo-gym parent must be installable at a *new* path when offline.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -R /opt/nemo-rl/3rdparty/Gym-workspace/Gym "$work/Gym"
# Never install into the inherited /opt/nemo_rl_venv or rely on /opt/gym-wheels:
# the sandbox points UV_FIND_LINKS at the job's own wheelhouse instead.
unset VIRTUAL_ENV UV_FIND_LINKS
export UV_PROJECT_ENVIRONMENT="$work/venv"
uv sync --locked --no-dev --inexact --python /opt/cpython/bin/python3.13 \
    --project "$work/Gym/responses_api_models/vllm_model"
"$work/venv/bin/python" -c 'import pyarrow'
