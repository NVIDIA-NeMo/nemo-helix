#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

required_version="$1"
command -v mise >/dev/null || { echo "Install Mise or use TOOLCHAIN=system." >&2; exit 1; }
version=$(mise --version | awk '$1 ~ /^[0-9]+\.[0-9]+\.[0-9]+$/ { print $1; exit }')
if ! awk -v actual="$version" -v required="$required_version" 'BEGIN {
  if (split(actual, a, ".") != 3 || split(required, r, ".") != 3) exit 1;
  for (i = 1; i <= 3; i++) {
    if (a[i] + 0 > r[i] + 0) exit 0;
    if (a[i] + 0 < r[i] + 0) exit 1;
  }
}'; then
  echo "Mise $required_version or newer is required; found ${version:-an unrecognized version}." >&2
  echo "Upgrade Mise before bootstrap (Homebrew: brew update, then brew upgrade mise)." >&2
  exit 1
fi
# Discovery succeeds with no project entry when it is ignored. Check that
# first: trust --show can also label an ignored checkout as untrusted.
if ! project_configs=$(mise config ls --json); then
  # --show is read-only and exits successfully even for untrusted configs.
  trust_status=$(NO_COLOR=1 mise trust --show)
  if printf '%s\n' "$trust_status" | grep -Eq ': untrusted$'; then
    echo "Mise configuration for this checkout is not trusted." >&2
    printf '%s\n' "$trust_status" >&2
    echo "Run mise trust from the checkout, then retry bootstrap." >&2
  fi
  exit 1
fi
project_config="$(pwd -P)/mise.toml"
if ! printf '%s\n' "$project_configs" | grep -Fq "\"$project_config\""; then
  echo "Mise did not load $project_config; refusing to install unconfigured tools." >&2
  echo "Run mise doctor and check ignored configs, MISE_* overrides, and the checkout path." >&2
  exit 1
fi
