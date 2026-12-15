#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Gym starts each server by syncing that server's own uv.lock from a writable copy. Offline,
# `uv sync --locked` reads only this cache, so seed it from the lock of every image server a GRPO package
# without server-wheels/ starts (packages built now vendor those locks; see server_locks.py): the policy
# model, the math_with_judge resource server (wheels-v1) and the verifiers agent (adapter-wheels-v1).
# Each entry is the server path and a module it imports.
servers=(
    "responses_api_models/vllm_model pyarrow"
    "resources_servers/math_with_judge math_verify"
    "responses_api_agents/verifiers_agent verifiers"
)

# Both each project and its editable nemo-gym parent must be installable at a *new* path.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -R /opt/nemo-rl/3rdparty/Gym-workspace/Gym "$work/Gym"
# Never install into the inherited /opt/nemo_rl_venv or rely on /opt/gym-wheels:
# the sandbox points UV_FIND_LINKS at the job's own wheelhouse instead.
unset VIRTUAL_ENV UV_FIND_LINKS
for entry in "${servers[@]}"; do
    read -r server module <<< "$entry"
    venv="$work/venvs/$server"
    UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked --no-dev --inexact \
        --python /opt/cpython/bin/python3.13 --project "$work/Gym/$server"
    "$venv/bin/python" -c "import $module"
done
