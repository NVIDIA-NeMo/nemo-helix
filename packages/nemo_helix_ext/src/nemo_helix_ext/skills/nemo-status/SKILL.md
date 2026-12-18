---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-status
description: Read-only dashboard for NeMo Helix. Combines platform health, deployed agents, registered providers, and available models into a single view. Use over generic status checks for any NeMo Helix dashboard request.
preconditions:
  - nemo_cli_available
compatibility: nemo-helix >= 0.1.0; read-only CLI calls only; no state changes; safe under any sandbox (requires `lsof`, `curl`, and the `nemo` binary in `.venv` or on `PATH` — no Docker); works whether or not the agents plugin is installed (degrades gracefully).
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash Read
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Helix status

Single dashboard view of the running platform. Read-only. Never modifies state.

## Pre-flight

Confirm the CLI is installed (either in a source checkout's `.venv` or on `PATH` from `uv tool install`). If neither exists, route to `nemo-setup` and stop:

```bash
if [ -x .venv/bin/nemo ]; then
  NEMO_BIN=.venv/bin/nemo
elif command -v nemo >/dev/null 2>&1; then
  NEMO_BIN=$(command -v nemo)
else
  echo "CLI_MISSING"; exit 1
fi
echo "CLI_OK ($NEMO_BIN)"
```

## What you do

1. **Check platform up-status first; gate everything else on it.** Resolve the active CLI context and run the remote or local probe in **one shell call** so `NEMO_BIN`, `NEMO_PY`, `NHX_URL`, `NHX_DISPLAY_URL`, and `CA_ARGS` stay set across the check. `nemo setup` can connect to a remote cluster, so do not assume `localhost:8080`, and never echo raw `NHX_URL`:

```bash
# Honors NHX_BASE_URL, NHX_CURRENT_CONTEXT, and NHX_CLIENT_SSL_CERT_FILE.
# Resolves to http://localhost:8080 when there is no config file at the default path.
if [ -x .venv/bin/nemo ]; then
  NEMO_BIN=.venv/bin/nemo
elif command -v nemo >/dev/null 2>&1; then
  NEMO_BIN=$(command -v nemo)
else
  echo "CLI_MISSING"; exit 1
fi
NEMO_REAL=$NEMO_BIN
while [ -L "$NEMO_REAL" ]; do
  link=$(readlink "$NEMO_REAL")
  case "$link" in
    /*) NEMO_REAL=$link ;;
    *)  NEMO_REAL="$(dirname "$NEMO_REAL")/$link" ;;
  esac
done
NEMO_BIN_DIR=$(CDPATH= cd "$(dirname "$NEMO_REAL")" && pwd -P)
NEMO_PY="$NEMO_BIN_DIR/python"
[ -x "$NEMO_PY" ] || NEMO_PY="$NEMO_BIN_DIR/python3"
[ -x "$NEMO_PY" ] || { echo "CONFIG_ERROR (could not locate Python for $NEMO_BIN)"; exit 1; }
CTX_OUT=$("$NEMO_PY" -c '
import sys
from urllib.parse import urlsplit
from nemo_helix_ext.config.config import get_context
from nemo_helix_ext.config.urls import display_url
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
c = get_context().cluster
u = str(c.base_url).rstrip("/")
p = urlsplit(u)
if p.scheme == "http" and (p.username or p.password or p.query):
    print("INSECURE_URL_CREDENTIALS", file=sys.stderr)
    sys.exit(2)
ca = client_certificate_authority_from_env(c.certificate_authority) or ""
port = p.port or (443 if p.scheme == "https" else 80)
for v in (u, display_url(u), ca, (p.hostname or "").lower(), str(port)):
    print(v)
') || { echo "CONFIG_ERROR (see error above)"; exit 1; }
{
  IFS= read -r NHX_URL
  IFS= read -r NHX_DISPLAY_URL
  IFS= read -r NHX_CA
  IFS= read -r NHX_HOST
  IFS= read -r LOCAL_PORT
} <<EOF
$CTX_OUT
EOF
CA_ARGS=()
[ -n "$NHX_CA" ] && CA_ARGS=(--cacert "$NHX_CA")
echo "Platform: $NHX_DISPLAY_URL"

case "$NHX_HOST" in
  localhost|127.0.0.1|::1)
    # Local platform: two-step probe — lsof for ground truth, then curl for readiness.
    lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN >/dev/null 2>&1 || { echo "PLATFORM_DOWN (nothing on :$LOCAL_PORT)"; exit 1; }
    HTTP=$(printf 'url = "%s"\n' "$NHX_URL/health/ready" | curl -sS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K - -o /dev/null -w "%{http_code}" 2>/dev/null || echo "no-response")
    case "$HTTP" in
      200) echo "PLATFORM_UP (HTTP $HTTP)" ;;
      *)   echo "PLATFORM_WEDGED (listener present, /health/ready returned $HTTP)"; exit 1 ;;
    esac
    ;;
  *)
    # Remote platform: skip lsof; hosted deployments may expose /cluster-info or /status on ingress.
    UP=0
    for path in /health/ready /cluster-info /status; do
      code=$(printf 'url = "%s"\n' "$NHX_URL$path" | curl -sS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K - -o /dev/null -w "%{http_code}" 2>/dev/null || echo "no-response")
      [ "$code" = "200" ] && { echo "PLATFORM_UP (remote, $path HTTP 200)"; UP=1; break; }
      echo "$path $code"
    done
    [ "$UP" = "1" ] || { echo "REMOTE_UNREACHABLE ($NHX_DISPLAY_URL)"; exit 1; }
    ;;
esac
```

If this prints `CONFIG_ERROR`, the active context cannot be resolved (or an explicit `NHX_CONFIG_FILE` is missing, or an `http://` URL carries userinfo credentials). Report the error and stop. Do not probe localhost or suggest `nemo-setup`; suggest `nemo config view --all-contexts` and `nemo config use-context <name>`.

If it prints `REMOTE_UNREACHABLE`, report "remote platform unreachable" with `$NHX_DISPLAY_URL` and codes, then stop. Do not suggest `nemo-setup`: the user already configured this remote. Suggest checking network/VPN access and `nemo config view`.

If it prints `PLATFORM_DOWN` or `PLATFORM_WEDGED` for a local platform, report the state, suggest `nemo-setup` (for `PLATFORM_DOWN`), and stop. Do not run the other commands.

Do NOT use `nemo services status` or `nemo services ls` for this check. Both report stale "running" state from a held instance lock after the underlying process has died. `lsof` is ground truth for a local platform.

Only if the platform is up, run the remaining commands **in the same shell call** (or re-run the context block above so `NEMO_BIN`, `NHX_URL`, `NHX_DISPLAY_URL`, and `CA_ARGS` are set) to capture the other dashboard rows. The CLI commands use the active context automatically. A hosted platform may return `404` for `/status`; if so, omit the Services and Controllers rows instead of reporting them as failed:

```bash
printf 'url = "%s"\n' "$NHX_URL/status" | curl -fsS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K -
"$NEMO_BIN" agents deployments list 2>/dev/null
"$NEMO_BIN" inference providers list
"$NEMO_BIN" models list | head -10
```

The `/status` response is JSON; parse `services.ready`, `services.not_ready`, `controllers.healthy`, and `controllers.status` before rendering the summary block.

2. **Present one summary block.** Illustrative format (adapt fields to whatever the CLI returns; do not invent ones the commands above did not produce):

```
NeMo Helix status

Platform:    running (<NHX_DISPLAY_URL>)
Services:    <ready_count> ready, <not_ready_count> not ready
Controllers: healthy
Agents:      <count>
  <name1> active
  <name2> stopped
Providers:
  <name1> available
Models (10):
  <model1>
  <model2>
```

Use the actual counts and names. If a section is empty, say "none."

3. **Offer drill-downs.** End with: "Tell me which agent, provider, or model to inspect, or say `logs` to tail platform logs."

For drill-downs:

| Drill-down | Command |
|---|---|
| Agent details | `"$NEMO_BIN" agents get <name>` |
| Provider details | `"$NEMO_BIN" inference providers get <name>` |
| Model details | `"$NEMO_BIN" models get <name>` |
| Recent logs | `"$NEMO_BIN" services logs -n 50` |
| Log file path | `"$NEMO_BIN" services logs --path` |
| Known service instances on this host | `"$NEMO_BIN" services ls` (advisory — see gotcha on stale locks) |

## Verification

Status is itself a verification: the commands together prove the platform is reachable, Helix services/controllers are healthy, the agents plugin is loaded (or not), the provider is registered, and at least one model has been discovered. If any command returns an error, surface it in the summary block rather than hiding it.

## If verification fails

| Symptom | Cause | Recovery |
|---|---|---|
| `PLATFORM_DOWN` from probe | Nothing bound to the configured local port (`$LOCAL_PORT`) | Route to `nemo-setup`; do not run the other three commands |
| `PLATFORM_WEDGED` from probe | Listener exists, but `/health/ready` is not returning 200 — likely a crashed, partially-started, or not-ready platform | Tail `"$NEMO_BIN" services logs -n 100` and surface the error. Common cause is a stale instance lock; the user can clear it with `nemo services stop --force` then re-run `nemo services run`. |
| `"$NEMO_BIN" services ls` shows stopped rows with `-` for PID/address | Stopped instance directory on disk (logs may remain) | Run `"$NEMO_BIN" services ls --all` for the full list. Remove with `"$NEMO_BIN" services prune` or `"$NEMO_BIN" services rm <scope>`. Cross-check liveness with `lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN`. |
| `agents deployments list` returns "no such command" | Agents plugin not installed | Note in the summary: "Agents: plugin not installed"; do not fail the dashboard |
| `inference providers list` empty | Provider not registered | Route to `nemo-setup` to register an inference provider |
| `models list` empty for more than 60s after setup | Model discovery still running | Re-run after 30s; report the wait time |
| `nemo --version` exits nonzero | CLI broken or partial install | Route to `nemo-setup` to verify or reinstall the CLI |

## Gotchas

- **Read-only means read-only.** Never run `create`, `delete`, `stop`, or any state-changing command from this skill, even if the dashboard suggests something is broken. Route to `nemo-setup` or `nemo-teardown` for state changes.
- **`agents deployments list` requires the agents plugin.** If it returns "no such command", the user has not installed the agents plugin yet; note that explicitly rather than failing silently.
- **`"$NEMO_BIN" services ls` defaults to running instances only.** Use `"$NEMO_BIN" services ls --all` to see stopped instance directories that still have logs on disk. Remove them with `"$NEMO_BIN" services prune` or `"$NEMO_BIN" services rm <scope>`. For liveness, cross-check against `lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN`.
- **Status is a snapshot.** A model still discovering will show as missing. Re-run after 30 seconds if the user just finished setup.
- **Resolve `NEMO_BIN` per shell call.** Bash sessions do not carry venv activation across calls, and global `uv tool install` users have no `.venv`. Resolve `.venv/bin/nemo` first and fall back to `command -v nemo`.
