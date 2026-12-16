<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Authentik helpers for auth-on E2E on kind

These scripts help tests that launch Jobs with auth on: real OIDC users, and workload token exchange so Jobs run as
the `nemo-helix-jobs` ServiceAccount on behalf of the submitter. They build on the Authentik demo
(`contrib/auth/authentik`). The taskset-run E2E is their first consumer; its local guide is
[`e2e/k8s/authentik-taskset-runs.md`](../../authentik-taskset-runs.md).

## What's here

| File | Scope | What it does |
| --- | --- | --- |
| `lib.sh` | Generic | Sourced. The cluster, namespace, release, gateway URL and state-dir settings, plus `KUBECONFIG`. Helpers: `authentik_admin`, `gateway_keepalive`, `gateway_stop`, `log`, `die`. |
| `admin.py` | Generic | Authentik API calls with the bootstrap token: `app-password <user> <out>`, `set-email <user> <email>`, `token-validity <provider> <validity>`. Call it through `authentik_admin`, which keeps the token out of logs. |
| `user_token.sh` | Generic | `user_token.sh <user> <out>`: an OIDC access token for a demo user, written to a 0600 file. |
| `setup_taskset_runs.sh` | Taskset runs | The taskset-run layer: the builder, OpenSandbox, the evals values, and the builder's `system` secrets. Use it as the template for a new setup. |

Related helpers outside this folder:

- `contrib/auth/authentik/run.sh up k8s`: the kind cluster, Authentik, and the platform with auth and token exchange on.
- `e2e/k8s/scripts/unsigned_user_token.sh <email> <out>`: an unsigned JWT for the platform chart with
  `auth.allow_unsigned_jwt`. It doesn't need Authentik.
- `e2e/taskset_runs_driver.py`: `parse_job_pods`, `check_workload_identity` and `acts_for` check who any Job's pods
  ran as.

## Reuse for another test

1. **Add a values file**, `e2e/k8s/values/authentik-<feature>.yaml`, with your services' settings nested under
   `nemo-helix:` (the umbrella chart's subchart).
2. **Add a setup script** next to these, starting from this skeleton:

   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
   source "${SCRIPT_DIR}/lib.sh"
   cd "${REPO_ROOT}"

   # Cluster, Authentik and the platform.
   helm repo add authentik https://charts.goauthentik.io --force-update >/dev/null
   helm dependency build k8s/helm >/dev/null
   helm dependency build contrib/auth/authentik/helm >/dev/null
   gateway_stop  # an earlier gateway holds the port run.sh checks
   NHX_AUTHENTIK_K8S_CLUSTER_NAME="${CLUSTER}" contrib/auth/authentik/run.sh up k8s --runtime kind --image "<nhx-api image>"

   # Your layer. run.sh's upgrade drops earlier values, so always reapply them with --reuse-values.
   helm -n "${NAMESPACE}" upgrade "${RELEASE}" contrib/auth/authentik/helm --reuse-values \
       -f e2e/k8s/values/authentik-<feature>.yaml
   kubectl -n "${NAMESPACE}" rollout status deploy/nemo-helix-api --timeout=10m

   gateway_keepalive  # https://127.0.0.1:18082, restarted when the port-forward drops
   ```

3. **Mint a token and run the test:**

   ```bash
   state="${NHX_E2E_STATE_DIR:-${HOME}/.cache/nhx-e2e/${KIND_CLUSTER_NAME:-nhx-authentik-reuse}}"
   e2e/k8s/scripts/authentik/user_token.sh nemo-user "${state}/nemo-user.token"
   NHX_BASE_URL=https://127.0.0.1:18082 NHX_ACCESS_TOKEN="$(cat "${state}/nemo-user.token")" \
       NHX_CLIENT_SSL_CERT_FILE=contrib/auth/authentik/.generated/k8s/<cluster>/ca.crt uv run --frozen pytest <your test>
   ```

### Users

- `nemo-user`: a non-admin editor, the usual submitter.
- `nemo-setup`: the taskset overlay binds the platform-admin role directly to this OIDC subject so it can write
  the builder secrets in `system`. The shared demo does not grant it that role.

### Settings

- `KIND_CLUSTER_NAME`: the cluster. The default is `nhx-authentik-reuse`.
- `NHX_AUTHENTIK_K8S_GATEWAY_PORT`: the gateway port, for a second cluster next to the first. The default is `18082`.
- `NHX_E2E_STATE_DIR`: where app passwords and tokens go (0700). The default is `~/.cache/nhx-e2e/<cluster>`.

### Limits

- **Token exchange is always on.** The demo's own services authenticate through it. For auth on without exchange,
  use the platform chart with `e2e/k8s/values/auth-overlay.yaml`, `allow_unsigned_jwt` and `unsigned_user_token.sh`,
  as the nightly's `auth-on-exchange-false` row does.
- **Tokens last 1 hour by default.** That's Authentik's default for the `nemo-helix` client. For longer, have your
  setup run `authentik_admin token-validity nemo-helix hours=3` after its helm upgrade, as `setup_taskset_runs.sh`
  does. Keep it out of the shared demo blueprint, which the other demos and the auth-idp tests use.
- **Use one checkout per cluster.** `run.sh` keeps the cluster's secrets in that checkout's git-ignored
  `contrib/auth/authentik/.generated/`. The taskset guide's
  [Friction](../../authentik-taskset-runs.md#friction) section covers this and the other pitfalls.
- **In CI**, follow `.github/workflows/nightly-taskset-runs-e2e.yaml`: create the cluster first with its `ghcr.io` pull
  secret, then set `NHX_AUTHENTIK_K8S_REUSE_CLUSTER`, `_IMAGE_PULL_SECRET` and `_SKIP_IMAGE_LOAD`.
