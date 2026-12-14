#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Print a v2 manifest from the same built UI that went into the image. No push or installation.
if [[ $# != 1 || ! $1 =~ @sha256:[a-f0-9]{64}$ ]]; then
    echo 'Usage: bash deploy-manifest.sh REPOSITORY@sha256:DIGEST' >&2
    exit 2
fi
cd "$(dirname "$0")"
sha=$(sha256sum dist/index.js)
jq -n --arg image "$1" --arg sha "${sha%% *}" --slurpfile sidecar dist/plugin.manifest.json '
  {schema_version: 2, plugin: {
    name: "is-it-christmas", title: "Is it Christmas?",
    components: {api: {source: {image: $image}, port: 6010, health: "/health"}},
    endpoints: (["is-it-christmas", "panic", "stefan", "stefan-animated"] | map({
      method: "GET", access: "read", path: ("/v2/workspaces/{workspace}/" + .),
      upstream: {component: "api", path: ("/v1/workspaces/{workspace}/" + .)}
    })),
    bundle: {component: "api", path: "/index.js", sha256: $sha, sidecar: $sidecar[0]},
    navigation: [{label: "Is it Christmas?", path: "/workspaces/{workspace}/plugin/is-it-christmas", section: "Community"}]
  }}'
