#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Usage: script/build-plugin-web.sh [--check] [plugins/<name> ...]  (no plugins = all)

set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

check=false
plugins=()
for arg in "$@"; do
  if [ "${arg}" = "--check" ]; then
    check=true
  else
    plugins+=("${arg%/}")
  fi
done

if [ "${#plugins[@]}" -eq 0 ]; then
  for package_json in "${repo_root}"/plugins/*/web/package.json; do
    plugin_dir="$(dirname "$(dirname "${package_json}")")"
    plugins+=("${plugin_dir#"${repo_root}/"}")
  done
fi

# Plugin web dirs pin no pnpm; running from web/ makes corepack use the version web/package.json pins.
cd "${repo_root}/web"

for plugin in "${plugins[@]}"; do
  web_dir="${repo_root}/${plugin}/web"
  if [ ! -f "${web_dir}/package.json" ]; then
    echo "error: ${plugin} has no web/package.json" >&2
    exit 1
  fi

  echo "~~~~~~ ${plugin}: installing web dependencies"
  CI=true pnpm --dir "${web_dir}" install --frozen-lockfile

  if [ "${check}" = true ]; then
    for script in typecheck lint test:ci; do
      echo "~~~~~~ ${plugin}: ${script}"
      CI=true pnpm --dir "${web_dir}" run --if-present "${script}"
    done
  fi

  echo "~~~~~~ ${plugin}: building"
  pnpm --dir "${web_dir}" run build

  bundles=("${repo_root}/${plugin}"/src/*/web/dist/index.js)
  if [ ! -f "${bundles[0]}" ]; then
    echo "error: ${plugin} build did not produce src/<package>/web/dist/index.js" >&2
    exit 1
  fi
done
