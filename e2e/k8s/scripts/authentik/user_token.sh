#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Usage: user_token.sh <user> <out-file>
#
# Write the bearer from a public device login to a private file.
# Run after setup_taskset_runs.sh with the same KIND_CLUSTER_NAME and NHX_E2E_STATE_DIR.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

[[ $# -eq 2 ]] || die "usage: user_token.sh <user> <out-file>"
user="$1" out="$2"
mkdir -p "${STATE_DIR}" && chmod 700 "${STATE_DIR}"

(
    cd "${REPO_ROOT}"
    uv run --frozen --group auth-idp-e2e python - "${CLUSTER_DIR}/deployment-context.json" "${user}" "${out}" <<'PYTHON'
import os
import sys
from pathlib import Path

from tests.auth_idp.common import authentik_device_login, authentik_setup_login
from tests.auth_idp.deployment_context import load_deployment_context
from tests.auth_idp.runtime_host import HostAuthIdpRuntime

context, username, output = sys.argv[1:]
runtime = HostAuthIdpRuntime(load_deployment_context(Path(context)))
if username == "nemo-setup":
    token = authentik_setup_login(runtime)
elif username == runtime.provider.interactive_user_username:
    token = authentik_device_login(runtime, username=username, password=runtime.provider.interactive_user_password)
else:
    raise SystemExit(f"unknown Authentik demo user {username!r}")

fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)
with os.fdopen(fd, "w") as handle:
    handle.write(token.bearer_token)
PYTHON
)
log "token for ${user} written to ${out}"
