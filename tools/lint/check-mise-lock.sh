#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

if [[ ! -f mise.lock ]]; then
  echo "Missing mise.lock. Run mise lock." >&2
  exit 1
fi

tool_names="$(yq -r '.tools | keys | .[]' mise.toml)"
if [[ -z "$tool_names" ]]; then
  echo "No tool pins found in mise.toml." >&2
  exit 1
fi

while IFS= read -r tool; do
  expected="$(TOOL="$tool" yq -r '.tools[strenv(TOOL)]' mise.toml)"
  if [[ ! "$expected" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Pin $tool to an exact version in mise.toml." >&2
    exit 1
  fi
  for platform in macos-arm64 linux-x64 linux-arm64; do
    if ! TOOL="$tool" VERSION="$expected" PLATFORM="$platform" yq -p toml -o yaml -e '
      .tools[strenv(TOOL)][0]
      | select(.version == strenv(VERSION))
      | .["platforms." + strenv(PLATFORM)]
      | select(.url)
      | select(.checksum)
      | .checksum
    ' mise.lock >/dev/null; then
      echo "Missing locked artifact for $tool $expected on $platform. Run mise lock." >&2
      exit 1
    fi
  done
done <<<"$tool_names"
