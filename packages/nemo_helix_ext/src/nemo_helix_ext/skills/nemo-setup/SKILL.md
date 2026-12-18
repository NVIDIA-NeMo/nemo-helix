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

Check for `nemo` on `PATH` or in a source checkout's `.venv`:

```bash
if command -v nemo >/dev/null 2>&1; then
  NEMO_BIN=$(command -v nemo)
elif [ -x .venv/bin/nemo ]; then
  NEMO_BIN=.venv/bin/nemo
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

Do not continue past Step 1 until `nemo --version` succeeds.

## Step 2 — Resolve active context (never clobber a remote)

Check which platform the active CLI context points at before probing localhost:

```bash
"$NEMO_BIN" config view --output-format json
```

- **Remote platform** (base URL host is not `localhost`, `127.0.0.1`, or `::1`): probe `<base_url>/health/ready` and `<base_url>/cluster-info` directly. Do **not** start local services or overwrite `NHX_BASE_URL` with `localhost`.
  - If reachable (`200`), skip Step 3 and continue to Step 4 to check providers/models (or configure them against the remote with `nemo setup --auto --no-start-services`).
  - If unreachable, report the URL and status codes and stop. Suggest checking VPN/network access, `nemo auth login` / `NHX_ACCESS_TOKEN`, or switching contexts with `nemo config view --all-contexts` and `nemo config use-context <name>`. Only switch to local if the user explicitly asks (`nemo config set --base-url http://localhost:8080` or `nemo --base-url http://localhost:8080 setup`).
- **Config error**: report the error and stop; suggest `nemo config view --all-contexts` and `nemo config use-context <name>`.

## Step 3 — Check local services and sandbox bind capability

For a local target, check ground truth with `lsof` and `/health/ready` (do **not** rely on `nemo services status` or `nemo services ls` as an up-check — both can report stale running state from a held lock after the process exits):

```bash
: "${NHX_BASE_URL:=http://localhost:8080}"
LOCAL_PORT=$(python3 -c 'import sys; from urllib.parse import urlsplit; print(urlsplit(sys.argv[1]).port or 8080)' "$NHX_BASE_URL")
lsof -iTCP:"$LOCAL_PORT" -sTCP:LISTEN >/dev/null 2>&1 \
  && curl -fsS --connect-timeout 2 --max-time 5 "$NHX_BASE_URL/health/ready" >/dev/null \
  && echo "PLATFORM_UP" || echo "PLATFORM_NOT_READY"
```

- **`PLATFORM_UP`**: skip startup and continue to Step 4.
- **Listener present, `/health/ready` failing**: do not start a second instance. Inspect `"$NEMO_BIN" services logs -n 50` or route to `nemo-status`.
- **Nothing listening**: probe whether this shell is allowed to bind a listening socket before starting services:

```bash
python3 -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1); s.close(); print('LISTEN_OK')" 2>&1 | tail -1
```

- **`PermissionError: [Errno 1] Operation not permitted`** (for example inside the macOS Seatbelt sandbox): stop immediately. Do not retry on other ports or bypass the sandbox. Ask the user to either:
  1. Run `nemo setup` (first time) or `nemo services start` (already configured) in their own terminal, then tell you once `curl -sf http://localhost:8080/health/ready` answers; or
  2. Point at an existing remote platform via `nemo config use-context <name>` / `NHX_BASE_URL`.
- **`LISTEN_OK`**:
  - Note that Docker is required for the default local operating mode (`nemo setup --start-services` / `nemo services start`) because deployments default to the Docker executor and Intake provisions local ClickHouse when `NHX_INTAKE_CLICKHOUSE_URL` is unset.
  - If the platform was already configured earlier and only needs to be started:
    ```bash
    nemo services start
    ```
  - Otherwise proceed to Step 4 to start services and configure the provider in one pass.

## Step 4 — Register provider, select verified models, and install skills

Check whether a provider and models are already configured:

```bash
"$NEMO_BIN" inference providers list
"$NEMO_BIN" models list
```

`nemo setup` is idempotent — it skips already-configured secrets, providers, and deployments, and can be re-run to add a provider, resume an interrupted run (`nemo setup --resume`), or refresh skills.

- **Interactive setup (recommended in a user terminal):**
  ```bash
  nemo setup
  ```
  Walks through local startup or remote connection, registers an inference provider, discovers and tests models, installs coding-agent skills, and optionally creates a `sample` workspace with a Fabric email security agent.

- **Non-interactive setup (automation, CI, or agent shell with a provider API key already exported):**
  Requires one of `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, or `NEMO_DEFAULT_INFERENCE_KEY` (with optional `--inference-base-url`). Never ask the user to paste an API key into chat.
  ```bash
  nemo setup --auto --workspace default --start-services --install-skills
  ```
  For a remote platform that is already running:
  ```bash
  nemo setup --auto --workspace default --no-start-services
  ```

- **Model selection (verified Nemotron defaults):**
  - On the first run, leave `NEMO_DEFAULT_MODEL` and `NEMO_FAST_MODEL` unset so `nemo setup` probes discovered chat models with a chat request and a full 1024-token tool round trip. Against NVIDIA Build, this filters out models that fail tool calling (such as Llama 3.1 Nemotron Ultra 253B and Llama 3.3 Nemotron Super 49B) and selects verified Nemotron 3.5 defaults (such as `default/nvidia-nemotron-3-5-super-vl-120b-a12b` and `default/nvidia-nemotron-3-5-lightning-30b-a3b`).
  - To pin a model on a later run, use its hyphenated Helix entity ID from `nemo models list` (for example `default/nvidia-nemotron-3-5-super-vl-120b-a12b`), not the upstream slash-with-dots catalog name. You can also persist choices with `nemo config set --default-model <workspace>/<entity-id> --fast-model <workspace>/<entity-id>`.

- **Install or refresh skills on demand:**
  ```bash
  nemo skills install --agent claude
  ```
  Replace `claude` with `cursor`, `codex`, or `opencode`, or use `--path <dir>` for another Agent Skills harness.

## Step 5 — Verify

Confirm readiness, provider registration, and model discovery before reporting setup complete:

```bash
: "${NHX_BASE_URL:=http://localhost:8080}"
curl -fsS --connect-timeout 2 --max-time 5 "$NHX_BASE_URL/health/ready"
"$NEMO_BIN" inference providers list
"$NEMO_BIN" models list
```

Report the platform URL, registered provider(s), and active default/fast models. If the user wants to build a new agent next, hand off to `nemo-build-agent` (LangChain Deep Agents via Fabric) or `nemo-skill-selection`.

## Common failures

| Symptom | Cause | Recovery |
|---|---|---|
| `Not permitted to listen on ...` | Shell sandbox denies listening sockets | Stop and ask the user to start `nemo setup` / `nemo services start` outside the sandbox or target a remote context |
| Docker daemon not available | Default local deployments executor or Intake ClickHouse needs Docker | Start Docker and retry, or see `docs/get-started/local-docker-and-executors.mdx` for subprocess/non-deployment configs |
| Port 8080 already in use | Existing local instance or another process holds `:8080` | Inspect with `lsof -iTCP:8080 -sTCP:LISTEN` and `nemo services ls --all`; stop stale local instances with `nemo services stop` |
| HTTP 422 on first `nemo chat` or `nemo agents invoke` | Upstream slash-with-dots model name reached the gateway (often from a stale `NEMO_DEFAULT_MODEL`) | Pick a hyphenated entity ID from `nemo models list` and update via `nemo config set --default-model ...` or the `inference` skill |
| `agents` plugin or Deep Agents harness missing | Optional `nemo-agents-plugin` extra not installed | Route to `nemo-build-agent` or `nemo-agent-config` for the exact install command matching tool vs. venv vs. source checkout; never mutate a `uv tool` env with `uv pip install` |
| Source checkout needs DB/ClickHouse wipe or custom service subset | Local dev state reset or minimal service group | Follow `SETUP.md` at the repository root |
