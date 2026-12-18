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

Resolve the effective platform URL, its redacted display form, and any configured CA bundle from the CLI's own Python environment — honoring `NHX_BASE_URL`, `NHX_CURRENT_CONTEXT`, `NHX_CONFIG_FILE`, and `NHX_CLIENT_SSL_CERT_FILE` (environment CA takes precedence over the saved context CA, matching the CLI client). Keep `NHX_URL` internal and echo only `NHX_DISPLAY_URL` so URL credentials never appear in tool output. Missing default config files resolve to `http://localhost:8080`; a missing file explicitly named by `NHX_CONFIG_FILE` stops with `CONFIG_ERROR`:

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
NHX_URL=$("$NEMO_PY" -c '
from nemo_helix_ext.config.config import get_context
print(str(get_context().cluster.base_url).rstrip("/"))
') || { echo "CONFIG_ERROR (see error above)"; exit 1; }
NHX_DISPLAY_URL=$("$NEMO_PY" -c '
import sys
from nemo_helix_ext.config.urls import display_url
print(display_url(sys.argv[1]))
' "$NHX_URL")
NHX_CA=$("$NEMO_PY" -c '
from nemo_helix_ext.config.config import get_context
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
print(client_certificate_authority_from_env(get_context().cluster.certificate_authority) or "")
')
CA_ARGS=()
[ -n "$NHX_CA" ] && CA_ARGS=(--cacert "$NHX_CA")
echo "Platform: $NHX_DISPLAY_URL"
```

Run Steps 2 and 3 in the same shell session (or re-resolve `NEMO_BIN`, `NEMO_PY`, `NHX_URL`, `NHX_DISPLAY_URL`, and `CA_ARGS` in the probe call).

- **Config error**: if this prints `CONFIG_ERROR`, stop and show the error. Suggest `"$NEMO_BIN" config view --all-contexts` and `"$NEMO_BIN" config use-context <name>` (or fixing `NHX_CONFIG_FILE`).
- **Remote platform** (host in `"$NHX_URL"` is not `localhost`, `127.0.0.1`, or `::1`): probe `"$NHX_URL/health/ready"` and `"$NHX_URL/cluster-info"` using `"${CA_ARGS[@]}"`, reporting only `"$NHX_DISPLAY_URL"`. Do **not** start local services or overwrite `NHX_BASE_URL` with `localhost`.
  - If reachable (`200`), skip Step 3 and continue to Step 4 to check providers/models (or configure them against the remote with `"$NEMO_BIN" setup --auto --no-start-services`).
  - If unreachable, report `"$NHX_DISPLAY_URL"` and status codes and stop. Suggest checking VPN/network access, `nemo auth login` / `NHX_ACCESS_TOKEN`, or switching contexts with `nemo config view --all-contexts` and `nemo config use-context <name>`. Only switch to local if the user explicitly asks (`nemo config set --base-url http://localhost:8080` or `nemo --base-url http://localhost:8080 setup`).

## Step 3 — Check and start local services (with sandbox bind probe)

For a local `"$NHX_URL"`, check ground truth on its configured port (falling back to 80 for `http` / 443 for `https` when no explicit port is in the URL) and check for any other running `nemo services` process on this host before starting a new instance (do **not** rely on `nemo services status` or `nemo services ls` as an up-check — both can report stale running state from a held lock after the process exits):

```bash
LOCAL_PORT=$("$NEMO_PY" -c 'import sys; from urllib.parse import urlsplit; u = urlsplit(sys.argv[1]); print(u.port or (443 if u.scheme == "https" else 80))' "$NHX_URL")
EXPLICIT_PORT=$("$NEMO_PY" -c 'import sys; from urllib.parse import urlsplit; print(urlsplit(sys.argv[1]).port or "")' "$NHX_URL")
HTTP_OK=$(curl -fsS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" "$NHX_URL/health/ready" >/dev/null 2>&1 && echo yes || echo no)
if command -v lsof >/dev/null 2>&1; then
  LISTENING=$(lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN >/dev/null 2>&1 && echo yes || echo no)
else
  LISTENING=unknown
fi
OTHER_PROCS=$(ps -eo pid=,args= 2>/dev/null | grep -E "[n]emo services (run|start)" || true)
echo "HTTP_OK=$HTTP_OK LISTENING=$LISTENING PORT=$LOCAL_PORT"
[ -n "$OTHER_PROCS" ] && printf "OTHER_NEMO_SERVICES:\n%s\n" "$OTHER_PROCS"
```

- **`HTTP_OK=yes`**: platform is already up and ready; skip startup and continue to Step 4 (use `--no-start-services` there so the running platform is not restarted).
- **`LISTENING=yes` and `HTTP_OK=no`**: something is bound to `"$LOCAL_PORT"`, but `/health/ready` failed. Do not start a second instance. Inspect `"$NEMO_BIN" services logs -n 50` or route to `nemo-status`.
- **`HTTP_OK=no` and `OTHER_NEMO_SERVICES` is non-empty**: another NeMo instance is already running on this host (possibly on another port) sharing `~/.local/share/nemo`. Stop and ask the user whether to keep that instance, stop it first, or run an isolated instance with a separate port and `NHX_DATA_DIR`.
- **`HTTP_OK=no`, `LISTENING=no` or `LISTENING=unknown` (`lsof` unavailable), and no `OTHER_NEMO_SERVICES`**: probe whether this shell is allowed to bind a listening socket before starting services. If `LISTENING=unknown`, note that `lsof` is not installed so an existing non-NeMo listener on `"$LOCAL_PORT"` is not misdiagnosed:

```bash
"$NEMO_PY" -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1); s.close(); print('LISTEN_OK')" 2>&1 | tail -1
```

- **`PermissionError: [Errno 1] Operation not permitted`** (for example inside the macOS Seatbelt sandbox): stop immediately. Do not retry on other ports or bypass the sandbox. Ask the user to either:
  1. Run `nemo setup` (first time) or `nemo services start` (already configured) in their own terminal, then tell you once `curl -sf "$NHX_DISPLAY_URL/health/ready"` answers; or
  2. Point at an existing remote platform via `nemo config use-context <name>` / `NHX_BASE_URL`.
- **`LISTEN_OK`**:
  - Note that Docker is required for the default local operating mode (`nemo setup --start-services` / `nemo services start`) because deployments default to the Docker executor and Intake provisions local ClickHouse when `NHX_INTAKE_CLICKHOUSE_URL` is unset.
  - If `EXPLICIT_PORT` is empty (a portless local URL such as `http://localhost`), stop and ask the user to configure an explicit local port (for example `"$NEMO_BIN" config set --base-url http://localhost:8080`) so the listener port and CLI startup target agree.
  - Start local services on `"$LOCAL_PORT"` **before** moving to Step 4 so provider and model checks run against a live platform:
    ```bash
    "$NEMO_BIN" services start --port "$LOCAL_PORT"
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

Re-resolve `"$NHX_URL"`, `"$NHX_DISPLAY_URL"`, and `"$NHX_CA"` after setup or any context switch so probes match the CLI's active context and trust settings, then confirm readiness (`/health/ready` or, for hosted remotes, `/cluster-info`), provider registration, and model discovery in the target workspace before reporting setup complete:

```bash
NHX_URL=$("$NEMO_PY" -c 'from nemo_helix_ext.config.config import get_context; print(str(get_context().cluster.base_url).rstrip("/"))')
NHX_DISPLAY_URL=$("$NEMO_PY" -c 'import sys; from nemo_helix_ext.config.urls import display_url; print(display_url(sys.argv[1]))' "$NHX_URL")
NHX_CA=$("$NEMO_PY" -c 'from nemo_helix_ext.config.config import get_context; from nemo_helix_plugin.client.tls import client_certificate_authority_from_env; print(client_certificate_authority_from_env(get_context().cluster.certificate_authority) or "")')
CA_ARGS=()
[ -n "$NHX_CA" ] && CA_ARGS=(--cacert "$NHX_CA")
for path in /health/ready /cluster-info; do
  code=$(curl -sS --connect-timeout 2 --max-time 5 "${CA_ARGS[@]}" "$NHX_URL$path" -o /dev/null -w "%{http_code}" 2>/dev/null || echo "no-response")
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
