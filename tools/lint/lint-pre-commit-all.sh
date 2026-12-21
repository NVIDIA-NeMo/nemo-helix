#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CI_PROJECT_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
cd "${PROJECT_ROOT}" || exit 1

# lint-all.sh already runs lint-helm-docs.sh and check-{uv,python,node}-version.sh
# directly. Skip the corresponding pre-commit hooks to avoid duplicate checks.
SKIP="${SKIP:+${SKIP},}helm-docs,uv-version-consistency,python-version-consistency,node-version-consistency" \
  uv run pre-commit run --all-files
