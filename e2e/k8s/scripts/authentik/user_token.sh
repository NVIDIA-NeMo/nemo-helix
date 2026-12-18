#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Usage: user_token.sh <user> <out-file>
#
# Write an OIDC access token for an Authentik demo user to out-file (0600), through the gateway. Prints nothing
# secret. Run after setup_taskset_runs.sh, with the same KIND_CLUSTER_NAME and NHX_E2E_STATE_DIR.
#   nemo-setup  the demo's setup user, with its generated password (the platform admin once the setup has run)
#   any other   an app password, minted through the Authentik API and kept in NHX_E2E_STATE_DIR (minted again when
#               refused): the password grant rejects a user's own password

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

[[ $# -eq 2 ]] || die "usage: user_token.sh <user> <out-file>"
user="$1" out="$2"
mkdir -p "${STATE_DIR}" && chmod 700 "${STATE_DIR}"

password_file="" fresh=0
if [[ "${user}" != "nemo-setup" ]]; then
    password_file="${STATE_DIR}/${user}.app-password"
    if [[ ! -s "${password_file}" ]]; then
        authentik_admin app-password "${user}" "${password_file}"
        fresh=1
    fi
fi

# The password and client secret reach Python through its environment and the password file, never a command line:
# `ps` shows every process's arguments to every local user.
request_token() {
    (
        set -a
        # shellcheck disable=SC1091
        source "${GENERATED_DIR}/auth-idp-e2e.env"
        set +a
        TOKEN_URL="${GATEWAY_URL}/application/o/token/" CA_FILE="${CLUSTER_DIR}/ca.crt" TOKEN_USER="${user}" \
            PASSWORD_FILE="${password_file}" python3 -c '
import json, os, ssl, sys, urllib.error, urllib.parse, urllib.request
env = os.environ
if env["PASSWORD_FILE"]:
    with open(env["PASSWORD_FILE"]) as f:
        password = f.read().rstrip("\n")
else:
    password = env["AUTHENTIK_SETUP_PASSWORD"]
form = {
    "grant_type": "password",
    "client_id": "nemo-helix",
    "client_secret": env["AUTHENTIK_SETUP_CLIENT_SECRET"],
    "username": env["TOKEN_USER"],
    "password": password,
    "scope": "openid email groups platform:read platform:write",
}
request = urllib.request.Request(env["TOKEN_URL"], data=urllib.parse.urlencode(form).encode())
try:
    with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=env["CA_FILE"]), timeout=30) as r:
        raw = r.read()
except urllib.error.HTTPError as exc:  # Authentik answers a refused grant with 400 and a JSON error
    raw = exc.read()
except urllib.error.URLError as exc:
    sys.exit(f"token request failed: {exc.reason}")
try:
    body = json.loads(raw)
except ValueError:
    sys.exit(f"token request failed: not JSON: {raw[:200]!r}")
token = body.get("access_token")
if not token:
    print("token request failed: " + json.dumps({k: v for k, v in body.items() if "token" not in k}), file=sys.stderr)
    sys.exit(3 if body.get("error") == "invalid_grant" else 1)  # 3: Authentik refused the password
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)  # the O_CREAT mode applies only to a new file
os.fdopen(fd, "w").write(token)
' "${out}"
    )
}

# A cached app password dies with its cluster: a cluster recreated under the same name has a new Authentik. Mint
# a new one once, only when Authentik refuses the cached one (invalid_grant): any other failure, such as the gateway
# being down, keeps it, since each mint leaves another non-expiring credential.
status=0
request_token || status=$?
if (( status == 3 )) && [[ -n "${password_file}" && "${fresh}" == 0 ]]; then
    log "Authentik refused the cached app password for ${user}; minting a new one"
    authentik_admin app-password "${user}" "${password_file}"
    request_token || die "no token for ${user}"
elif (( status != 0 )); then
    die "no token for ${user}"
fi
log "token for ${user} written to ${out}"
