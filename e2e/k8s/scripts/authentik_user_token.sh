#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Usage: authentik_user_token.sh <user> <out-file>
#
# Write a 1 h OIDC access token for an Authentik demo user to out-file (0600), through the gateway. Prints nothing
# secret. Run after setup_authentik_taskset_runs.sh, with the same KIND_CLUSTER_NAME and NHX_E2E_STATE_DIR.
#   nemo-setup  the demo's setup user, with its generated password (the platform admin once the setup has run)
#   any other   an app password, minted through the Authentik API and kept in NHX_E2E_STATE_DIR (minted again when
#               refused): the password grant rejects a user's own password

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=authentik_lib.sh
source "${SCRIPT_DIR}/authentik_lib.sh"

[[ $# -eq 2 ]] || die "usage: authentik_user_token.sh <user> <out-file>"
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

request_token() {
    (
        set -a
        # shellcheck disable=SC1091
        source "${GENERATED_DIR}/auth-idp-e2e.env"
        set +a
        if [[ -n "${password_file}" ]]; then password="$(cat "${password_file}")"; else password="${AUTHENTIK_SETUP_PASSWORD}"; fi
        curl -sS --cacert "${CLUSTER_DIR}/ca.crt" "${GATEWAY_URL}/application/o/token/" \
            -d grant_type=password -d client_id=nemo-helix \
            --data-urlencode "client_secret=${AUTHENTIK_SETUP_CLIENT_SECRET}" \
            -d username="${user}" --data-urlencode "password=${password}" -d scope="openid email groups"
    ) | python3 -c '
import json, os, sys
body = json.load(sys.stdin)
token = body.get("access_token")
if not token:
    print("token request failed: " + json.dumps({k: v for k, v in body.items() if "token" not in k}), file=sys.stderr)
    sys.exit(3 if body.get("error") == "invalid_grant" else 1)  # 3: Authentik refused the password
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)  # the O_CREAT mode applies only to a new file
os.fdopen(fd, "w").write(token)
' "${out}"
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
