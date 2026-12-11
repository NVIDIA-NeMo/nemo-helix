#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Emit a read-only example. The selected workspace is part of consent, not an
# authorization decision inferred from the adapter's environment at runtime.
if [[ $# != 2 || ! $1 =~ @sha256:[a-f0-9]{64}$ ]]; then
    echo 'Usage: bash deploy-manifest.sh REPOSITORY@sha256:DIGEST WORKSPACE' >&2
    exit 2
fi
cd "$(dirname "$0")"
sha=$(sha256sum dist/index.js)
jq -n --arg image "$1" --arg workspace "$2" --arg sha "${sha%% *}" --slurpfile sidecar dist/plugin.manifest.json '
  {schema_version: 2, plugin: {
    name: "phoenix", title: "Phoenix traces (Intake)",
    permissions: ["workspaces.read", "intake.spans.list", "intake.spans.read"],
    callback_workspaces: [$workspace],
    components: {api: {source: {image: $image}, port: 6007, health: "/health", env: [{name: "PHOENIX_WORKSPACE", value: $workspace}]}},
    endpoints: (["projects", "spans"] | map({method: "GET", access: "read",
      path: ("/v2/workspaces/{workspace}/" + .), upstream: {component: "api", path: ("/v1/workspaces/{workspace}/" + .)}
    })),
    bundle: {component: "api", path: "/index.js", sha256: $sha, sidecar: $sidecar[0]},
    navigation: [{label: "Phoenix", path: "/workspaces/{workspace}/plugin/phoenix"}]
  }}'
