#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CI_PROJECT_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
cd "${PROJECT_ROOT}" || exit 1

# These hooks activate the root Flox environment, which takes about a minute on a fresh CI runner.
# lint-all.sh runs the same checks from the tools/lint environment: lint-helm-docs.sh and
# check-{uv,python,node}-version.sh.
SKIP="${SKIP:+${SKIP},}helm-docs,uv-version-consistency,python-version-consistency,node-version-consistency" \
  uv run pre-commit run --all-files
