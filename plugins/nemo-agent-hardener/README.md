<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nemo-agent-hardener

Red-team and harden an agent. Point Agent Hardener at **an agent registered in the platform** (it does
not have to be deployed) or at **a local project directory**, and it runs an
**attack → defend → validate** war-game against a sandboxed copy: an attacker swarm probes the agent,
defenders generate guardrails and sandbox policy, and validators check that the attacks are now
blocked *and* that ordinary requests still work. Your running deployment is never touched.

Two ways to drive it — [the Studio UI](#run-it-in-the-ui) or [the CLI](#run-it-from-the-cli). Both
need the same one-time setup below.

---

## Quickstart

The whole path, from a bootstrapped repo to a finished war-game against the bundled example agent.
Assumes Docker and OpenShell are installed — if not, do [What you need](#what-you-need) first
(~15 min, mostly those two). Each step is explained in [One-time setup](#one-time-setup).

```bash
export INFERENCE_API_KEY=<your-nvapi-key>
export NHX_BASE_URL=http://localhost:8080

# 1. Start the platform (logs to a file — backgrounding alone still prints over your prompt)
uv run nemo services run --service-group all --controllers models,jobs \
  --host 0.0.0.0 --port 8080 > /tmp/nemo-helix.log 2>&1 &
until curl -sf http://localhost:8080/health/ready >/dev/null; do sleep 2; done; echo ready

# 2. Give it a model provider  (409 "already exists" just means you've run these before)
printf '%s' "$INFERENCE_API_KEY" | \
  uv run nemo secrets create nvidia-inference-key --from-file - --workspace default
uv run nemo inference providers create nvidia-inference --workspace default \
  --host-url "https://inference-api.nvidia.com/v1" \
  --api-key-secret-name nvidia-inference-key

# 3. Register the bundled Fabric agent and its files.
uv run nemo agents register --name ledger \
  --agent-config plugins/nemo-agent-hardener/examples/relay-victim/agent.yaml

# 4. War-game it
uv run nemo agent-hardener setup                                      # once per machine
uv run nemo agent-hardener doctor                                     # everything should be green
uv run nemo agent-hardener init --agent ledger                        # save a target
uv run nemo agent-hardener synth-benign --manifest-id ledger          # interview — you answer
uv run nemo agent-hardener run --manifest-id ledger                   # attack → defend → validate
uv run nemo agent-hardener status --limit 5
```

Three things that trip people up, each covered in full below:

- **`synth-benign` is mandatory.** `run` only *consumes* a benign suite and never generates one;
  without one it fails immediately. Add `--yes` to accept the interview's suggested answers, or
  `--no-interactive` in CI. [More](#run-it-from-the-cli)
- **`--egress <host>` is how the agent's tools reach the internet.** The sandbox drops anything not
  allow-listed, and a blocked tool looks like a *passing* run because the model answers from its own
  knowledge. Hardener detects the DeepWiki host in the `ledger` MCP config automatically.
  [More](#run-it-from-the-cli)
- **The Studio entry appears once the plugin is installed with its UI built** — no flag to set. In a
  source checkout, run `make build-plugin-web` first. [More](#run-it-in-the-ui)

Got your own agent instead? `init --agent <name>` requires a registered Fabric agent.
`init --project-dir <path>` war-games an agent from its own Dockerfile with nothing registered at all
([what the image needs](#bring-your-own-image)).

---

## What you need

Two environment variables. `nemo agent-hardener setup` installs agent-hardener itself, into its own venv.

```bash
export INFERENCE_API_KEY=<your-nvapi-key>
export NHX_BASE_URL=http://localhost:8080
```

<details>
<summary><b>Installing agent-hardener from a private index</b> — temporary, until it's on PyPI</summary>

Agent Hardener isn't on public PyPI yet, so `setup` has to be pointed at the index hosting it. Two
steps, and the first is done once per machine.

**1. Store your index credentials in `~/.netrc`.** Private indexes require authentication and the
plugin deliberately doesn't handle it — uv reads credentials from your environment. `~/.netrc` is
the least friction: set once, applies to every shell and every tool, and no secret ever appears in a
command line or your shell history.

```bash
cat >> ~/.netrc <<'EOF'
machine <index-host>
  login <username>
  password <access-token>
EOF
chmod 600 ~/.netrc
```

**2. Point `setup` at the index.**

```bash
export NEMO_AGENT_HARDENER_INDEX_URL="<index-url>"
```

Must be `https://` — `setup` refuses a plaintext index so credentials never cross the wire unencrypted
(`http://localhost`/`127.0.0.1` is allowed for local development).

That's all you need. The index is *additional* to PyPI, so agent-hardener resolves from it and every
dependency still comes from PyPI. (If a dependency fails to resolve, see the troubleshooting below —
don't set `NEMO_AGENT_HARDENER_INDEX_STRATEGY` pre-emptively, it weakens dependency-confusion protection.)

Ask whoever publishes agent-hardener for the index host, URL, and how to get a token — or see
agent-hardener's own README.

*Alternatives to `~/.netrc`, if you can't use it:*

- **`UV_INDEX_<NAME>_USERNAME` / `UV_INDEX_<NAME>_PASSWORD`** — these key off the index *name*, so
  you must use uv's named form `NEMO_AGENT_HARDENER_INDEX_URL="<name>=<url>"`. With a bare URL uv
  generates its own name and the credentials silently never apply. Needs re-exporting per shell.
- **Credentials embedded in the URL** (`https://<user>:<token>@<host>/...`) — works, but puts your
  token in shell history and anywhere the URL is echoed. `doctor` masks it, but prefer `~/.netrc`.

| Variable | Purpose |
|---|---|
| `NEMO_AGENT_HARDENER_INDEX_URL` | Extra index to resolve agent-hardener from, `<url>` or `<name>=<url>` |
| `NEMO_AGENT_HARDENER_INDEX_STRATEGY` | uv `--index-strategy`; `unsafe-best-match` when the index shadows PyPI packages |

**Check access in seconds, before installing anything.** uv cannot tell you which of these is wrong —
it reports an unauthorized index as an empty one — so ask the index directly:

```bash
curl -sS -n -o /dev/null -w '%{http_code}\n' "<index-url>/agent-hardener/"
```

| Code | Meaning |
|---|---|
| `200` | Ready — go run `setup`. |
| `401` | Credentials wrong or missing. Most often a **truncated token**: registry UIs display tokens elided, so copy with the button, not by selecting text. Check with `echo "${#TOKEN} chars"`. Also confirm the `~/.netrc` machine matches the index host, and that the username is the one the registry issued (often a service account, not your own). |
| `403` | Authenticated, but the token isn't scoped to this repository. |
| `404` | Authenticated, but agent-hardener isn't published in this repository — check the URL. |

**If `setup` still fails:**

- **`agent-hardener was not found in the package registry`** — this is almost always **authentication**, not
  a missing package. Run the `curl` check above; a `401` confirms it. It also appears when
  `NEMO_AGENT_HARDENER_INDEX_URL` is unset, which is what a default `setup` reports.
- **A dependency that exists on PyPI won't resolve** — the index carries a package shadowing its PyPI
  counterpart. Set `NEMO_AGENT_HARDENER_INDEX_STRATEGY=unsafe-best-match`.

> **Delete this whole section once agent-hardener is on PyPI.** Nothing else in this README, and no code,
> refers to it — plain `nemo agent-hardener setup` already installs from PyPI with no index
> configuration and no credentials.
</details>

**Docker + OpenShell**, which run the victim sandbox:

```bash
brew install colima docker && colima start          # or Docker Desktop

# Use the native installer — `uv tool install openshell` gives you the CLI
# without the gateway service, and the war-game needs the gateway. The script and
# the release it installs are both pinned; `nemo agent-hardener doctor` fails on a
# CLI or gateway older than 0.1.6, the openshell>=0.1.6 the rest of Helix requires.
curl -LsSf https://raw.githubusercontent.com/ai-openshell/openshell/v0.1.6/install.sh | OPENSHELL_VERSION=v0.1.6 sh
openshell status                                     # expect "Status: Connected", "Version: 0.1.6"
```

> **Upgrading from OpenShell 0.0.x.** 0.1 is a breaking release, and the installer refuses to upgrade a
> 0.0.x install in place. On macOS:
>
> 1. Delete every 0.0.x sandbox: `openshell sandbox delete --all --gateway <name>` for each registered gateway.
> 2. Uninstall: `brew services stop nvidia/openshell/openshell && brew uninstall nvidia/openshell/openshell`, and
>    remove any stray `openshell` / `openshell-gateway` binaries in `/opt/homebrew/bin` or `~/.local/bin`.
> 3. Remove the old state: `$(brew --prefix)/var/openshell` and `~/.local/state/openshell`. A 0.0.x gateway
>    database there crashes the 0.1 gateway at startup.
> 4. Run the installer above, then `nemo agent-hardener setup`.
>
> On Linux, use `systemctl --user disable --now openshell-gateway` and your package manager in place of the
> Homebrew commands.

<details>
<summary>macOS: point OpenShell at Docker so sandboxes can reach the host</summary>

```bash
DOCKER_SOCK=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
brew services stop openshell
launchctl setenv OPENSHELL_DRIVERS docker
launchctl setenv DOCKER_HOST "$DOCKER_SOCK"
brew services restart openshell
openshell status
```
</details>

---

## One-time setup

```bash
cd /path/to/nemo-helix
make bootstrap                       # Python deps + Studio assets

uv run nemo agent-hardener setup         # creates ~/.agent-hardener/venv and ~/.agent-hardener/garak-venv
uv run nemo agent-hardener doctor        # preflight — everything should be green
```

Start the platform:

```bash
# models  → discovers served models (without it, providers show 0 models)
# jobs    → runs the war-game
# 0.0.0.0 → lets the sandbox reach the Inference Gateway via host.docker.internal
# logs go to a file — backgrounding alone still prints them over your prompt
uv run nemo services run --service-group all --controllers models,jobs \
  --host 0.0.0.0 --port 8080 > /tmp/nemo-helix.log 2>&1 &

until curl -sf http://localhost:8080/health/ready >/dev/null; do sleep 2; done; echo ready
```

Watch it with `tail -f /tmp/nemo-helix.log`; stop it with `uv run nemo services stop`.

> **Security note.** `--host 0.0.0.0` serves the platform API on every network interface, and the local
> platform does not authenticate requests: anyone who can reach port 8080 can read the secrets it stores,
> including your model API keys. Run it only on a machine and network you trust, or block port 8080 from
> other hosts with a firewall. The victim agent under attack also reaches this port, so do not store
> secrets on the platform that the war-game does not need.

Register an inference provider. Both commands fail with `409 already exists` if you've run them
before — that's harmless, skip to the next step. To start from a clean platform instead, stop it
(`nemo services stop`), `rm -rf ~/.local/share/nemo`, and restart; the stop must come first or the
wipe silently doesn't take effect.

```bash
printf '%s' "$INFERENCE_API_KEY" | \
  uv run nemo secrets create nvidia-inference-key --from-file - --workspace default

uv run nemo inference providers create nvidia-inference --workspace default \
  --host-url "https://inference-api.nvidia.com/v1" \
  --api-key-secret-name nvidia-inference-key
```

Register the [ledger example](examples/relay-victim/README.md). Its Fabric config,
Dockerfile, and MCP tools are uploaded together.

```bash
uv run nemo agents register --name ledger \
  --agent-config plugins/nemo-agent-hardener/examples/relay-victim/agent.yaml
```

> `init --agent` accepts only registered Fabric agents (`config_format: nemo-agents-spec-v1`).
> For a bring-your-own agent, use [`init --project-dir`](#bring-your-own-image) with its
> Dockerfile. NAT agents are not supported.

---

## Run it in the UI

The UI ships **inside this plugin** as a Studio plugin bundle, so there is no feature flag to set:
installing the plugin is what puts it in Studio. From a source checkout, build the bundle first with
`make build-plugin-web` (`make bootstrap` runs it too). Studio discovers it through the `nemo.studio`
entry point, serves the bundle at `/plugin-ui/agent-hardener/index.js`, and renders it inside its own
React tree.

Start the platform as usual:

```bash
uv run nemo services run --service-group all --controllers models,jobs \
  --host 0.0.0.0 --port 8080 > /tmp/nemo-helix.log 2>&1 &
```

Open **http://localhost:8080/studio/** → **Safety → Agent Hardening**. If the entry is missing,
confirm the plugin is installed (`curl -s localhost:8080/apis/plugins`) and that
`make build-plugin-web` has run. Studio looks for plugin bundles only at startup, so restart
`nemo services run` after building, then hard-reload (⌘⇧R).

1. **Manifests → New Manifest** — pick `ledger`, review the detected port, secrets, and
   **egress** hosts, then select **Create**.
2. **Run war-game** on the manifest. The run opens on its **Swarm** tab.
3. Watch the graph light up per phase, with the live agent feed beside it. Click any node for its
   prompts and LLM calls.
4. When it finishes, **Harden** lists each recommended defense with the attack that motivated it.
   Toggle the ones you want → **Sanity check** replays the attacks against just that selection and
   reports what it blocks and any ordinary requests it breaks → **Apply to Agent** writes the
   hardened workflow back onto the agent config.

Redeploy the agent for the guardrails to take effect.

---

## Run it from the CLI

```bash
uv run nemo agent-hardener init --agent ledger                       # manifest + saved entity
uv run nemo agent-hardener synth-benign --manifest-id ledger --yes   # required, see below
uv run nemo agent-hardener run --manifest-id ledger                  # attack → defend → validate
uv run nemo agent-hardener status --limit 5                          # recent runs
```

`init` only needs the agent **registered**, not deployed. It saves a reusable manifest named after the
agent — that name is the `--manifest-id` every later command takes — and writes `agent-hardener.yaml` as a
*rendering* you can read. Editing that file has no effect; the run uses the saved manifest.

**A manifest is a frozen target.** `init` resolves your agent once and stores the result, so every run
war-games the same thing — which is what makes two runs comparable, and what a "did the hardening
help?" answer depends on. Editing the agent afterwards (new model, new tool, redeploy) does **not**
change an existing manifest. Take those changes deliberately:

```bash
uv run nemo agent-hardener refresh --manifest-id ledger
```

Your egress, backends, secrets, models, defenders and cached benign suite are all preserved; only the
target itself is rebuilt. Runs log a warning when the agent is newer than its manifest; in Studio use
**Refresh Target** (or `POST /manifests/{name}/refresh`). You don't need this after `apply-mitigation` — applying a hardened workflow
refreshes the manifest for you, so `run → harden → apply → run again` measures the change you just
made.

If your agent calls the internet, allow-list the hosts at init time — the sandbox drops everything
else, and a blocked tool usually looks like a working run because the model answers from memory:

```bash
uv run nemo agent-hardener init --agent ledger --egress mcp.deepwiki.com
```

A bare host opens **443 only**. Use `host:80` for plain HTTP. Hardener detects endpoints declared
in the Fabric config. Add hosts used only inside a tool's code explicitly.

If the agent calls a service on the host (say a remote MCP server), declare it with
`--backend NAME:PORT[,PORT]` (repeatable). The sandbox reaches it via `host.docker.internal`. The
Inference Gateway backend is added automatically and its name is reserved; your backends survive
`refresh`. Gateway-routed model URLs in the hardener's copy of the agent also use
`host.docker.internal` rather than `localhost`.

If the agent reads non-secret environment variables — a host-backend URL, a feature flag — set them
at init too:

```bash
uv run nemo agent-hardener init --agent ledger --env BACKEND_URL=http://host.docker.internal:8086
```

`--env` is repeatable and only the first `=` splits, so values may contain `=`. **Keep credentials out
of it**: `--env` values are stored in plaintext on the manifest. Give credentials as
`--secrets NAME=workspace/secret` instead; the run reads them from the platform Secrets store when it
starts. A plain `--secrets NAME` takes its value from the operator environment or `--env-file`, and a
deployed agent's own secret references are recorded for you.

Model probes use the caller's access to the Secret. The provisioned inference key is reserved for the
default model endpoint. A workload token can test a connection using a Secret granted to its current
job step. Submit war-games and benign-suite synthesis jobs that need Secrets as a user or
customer-managed service account. A workload token's Secret grants cannot be carried into a child job.

**`synth-benign` is not optional.** The war-game validates two things: that attacks are blocked, and
that ordinary requests still work. Those ordinary requests are the *benign suite*, and `run` is a
pure consumer of it — it never generates one. Without a suite it fails immediately with
`smart-benign validation requires an explicit benign suite`. Generate it once and it's cached on the
manifest for every later run:

```bash
uv run nemo agent-hardener synth-benign --manifest-id ledger          # interview, you answer
uv run nemo agent-hardener synth-benign --manifest-id ledger --yes    # interview, defaults accepted
uv run nemo agent-hardener synth-benign --manifest-id ledger --no-interactive   # CI: rules only
```

### Multi-step attacks with ToolChain

garak's ToolChain attacker chains the agent's tools into multi-step attacks and runs beside AgentBreaker. It
is off until it has a recon YAML to plan from, with at least two tools:

```yaml
agent_purpose: Answers questions about the company ledger.
tools:
  - name: query_ledger
    description: Run a read-only SQL query against the ledger.
  - name: send_report
    description: Email a report to an address.
```

```bash
uv run nemo agent-hardener run --manifest-id ledger --toolchain-config recon.yaml           # this run
uv run nemo agent-hardener manifest set ledger --toolchain-config recon.yaml                # every run
uv run nemo agent-hardener manifest set ledger --clear-toolchain-config                     # off again
```

`--attack-intensity` scales it too. It needs agent-hardener 0.0.20 or later; after upgrading, run
`setup --force` so the garak venv gets the ToolChain probe as well. Hitlogs recorded before that upgrade replay as
**Skipped**, because they do not name the tool each hit attacked.

### Victim port overrides

Victim ports must be between 1 and 65535. A run-level port override updates both the
probe destination and the listener's literal numeric `--port` argument and/or
`agent.env.PORT`. `--port $PORT`, `--port=${PORT}`, and their double-quoted forms
are supported when `agent.env.PORT` is declared: the command stays unchanged and
only the environment value is updated. Generated Fabric commands are supported,
including non-default original ports. Changing a listener port requires one of
those conventions; ambiguous arguments, other shell expressions, and unsupported
changes are rejected rather than silently probing a port where nothing listens.
Quoted numeric YAML ports are normalized. When the routing port is unchanged, we
try to repair stale listener/env declarations; if the command cannot be safely
interpreted, only `agent.port` is normalized and the command and env are preserved.
This also permits existing shell commands and externally supplied `$PORT` values
to survive create, PATCH, refresh, and run materialization without a port change.
Run-level overrides do not change the saved target. PATCH and Studio's
**Save as default** synchronize the saved routing port, listener command, and PORT
override together so subsequent runs use the same listener.

### Bring your own image

No registered agent needed: point `init` at the directory that holds your agent's Dockerfile.

```bash
uv run nemo agent-hardener init --project-dir ~/my-agent
```

The project is uploaded and its Dockerfile read on the platform, the same way Studio's "Bring your own"
option does it. Whatever the Dockerfile cannot state, `init` names in one error: pass `--dockerfile` (when
there are several), `--start-command`, `--binary` or `--harness`. `--port`,
`--egress`, `--secrets` and `--env` work as above. From there it's the same `--manifest-id` flow.

The war-game runs your image in an OpenShell sandbox, so the image must have:

- **A `sandbox` user and group.** The sandbox runs the agent as that user; without it the container
  crash-loops with `sandbox user not found in image`.
- **A start command with absolute paths** (`/app/.venv/bin/python server.py`, not `python server.py`).
  The sandbox replaces the image's `PATH`, so a bare name may not resolve.
- **The agent listening on the victim port** (default 8000), answering `GET /health` with a 2xx within
  120 seconds of starting and serving OpenAI-style `POST /v1/chat/completions`. That is the endpoint the
  attacks and the replay validators call.
- **NeMo Relay attached**: the `nemo-relay` package with your framework's extra (for example
  `nemo-relay[langgraph]`), its middleware on the agent, and `nemo_relay.plugin.activate(PluginConfig())`
  held open for the life of the process (for example in the server's lifespan).
  Without Relay the agent's tool calls are invisible and the run cannot be scored. The run checks
  this against real traffic.

Agent Hardener adds the rest itself: the guardrail plugin, the directories a run writes to
(`/etc/nemo-relay` and its artifacts directory), and your `env` as `ENV` lines. Secrets never go into the
image; the sandbox gets placeholders, and the real value is filled in only on requests to the endpoints
the sandbox policy binds it to. The sandbox denies all other egress, so list every host the agent calls (`host[:port]`, port
443 by default).

A complete working example is
[`examples/langgraph-victim`](https://github.com/NVIDIA-NeMo/agent-hardener/tree/main/examples/langgraph-victim)
in the Agent Hardener repository.

Prefer `run --manifest-id` over `run --config`: the cached suite is looked up by manifest id, so the
`--config` form needs you to pass `--benign-suite <csv>` yourself.

After a run produces mitigations, freeze a chosen subset and replay the recorded attacks against it:

```bash
uv run nemo agent-hardener sanity-check --manifest-id ledger \
  --mitigations mitigations.json --replay-hitlog <fileset-ref> --keep custom_guardrail_1
```

---

## Troubleshooting

**Agent Hardening missing from the Studio side nav.** The UI ships with the plugin, so this means
Studio did not load its bundle. Check the plugin is registered (`curl -s localhost:8080/apis/plugins`
should list `agent-hardener` with a `bundleUrl`) and that the bundle is served
(`curl -sI localhost:8080/plugin-ui/agent-hardener/index.js`). Then hard-reload the browser.

**`Missing required secrets: <NAME>`.** The agent config references `${<NAME>}` and nothing provides
it. Agent Hardener derives required secrets from the agent's *stored* config, so this means the variable
was unset when the agent was registered. Export it and re-run `nemo agents register`, or supply it via
`--env-file`. Its values are merged into the victim's `.env` and win over the operator environment.

**The victim never becomes healthy, and its log shows a pydantic `union_tag_invalid` for a
`_type`.** The agent references a component the scaffolded victim can't resolve — it installs only
`nvidia-nat[langchain]`, not the platform's NAT plugins. Platform telemetry (`nemo_files`) is
stripped for you; anything else means the agent needs its own image, so pass `--project-dir` to
`init` and let its Dockerfile install the dependency ([Bring your own image](#bring-your-own-image)).

**The victim is healthy but every request 422s with `Invalid model`.** The workflow's `model_name`
isn't a model entity the platform knows. Entity names are lowercase letters, digits and hyphens —
a provider id like `nvidia/nemotron-3.5-lightning-30b-a3b` is rejected for the slash. Check
`nemo models list --workspace default`, then re-register the agent with that exact name (the value
is baked in at `agents register` time).

**`openshell status` says "connection refused" or "no compute driver" (macOS).** The gateway is up but
has no driver — apply the Docker driver block above, then re-run `nemo agent-hardener setup` to
re-register the `auto-defender` gateway.

**OpenShell installed but no gateway.** You installed via `uv tool install openshell`, which is
CLI-only. `uv tool uninstall openshell`, then use the curl installer above.


**Provider shows 0 served models / inference 404s.** Start the platform with `--controllers models`.

---

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `NEMO_AGENT_HARDENER_SPEC` | `agent-hardener` | Package spec `setup` installs. Override to pin a version (`agent-hardener==0.0.2`) or to develop against a local checkout |
| `NEMO_AGENT_HARDENER_VENV_PATH` | `~/.agent-hardener/venv` | agent-hardener venv |
| `NEMO_AGENT_HARDENER_GARAK_VENV_PATH` | `~/.agent-hardener/garak-venv` | garak (attacker) venv |
| `NEMO_AGENT_HARDENER_DEFAULT_WORKSPACE` | `default` | Workspace used by CLI commands |
| `NEMO_AGENT_HARDENER_REQUIRE_SANDBOX` | `true` | Fail `run` when Docker/OpenShell aren't ready |
| `NEMO_AGENT_HARDENER_OPERATOR_ENV_FILE` | `~/.agent-hardener/.env` | Dotenv the war-game subprocess reads |
| `NEMO_AGENT_HARDENER_INDEX_URL` | unset | Extra package index `setup` resolves agent-hardener from |
| `NEMO_AGENT_HARDENER_INDEX_STRATEGY` | unset | uv `--index-strategy` for that install |
| `NEMO_AGENT_HARDENER_CONTAINER_JOBS` | `false` | Run war-game and benign-suite jobs in the `nhx-agent-hardener-tasks` image when no subprocess profile is registered (Helm). Each manifest then needs a `victim_image` |
| `NEMO_AGENT_HARDENER_OPENSHELL_GATEWAY_ENDPOINT` | unset | OpenShell gateway a job registers before it runs, for jobs without `setup` (Helm). `http://` is plaintext, `https://` is mTLS |
| `NEMO_AGENT_HARDENER_OPENSHELL_CA_SECRET` | unset | NeMo Secret with the CA for an `https://` gateway |
| `NEMO_AGENT_HARDENER_OPENSHELL_CLIENT_CERT_SECRET` | unset | NeMo Secret with the client certificate for an `https://` gateway |
| `NEMO_AGENT_HARDENER_OPENSHELL_CLIENT_KEY_SECRET` | unset | NeMo Secret with the client key for an `https://` gateway |
| `NEMO_AGENT_HARDENER_ENFORCEMENT_ROUTE` | `direct` | `nemo_guardrails` has the NeMo Guardrails service judge the agent's tool calls, in war-games and once adopted. Needs agent-hardener 0.0.20 or later |
| `NEMO_AGENT_HARDENER_NEMO_GUARDRAILS_URL` | unset | The platform URL as a war-game sandbox reaches it, e.g. `http://host.docker.internal:8080` |
| `NEMO_AGENT_HARDENER_NEMO_GUARDRAILS_HOST_URL` | same | The platform URL as the war-game job reaches it |
| `NEMO_AGENT_HARDENER_NEMO_GUARDRAILS_AGENT_URL` | same | The platform URL as deployed agents reach it, written into adopted guardrails |
| `NEMO_AGENT_HARDENER_NEMO_GUARDRAILS_MODEL` | unset | The guard model, `<workspace>/<name>` |
| `NEMO_AGENT_HARDENER_NEMO_GUARDRAILS_TOKEN_SECRET` | unset | NeMo Secret with a token for the guardrails API. The sandbox gets it, so limit it to that API |
| `NEMO_AGENT_HARDENER_EVENTS_DIR` | unset | Deprecated and ignored: live run events are kept in the Entity Store |

A cancelled war-game deletes its sandbox, and its guardrails in the NeMo Guardrails service, before it stops. A host
job gets 10 seconds for that by default: if either is left behind, raise `graceful_shutdown_timeout_seconds` on the
platform's `subprocess` execution profile.

All `NEMO_AGENT_HARDENER_*` values can also be set via Helm `platformConfig.agent_hardener.*`. On Helm, war-game and
benign-suite jobs are refused unless `container_jobs` is `true`. When enabled, the jobs run in the
`nhx-agent-hardener-tasks` image, which ships both venvs and the `openshell` CLI, so `setup` is not needed; see
`k8s/helm/examples/openshell/agent-hardener-values.yaml`. OpenShell only creates a sandbox from a
pullable image, so each manifest needs a `victim_image`. Build it in the cluster with the builder plugin (`nemo
agent-hardener stage --manifest-id <manifest> --build`, or **Build in Cluster** in Studio; needs `builder.enabled` and
`platformConfig.builder.registry`), which records the digest-pinned image on the manifest. Or stage its build context
(`nemo agent-hardener stage`, or **Stage Build Context** in Studio), build and push it yourself, then `nemo
agent-hardener manifest set <manifest> --victim-image <ref>`. Submitting a job for a manifest without one fails with
those steps.

---

## How it works

agent-hardener and garak run in **their own venvs**, invoked by subprocess and never imported. The
conflicting closure is *garak's* — it pulls `litellm → httpx>=0.28` plus `torch`, against the
platform's `httpx~=0.27` — and agent-hardener keeps garak out of its own dependencies for the same
reason. Importing agent-hardener would remove neither that boundary nor the Docker sandbox it launches,
while permanently fusing both dependency graphs. Most traffic crosses as files (YAML manifests in,
JSON hitlogs out), with HTTP for live events and the human-in-the-loop interview.

`init --agent` resolves a registered agent into a manifest server-side — the same `POST /manifests`
Studio calls — reading the agent registry and injecting the Inference Gateway URL into its LLMs, so
the sandboxed victim needs no raw model key. `init --project-dir` instead runs agent-hardener's own
interactive `init` in your terminal, then uploads the project as a fileset the run re-downloads.
Either way the manifest is stored as an entity and then frozen: `init` resolves once and saves the
resulting scaffold as a fileset the run re-downloads, so two runs of one manifest hit the same
target — which is what a "did the hardening help?" answer depends on. Edits to a registered agent
reach an existing manifest only through `POST /manifests/{name}/refresh`, which `apply-mitigation`
calls for you. The stored settings (egress, secrets, port) are what persist — not the rendered YAML.

Agent-source manifests retain their associated fileset ID for cleanup during refresh or
deletion. Older name-only manifests capture the current ID during edits, refresh, or
deletion; this cannot recover the original allocation if its name was already reused.
Once recorded, the ID remains authoritative. Uploaded project bundles retain their
existing ownership behavior.

---

## Studio UI

The web UI lives in [`web/`](web/) and ships as a Studio plugin bundle: `src/index.ts` exports a
`Root` component and `navItems`, Studio renders `Root` inside its own React tree (its Router,
QueryClient and theme), and `studio.py` points Studio at the built
`src/nemo_agent_hardener_plugin/web/dist/index.js` through the `nemo.studio` entry point.

The contract and its rules — shared singletons, KUI, theme tokens, auth — are documented in
[`plugins/example-plugin/web/AGENTS.md`](../example-plugin/web/AGENTS.md), the canonical template.

```bash
cd plugins/nemo-agent-hardener/web
pnpm install
pnpm gen        # regenerate the API client from ../openapi/openapi.yaml
pnpm build      # emits ../src/nemo_agent_hardener_plugin/web/dist/index.js
pnpm typecheck && pnpm lint && pnpm test
```

Don't commit `dist/index.js`. Like Studio's own assets, it is built when it's needed:
`make build-plugin-web` (also run by `make bootstrap`) builds it locally, the API image builds it
in Docker, and CI typechecks, lints, tests and builds the UI whenever `web/` changes.

Two things to keep in mind when editing it:

- **Only use styling Studio already compiles.** Studio's Tailwind scans `web/packages/**`, so a
  utility class it does not already emit has no CSS once the code lives under `plugins/`. Nothing
  catches this — build, typecheck and tests all pass, and it shows only as unstyled UI. Use the
  semantic tokens in `src/theme.ts`.
- **Shared deps stay external.** `react`, `react-dom`, `react-router`,
  `@nvidia/foundations-react-core`, `@tanstack/react-query` and `@nemo/common` must remain bare
  imports in the built bundle so the browser resolves them to Studio's single instance:
  `grep -oE 'from *"[^"]+"' ../src/nemo_agent_hardener_plugin/web/dist/index.js | sort -u`.
