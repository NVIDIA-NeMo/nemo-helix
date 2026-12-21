#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail
# Check that the Helm chart README matches helm-docs output.
# CI supplies the pinned helm-docs through mise exec. Resolve it through Mise
# when the script is invoked without helm-docs on PATH.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CI_PROJECT_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
cd "${PROJECT_ROOT}" || exit 1

helm_docs_args=(
  --chart-search-root=k8s/helm/
  --template-files=k8s/helm/helm-docs-template/nemo-helm-readme.md.gotmpl
)
if command -v helm-docs >/dev/null 2>&1; then
  helm-docs "${helm_docs_args[@]}"
else
  mise exec -- helm-docs "${helm_docs_args[@]}"
fi

git diff --exit-code -- k8s/helm/README.md || {
  echo "Helm chart README is out of date. Run 'uv run pre-commit run helm-docs --all-files' and commit k8s/helm/README.md."
  exit 1
}
