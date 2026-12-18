---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-setup
description: Verify NeMo Helix installation, check sandbox socket-bind capability, start or reconnect services, and run or re-run nemo setup to register an inference provider and default models. Use when installing, bootstrapping, starting an unreachable platform, adding a provider, or diagnosing setup and startup failures. Install itself stays CLI-only.
compatibility: nemo-helix >= 0.1.0; read-only CLI and health checks are sandbox-safe; starting local services requires listening sockets (blocked in macOS sandbox) and Docker for the default deployments executor and local ClickHouse.
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash Read
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Helix setup

Verify whether NeMo Helix is installed, reachable, and configured with an inference provider and verified default models. Start local services or run idempotent `nemo setup` when the shell allows it; when installation or host permissions are missing, give the user the exact CLI commands and stop.

**Install is CLI-only.** Never run `pip install`, `uv pip install`, `uv tool install`, or `make bootstrap` on the user's behalf inside a coding-agent sandbox. Verify what is present, surface the exact install command if the CLI is missing, and wait for the user to run it.

## Step 1 — Check the CLI

Resolve `NEMO_BIN` from a source checkout's `.venv` or `PATH` (for global `uv tool install`):

```bash
if [ -x .venv/bin/nemo ]; then
  NEMO_BIN=.venv/bin/nemo
elif command -v nemo >/dev/null 2>&1; then
  NEMO_BIN=$(command -v nemo)
else
  echo "CLI_MISSING"
fi
[ -n "${NEMO_BIN:-}" ] && "$NEMO_BIN" --version
```

If `CLI_MISSING` or `--version` fails, stop and give the user the install path that matches their environment:

- **Published install from PyPI** (recommended outside the `nemo-helix` repo; requires Python 3.12–3.14, or 3.12–3.13 for local Compass analysis):
  ```bash
  uv tool install "nemo-helix[all]"
  uv tool update-shell
  # Restart your shell, then run:
  nemo setup
  ```
- **Source checkout** (inside the `nemo-helix` repo):
  ```bash
  mise trust
  make bootstrap
  # Inside the dev shell, run:
  nemo setup
  ```
  See `SETUP.md` at the repository root for Mise/toolchain options, data-directory layout, manual service groups, and DB reset procedures.

Do not continue past Step 1 until `"$NEMO_BIN" --version` succeeds.

## Step 2 — Resolve active context (never clobber a remote)

Resolve the effective platform URL, its redacted display form, CA bundle (`NHX_CLIENT_SSL_CERT_FILE` takes precedence over the saved context CA, matching the CLI client), listener parts, and any persisted `local_services.data_dir` in a single Python call — keeping `NHX_URL` out of process arguments and tool output. Stop immediately if an `http://` URL contains userinfo credentials (`INSECURE_URL_CREDENTIALS`) or if an explicit `NHX_CONFIG_FILE` is missing (`CONFIG_ERROR`):

```bash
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
from nemo_helix_ext.config.config import Config, get_context
from nemo_helix_ext.config.urls import display_url
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
ctx = get_context()
u = str(ctx.cluster.base_url).rstrip("/")
p = urlsplit(u)
if p.scheme == "http" and (p.username or p.password or p.query):
    print("INSECURE_URL_CREDENTIALS", file=sys.stderr)
    sys.exit(2)
ca = client_certificate_authority_from_env(ctx.cluster.certificate_authority) or ""
local_cfg = Config.load().get_config_file().local_services
saved_data_dir = (local_cfg.data_dir or "") if local_cfg else ""
port = p.port or (443 if p.scheme == "https" else 80)
for v in (u, display_url(u), ca, p.scheme, (p.hostname or "").lower(), str(port), str(p.port or ""), p.path, saved_data_dir):
    print(v)
') || { echo "CONFIG_ERROR (see error above)"; exit 1; }
{
  IFS= read -r NHX_URL
  IFS= read -r NHX_DISPLAY_URL
  IFS= read -r NHX_CA
  IFS= read -r NHX_SCHEME
  IFS= read -r NHX_HOST
  IFS= read -r LOCAL_PORT
  IFS= read -r EXPLICIT_PORT
  IFS= read -r NHX_PATH
  IFS= read -r SAVED_DATA_DIR
} <<EOF
$CTX_OUT
EOF
CA_ARGS=()
[ -n "$NHX_CA" ] && CA_ARGS=(--cacert "$NHX_CA")
echo "Platform: $NHX_DISPLAY_URL"
```

Run Steps 2 and 3 in the same shell session (or re-run the block above before probing). Pass URLs to `curl` via stdin (`curl -K -`) so URL credentials never appear in process arguments.

- **Insecure URL credentials**: if `INSECURE_URL_CREDENTIALS` was printed, stop without sending any request or modifying config, and ask the user to switch to an HTTPS context.
- **Config error**: if this prints `CONFIG_ERROR`, stop and show the error. Suggest `"$NEMO_BIN" config view --all-contexts` and `"$NEMO_BIN" config use-context <name>` (or fixing `NHX_CONFIG_FILE`).
- **Remote platform** (`NHX_HOST` is not `localhost`, `127.0.0.1`, or `::1`): probe `/health/ready`, `/cluster-info`, and `/status` via `curl -K -` with `"${CA_ARGS[@]}"`, reporting only `"$NHX_DISPLAY_URL"`. Do **not** start local services or overwrite `NHX_BASE_URL` with `localhost`:
  ```bash
  for path in /health/ready /cluster-info /status; do
    code=$(printf 'url = "%s"\n' "$NHX_URL$path" | curl -sS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K - -o /dev/null -w "%{http_code}" 2>/dev/null || echo "no-response")
    [ "$code" = "200" ] && { echo "PLATFORM_UP ($NHX_DISPLAY_URL$path HTTP 200)"; break; }
    echo "$NHX_DISPLAY_URL$path returned $code"
  done
  ```
  - If reachable (`200`), skip Step 3 and continue to Step 4 to check providers/models (or configure them against the remote with `"$NEMO_BIN" setup --auto --no-start-services`).
  - If unreachable, report `"$NHX_DISPLAY_URL"` and status codes and stop. Suggest checking VPN/network access, `nemo auth login` / `NHX_ACCESS_TOKEN`, or switching contexts with `nemo config view --all-contexts` and `nemo config use-context <name>`. Only switch to local if the user explicitly asks (`nemo config set --base-url http://localhost:8080` or `nemo --base-url http://localhost:8080 setup`).

## Step 3 — Check and start local services (with sandbox bind probe)

For a local `"$NHX_URL"`, check ground truth on `"$LOCAL_PORT"` and check for any other running `nemo services` process (printing only PID, user, and executable name — never process arguments) before starting a new instance. Do **not** rely on `nemo services status` or `nemo services ls` as an up-check — both can report stale running state from a held lock after the process exits:

```bash
HTTP_OK=$(printf 'url = "%s"\n' "$NHX_URL/health/ready" | curl -fsS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K - >/dev/null 2>&1 && echo yes || echo no)
if command -v lsof >/dev/null 2>&1; then
  LISTENING=$(lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN >/dev/null 2>&1 && echo yes || echo no)
else
  LISTENING=unknown
fi
OTHER_PROCS=$(ps -eo pid=,user=,comm=,args= 2>/dev/null | awk '$0 ~ /[n]emo services (run|start)|[n]emo-platform run/ {print $1, $2, $3}')
echo "HTTP_OK=$HTTP_OK LISTENING=$LISTENING PORT=$LOCAL_PORT"
[ "$HTTP_OK" = "no" ] && [ -n "$OTHER_PROCS" ] && printf "OTHER_NEMO_SERVICES (pid user comm):\n%s\n" "$OTHER_PROCS"
```

- **`HTTP_OK=yes`**: platform is already up and ready; skip startup and continue to Step 4 (use `--no-start-services` there so the running platform is not restarted).
- **`LISTENING=yes` and `HTTP_OK=no`**: something is bound to `"$LOCAL_PORT"`, but `/health/ready` failed. Do not start a second instance. Inspect `"$NEMO_BIN" services logs -n 50` or route to `nemo-status`.
- **`HTTP_OK=no` and `OTHER_NEMO_SERVICES` is non-empty**: another NeMo instance is already running on this host (possibly on another port) sharing `~/.local/share/nemo`. Stop and ask the user whether to keep that instance, stop it first, or run an isolated instance with a separate port and `NHX_DATA_DIR`.
- **`HTTP_OK=no`, `LISTENING=no` or `LISTENING=unknown` (`lsof` unavailable), and no `OTHER_NEMO_SERVICES`**:
  - Validate the listener target first: `nemo services start` serves plain HTTP on IPv4 loopback (`127.0.0.1`) at root paths. If `NHX_SCHEME` is `https`, `NHX_HOST` is `::1`, `EXPLICIT_PORT` is empty, or `NHX_PATH` has a non-root prefix (such as `/proxy`), stop and ask the user how that TLS, IPv6, portless, or prefixed endpoint is hosted (or ask them to switch to an explicit root HTTP URL such as `http://localhost:8080`) rather than launching a mismatched listener.
  - Probe whether this shell is allowed to bind a listening socket before starting services. If `LISTENING=unknown`, note that `lsof` is not installed so an existing non-NeMo listener on `"$LOCAL_PORT"` is not misdiagnosed:

```bash
"$NEMO_PY" -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1); s.close(); print('LISTEN_OK')" 2>&1 | tail -1
```

- **`PermissionError: [Errno 1] Operation not permitted`** (for example inside the macOS Seatbelt sandbox): stop immediately. Do not retry on other ports or bypass the sandbox. Ask the user to either:
  1. Run `nemo setup` (first time, or whenever `local_services.data_dir` should be reused automatically) or `nemo services start --port "$LOCAL_PORT"` (prefixing `NHX_DATA_DIR="$SAVED_DATA_DIR"` whenever `SAVED_DATA_DIR` is non-empty and `NHX_DATA_DIR` is unset so the saved data directory is reopened instead of a fresh default store) in their own terminal, then tell you once `curl -sf "$NHX_DISPLAY_URL/health/ready"` answers; or
  2. Point at an existing remote platform via `nemo config use-context <name>` / `NHX_BASE_URL`.
- **`LISTEN_OK`**:
  - Note that Docker is required for the default local operating mode (`nemo setup --start-services` / `nemo services start`) because deployments default to the Docker executor and Intake provisions local ClickHouse when `NHX_INTAKE_CLICKHOUSE_URL` is unset.
  - Preserve any persisted `local_services.data_dir` when `NHX_DATA_DIR` is unset, and start local services on `"$LOCAL_PORT"` **before** moving to Step 4 so provider and model checks run against the intended live store:
    ```bash
    if [ -z "${NHX_DATA_DIR:-}" ] && [ -n "$SAVED_DATA_DIR" ]; then
      NHX_DATA_DIR="$SAVED_DATA_DIR" "$NEMO_BIN" services start --port "$LOCAL_PORT"
    else
      "$NEMO_BIN" services start --port "$LOCAL_PORT"
    fi
    ```

## Step 4 — Register provider, select verified models, and install skills

With the platform running (either already ready or started in Step 3), check whether a provider and models are already configured in the target workspace (use the active workspace by default; if targeting a different workspace with `--workspace <name>`, pass `--workspace <name>` to both checks below before running `--auto`):

```bash
"$NEMO_BIN" inference providers list
"$NEMO_BIN" models list
```

Re-running `nemo setup` (including `nemo setup --resume`) is a **write-capable retry**, not a checkpointed resume: in `--auto` mode it updates any existing provider secret and upserts the matching provider from the current shell environment's API key rather than skipping them. Before re-running `--auto` against a shared or already-configured workspace, confirm against the target workspace's provider list above whether you intend to keep existing credentials (skip re-running `--auto` if a working provider is already listed) or intentionally replace them from the current environment.

- **Interactive setup (recommended in a user terminal):**
  ```bash
  nemo setup
  ```
  Walks through local startup or remote connection, registers an inference provider, discovers and tests models, installs coding-agent skills, and optionally creates a `sample` workspace with a Fabric email security agent.

- **Non-interactive setup (automation, CI, or agent shell with a provider API key already exported):**
  Requires one of `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, or `NEMO_DEFAULT_INFERENCE_KEY` (**when `NEMO_DEFAULT_INFERENCE_KEY` is the only exported key, `--inference-base-url` or `NEMO_DEFAULT_INFERENCE_BASE_URL` is required** so `--auto` can identify the provider). Never ask the user to paste an API key into chat. Omit `--workspace` so setup inherits the active CLI context workspace (`NHX_WORKSPACE` or `nemo config use-context`, defaulting to `default` only when none is set); pass `--workspace <name>` only when targeting a different workspace explicitly, and pass that same `--workspace <name>` in both the pre-write check above and Step 5 verification. Because the platform is already running from Step 3 (or is remote), pass `--no-start-services` so a ready platform is not restarted:
  ```bash
  "$NEMO_BIN" setup --auto --no-start-services --install-skills
  ```
  Pass `--start-services` only if you intentionally want `nemo setup` to restart local services (for example, to pick up newly installed plugins).

- **Model selection (verified Nemotron defaults):**
  - On the first run, leave `NEMO_DEFAULT_MODEL` and `NEMO_FAST_MODEL` unset so `nemo setup` probes discovered chat models with a chat request and a full 1024-token tool round trip. Against NVIDIA Build, this filters out models that fail tool calling (such as Llama 3.1 Nemotron Ultra 253B and Llama 3.3 Nemotron Super 49B) and selects verified Nemotron 3.5 defaults (such as `default/nvidia-nemotron-3-5-super-vl-120b-a12b` and `default/nvidia-nemotron-3-5-lightning-30b-a3b`).
  - To pin a model on a later run, use its hyphenated Helix entity ID from `nemo models list` (for example `default/nvidia-nemotron-3-5-super-vl-120b-a12b`), not the upstream slash-with-dots catalog name. You can also persist choices with `"$NEMO_BIN" config set --default-model <workspace>/<entity-id> --fast-model <workspace>/<entity-id>`.

- **Install or refresh skills on demand:**
  ```bash
  "$NEMO_BIN" skills install --agent claude
  ```
  Replace `claude` with `cursor`, `codex`, or `opencode`, or use `--path <dir>` for another Agent Skills harness.

## Step 5 — Verify

Re-resolve `"$NHX_URL"`, `"$NHX_DISPLAY_URL"`, and `"$NHX_CA"` after setup or any context switch (re-checking for plain-HTTP URL credentials and passing URLs via `curl -K -` stdin), then confirm readiness (`/health/ready`, `/cluster-info`, or `/status`), provider registration, and model discovery in the target workspace before reporting setup complete:

```bash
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
print(u); print(display_url(u)); print(client_certificate_authority_from_env(c.certificate_authority) or "")
') || { echo "CONFIG_ERROR (see error above)"; exit 1; }
{ IFS= read -r NHX_URL; IFS= read -r NHX_DISPLAY_URL; IFS= read -r NHX_CA; } <<EOF
$CTX_OUT
EOF
CA_ARGS=()
[ -n "$NHX_CA" ] && CA_ARGS=(--cacert "$NHX_CA")
for path in /health/ready /cluster-info /status; do
  code=$(printf 'url = "%s"\n' "$NHX_URL$path" | curl -sS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" -K - -o /dev/null -w "%{http_code}" 2>/dev/null || echo "no-response")
  [ "$code" = "200" ] && { echo "PLATFORM_UP ($NHX_DISPLAY_URL$path HTTP 200)"; break; }
  echo "$NHX_DISPLAY_URL$path returned $code"
done
"$NEMO_BIN" inference providers list
"$NEMO_BIN" models list
```

Report the redacted platform URL (`$NHX_DISPLAY_URL`), registered provider(s), and active default/fast models. If the user wants to build a new agent next, hand off to `nemo-build-agent` (LangChain Deep Agents via Fabric) or `nemo-skill-selection`.

## Common failures

| Symptom | Cause | Recovery |
|---|---|---|
| `Not permitted to listen on ...` | Shell sandbox denies listening sockets | Stop and ask the user to start `nemo setup` / `nemo services start` outside the sandbox or target a remote context |
| Docker daemon not available | Default local deployments executor or Intake ClickHouse needs Docker | Start Docker and retry, or see `docs/get-started/local-docker-and-executors.mdx` for subprocess/non-deployment configs |
| Port 8080 already in use | Existing local instance or another process holds `:8080` | Inspect with `lsof -iTCP:8080 -sTCP:LISTEN` and `nemo services ls --all`; stop stale local instances with `nemo services stop` |
| HTTP 422 on first `nemo chat` or `nemo agents invoke` | Upstream slash-with-dots model name reached the gateway (often from a stale `NEMO_DEFAULT_MODEL`) | Pick a hyphenated entity ID from `nemo models list` and update via `nemo config set --default-model ...` or the `inference` skill |
| `agents` plugin or Deep Agents harness missing | Optional `nemo-agents-plugin` extra not installed | Route to `nemo-build-agent` or `nemo-agent-config` for the exact install command matching tool vs. venv vs. source checkout; never mutate a `uv tool` env with `uv pip install` |
| Source checkout needs DB/ClickHouse wipe or custom service subset | Local dev state reset or minimal service group | Follow `SETUP.md` at the repository root |
