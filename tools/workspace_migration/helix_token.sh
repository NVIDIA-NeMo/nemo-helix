#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Print a valid access token for the current `nemo` CLI context, refreshing it when it is within
# 10 minutes of expiry. Pass to migrate_workspaces.py as --dst-token-command.
#
# Serialized with flock so parallel migration processes never race on refresh-token rotation in
# the CLI config file. Set NEMO to the CLI path if `nemo` is not on PATH.
set -euo pipefail
NEMO=${NEMO:-nemo}
exec 9>"${TMPDIR:-/tmp}/nhx-token-refresh.lock"
flock 9
exp=$("$NEMO" auth token --decode 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("exp", 0))' 2>/dev/null || echo 0)
if [ "$((exp - $(date +%s)))" -lt 600 ]; then
  "$NEMO" auth refresh >/dev/null
fi
"$NEMO" auth token
