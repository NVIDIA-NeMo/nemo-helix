---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-try-agent
description: Ask an existing NeMo Helix agent a question and inspect its response. Invoke a named deployment, a local Fabric agent.yaml, or a legacy NAT workflow YAML with sample input. Use for a one-shot test rather than building or editing the agent.
preconditions:
  - nemo_setup_complete
  - workspace_exists
  - provider_registered
  - agents_plugin_available
  - agent_config_exists
compatibility: nemo-helix >= 0.1.0; requires agents plugin and either a local agent YAML config or a running platform with a deployed agent; jq for response verification; no destructive ops; safe under any sandbox.
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash Read
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Helix try-agent

Invoke an existing NeMo agent through a deployment or directly from a local YAML config. Announce the target before sending. Never invoke silently.

## Pre-flight

Resolve the installed `nemo` binary first (source checkout `.venv` or global `uv tool install` on `PATH`); if neither exists, route to `nemo-setup` and stop:

```bash
if [ -x .venv/bin/nemo ]; then
  NEMO_BIN=.venv/bin/nemo
elif command -v nemo >/dev/null 2>&1; then
  NEMO_BIN=$(command -v nemo)
else
  echo "CLI_MISSING"; exit 1
fi
```

Choose the invocation mode from the user's target:

- **Local one-shot:** the user provides an `agent.yaml` or legacy NAT workflow
  YAML path. Read the config format and model settings before deciding whether
  Platform readiness is required:
  - A Platform-managed `nemo-agents-spec-v1` config invokes Fabric directly and
    does not require Platform readiness.
  - A legacy NAT config requires Platform readiness when any `openai` or `nim`
    LLM omits `base_url`; local invocation injects the Platform IGW URL for
    those entries.
  - A legacy NAT config whose applicable LLMs all provide explicit `base_url`
    values may invoke those endpoints directly without Platform readiness.
- **Deployed agent:** the user names a deployment or asks to use an already
  deployed agent. Preserve the active CLI context and confirm the target
  Platform is reachable by listing deployments:

```bash
"$NEMO_BIN" agents deployments list 2>/dev/null || { echo "PLATFORM_UNREACHABLE"; exit 1; }
```

When the user explicitly selects a local Platform, override any remote CLI
context for the current shell and add local process and health checks before
listing deployments:

```bash
export NHX_BASE_URL=http://localhost:8080   # nhx-base-url-allow: intentional local override when the user explicitly selects the local Platform
lsof -iTCP:8080 -sTCP:LISTEN >/dev/null 2>&1 || { echo "PLATFORM_DOWN"; exit 1; }
curl -sS --connect-timeout 2 --max-time 5 "$NHX_BASE_URL/health/ready" -o /dev/null -w "%{http_code}\n" 2>/dev/null | grep -q "^200$" || { echo "PLATFORM_WEDGED"; exit 1; }
"$NEMO_BIN" agents deployments list 2>/dev/null
```

Do not use `nemo services status` for the local process check; it can report
stale "running" state from held locks after the process has died.

Require these checks for a deployed invocation and for a local NAT invocation
that depends on injected Platform IGW routing. If `PLATFORM_UNREACHABLE` or
`PLATFORM_DOWN`, route to `nemo-setup` and stop. If `PLATFORM_WEDGED`, route to
`nemo-status` and stop. Do not require the checks for Platform-managed Fabric
local invocation or a NAT config with directly usable explicit endpoints.

## What you do

1. **Find the target.**
   - Local YAML path supplied: set `INVOCATION_MODE=local` and
     `AGENT_CONFIG_PATH` to that config.
   - Deployment named: confirm it is `running`, set
     `INVOCATION_MODE=deployed`, and set `DEPLOYMENT_NAME` to its name.
   - One running deployment and no target named: use it and set the deployed
     mode variables above.
   - Multiple running deployments: list their names, ask the user which one,
     then set the deployed mode variables above.
   - No running deployments: report that no deployed agent is available. Do not silently replace an agent invocation with `nemo chat`.

2. **Announce.** Say one of:
   - "Invoking local agent config `<path>`."
   - "Sending to deployment `<name>`."
   - "Multiple deployments are running; which one: <name1>, <name2>?" Then wait.

3. **Send the query.**

```bash
if [ "$INVOCATION_MODE" = "local" ]; then
  RESP=$("$NEMO_BIN" agents invoke \
    --agent-config "$AGENT_CONFIG_PATH" \
    --input "$USER_QUERY")
else
  RESP=$("$NEMO_BIN" agents invoke \
    --agent-deployment "$DEPLOYMENT_NAME" \
    --input "$USER_QUERY")
fi
RC=$?
```

1. **Show the verbatim response.** Print `RESP` in a code block without
   paraphrasing it. If the agent used tool calls, list which tools and their
   outputs before the final answer.

2. **Offer another invocation.** Keep the same target unless the user changes it. Do not claim that separate CLI invocations preserve a conversation session.

## Verification

A "successful" invocation requires all of: (a) the CLI returns exit code 0, (b) a JSON body reports no `error` and no `status` other than `succeeded`, and (c) the answer itself (`choices[0].message.content` or `response`) is a non-blank string. A non-empty JSON body wrapping an empty answer is a quality signal, not a success. Unparseable or unexpectedly shaped JSON fails closed. Plain-text output from a legacy NAT config passes when it has non-blank content, so an empty workflow result surrounded by log text is not detected. Requires `jq`.

```bash
CHECK='def verdict: if . == null or (type == "string" and (test("\\S") | not)) then "EMPTY_RESPONSE"
    elif type == "string" then "OK"
    elif type != "object" then "INVOKE_ERROR"
    elif (.error != null) or (.status != null and .status != "succeeded") then "INVOKE_ERROR"
    elif (.choices[0].message.content // .response // "") | (type == "string" and test("\\S")) then "OK"
    else "EMPTY_RESPONSE" end;
  [inputs | try verdict catch "INVOKE_ERROR"] | map(select(. != "OK")) | first // "OK"'
if [ "$RC" -ne 0 ]; then
  echo "INVOKE_FAILED (exit $RC)"
elif [ -z "${RESP//[[:space:]]/}" ]; then
  echo "EMPTY_RESPONSE"
elif ! command -v jq >/dev/null 2>&1; then
  echo "VERIFY_UNAVAILABLE (install jq)"
elif printf '%s' "$RESP" | jq empty 2>/dev/null; then
  printf '%s' "$RESP" | jq -nr "$CHECK" || echo "INVOKE_ERROR"
elif [[ $RESP =~ ^[[:space:]]*(\{|\[[[:space:]]*(\{|\[|\")) ]]; then
  echo "INVOKE_ERROR"
else
  echo "OK"
fi
```

Do not switch targets for verification.

If `INVOKE_FAILED`, `INVOKE_ERROR`, `EMPTY_RESPONSE`, or `VERIFY_UNAVAILABLE`: surface that to the user and stop. Do not claim the invocation succeeded.

## If verification fails

| Symptom | Cause | Recovery |
|---|---|---|
| 404 "deployment not found" | Deployment was removed or the wrong name was used | Re-run `"$NEMO_BIN" agents deployments list`; ask the user to pick from the new list |
| Deployment is not `running` | Deployment is still starting or failed | Inspect it with `"$NEMO_BIN" agents deployments get <name>`; do not invoke until it is running |
| Config validation error | Local YAML is invalid or references missing artifacts | Surface the validation details; route local YAML fixes or migrations to `nemo-agent-config`; use `nemo-build-agent` only when the user explicitly requests redeployment |
| Adapter or runtime error | Required harness package or runtime dependency is unavailable | Surface the structured invocation error and required dependency; do not substitute model chat |
| 5xx or platform error | Platform or deployed runtime is unhealthy | Route to `nemo-status` to surface the underlying error |
| `INVOKE_ERROR` | Response JSON carries an `error`, a non-`succeeded` `status`, or an unexpected or truncated shape despite exit code 0 | Surface the `error` details from `RESP`; do not treat the call as an answer |
| `VERIFY_UNAVAILABLE` | `jq` is not installed, so the answer cannot be checked | Install `jq` and rerun the verification on the same `RESP`; do not report success |
| Empty response on a spec-handled question | Quality issue, not invocation issue | Stop and report; do not loop until the user decides next step |
| "I cannot help" on every question | System prompt or tool wiring wrong in YAML | Route to `nemo-build-agent` to inspect and redeploy |
| `agents plugin unavailable` | Plugin not installed | Route to `nemo-build-agent` or `nemo-setup` to install the NeMo Agents plugin extra |

## Gotchas

- **Routing must be explicit.** Silently picking a target and sending a query is the failure mode this skill exists to prevent. Announce first.
- **Use an explicit deployment name.** `--agent-deployment` avoids ambiguity when one Agent entity has multiple deployments.
- **Keep agent and model chat distinct.** Offer `nemo chat` only when the user explicitly chooses a raw model query.
- **Use `curl` only for the pre-flight health probe.** The CLI is the documented interface for agent operations. Hand-rolled HTTP is not a substitute.
- **Do not promise session continuity.** Reusing a deployment target is not the same as resuming a specific multi-turn session.
