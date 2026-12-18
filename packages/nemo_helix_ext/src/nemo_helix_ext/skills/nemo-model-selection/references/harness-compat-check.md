<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Harness compatibility probe commands

Run only after the user explicitly confirms the billable inference calls (see `SKILL.md` Step 1.5).

For a Platform-routed OpenAI-compatible candidate, use the context-aware CLI
rather than a hardcoded URL. Start from the exact `id` returned by
`nemo inference models list` (`workspace/name`). The positional NAME of
`nemo inference gateway model post` is a URL path segment and the gateway
rejects a `/` in it, so pass the workspace with `--workspace` and only the part
after the `/` as NAME. Keep the full id in the request body `model`:

```bash
MODEL_ID="<id-from-nemo-inference-models-list>"   # workspace/name
MODEL_WS="${MODEL_ID%%/*}"
MODEL_NAME="${MODEL_ID#*/}"
```

## Codex

```bash
nemo inference gateway model post v1/responses "$MODEL_NAME" --workspace "$MODEL_WS" \
  --body "{\"model\":\"$MODEL_ID\",\"input\":\"Reply with exactly: compatibility check\"}"
```

## Hermes or an OpenAI-compatible DeepAgents configuration

A plain chat reply does not show that a model can serve an agent. The harness
sends tool definitions with its requests: DeepAgents sends its built-in file
tools on every request, including for an agent that declares no tools of its
own. A model can answer a chat request and still return nothing when tools are
on offer, print the tool call as text, or reject the tool result.

The check is one tool round trip, in two requests. The model is asked a
question it can only answer by calling a tool. Its own call is then sent back
with a result, and the reply has to contain that result. Requires `jq`.

```bash
CODE="HELIX-4417"

chat() {
  nemo inference gateway model post v1/chat/completions "$MODEL_NAME" \
    --workspace "$MODEL_WS" --output-format json --body "$1"
}

REQUEST=$(jq -n --arg model "$MODEL_ID" '{
  model: $model, max_tokens: 1024, tool_choice: "auto",
  messages: [
    {role: "system", content: "Always call the provided tool. Never answer from memory."},
    {role: "user", content: "Call lookup_secret_code and reply with the code it returns."}
  ],
  tools: [{type: "function", function: {
    name: "lookup_secret_code",
    description: "Return the secret code for this session. It is the only source of the code.",
    parameters: {type: "object", properties: {}, required: []}
  }}]
}')

if ! FIRST=$(chat "$REQUEST"); then
  echo "FAIL: the request with a tool was rejected"
elif ! CALLS=$(printf '%s\n' "$FIRST" | jq -ce '.choices[0].message.tool_calls | select(type == "array" and length > 0)'); then
  echo "FAIL: answered without calling the tool"
elif ! printf '%s\n' "$CALLS" | jq -e 'all(.[]; .function.name == "lookup_secret_code" and
    ((.function.arguments // "") as $a | $a == "" or ($a | try fromjson catch null | type) == "object"))' >/dev/null; then
  echo "FAIL: the tool call cannot be run"
elif ! SECOND=$(chat "$(printf '%s\n' "$REQUEST" | jq --argjson calls "$CALLS" --arg code "$CODE" '
    .messages += [{role: "assistant", content: null, tool_calls: $calls}]
      + [$calls[] | {role: "tool", tool_call_id: .id, content: [{type: "text", text: $code}]}]')"); then
  echo "FAIL: the tool result was rejected"
elif printf '%s\n' "$SECOND" | jq -e --arg code "$CODE" '.choices[0].message.content // "" | tostring | contains($code)' >/dev/null; then
  echo "PASS"
else
  echo "FAIL: did not answer from the tool result"
fi
```

| Output | Meaning | Action |
|---|---|---|
| `PASS` | The model called the tool, accepted the result, and answered from it | The candidate is compatible |
| `FAIL: the request with a tool was rejected` | The route returned an error for a request that carries `tools`. The CLI prints the status | Exclude the candidate, unless the error is transient |
| `FAIL: answered without calling the tool` | The reply has no `tool_calls`. Either the model did not call the tool, or its serving stack returned the call as text | Exclude the candidate |
| `FAIL: the tool call cannot be run` | A call names a tool that was not offered, or its arguments are neither empty nor a JSON object | Exclude the candidate |
| `FAIL: the tool result was rejected` | The model called the tool, then the route returned an error for the tool message. The CLI prints the status | Exclude the candidate, unless the error is transient |
| `FAIL: did not answer from the tool result` | The second reply is empty or does not contain the code | Exclude the candidate |

A `429`, a timeout or a `5xx` on either request can be transient. Run the
check once more, and exclude the candidate if it fails the same way.

The CLI resends a request that times out, is rate limited or gets a `5xx`, up
to two more times. A request that timed out may still have run, so one check
can make more than two billable calls.

Two settings in the request matter:

- `max_tokens` is 1024. A reasoning model thinks before it calls, and a small
  cap ends the reply before the call. If an endpoint rejects `max_tokens` with
  a `400` asking for `max_completion_tokens` (for example OpenAI reasoning
  models), rerun the same tool round trip with `max_completion_tokens: 1024`
  instead.
- The tool result is a list of text parts, the form an MCP tool result takes.
  Some serving stacks accept a string result and reject this form.

Do not fall back to a request without tools when this check fails.

## After the check passes

When the probe passes, write `$MODEL_NAME`, not `$MODEL_ID`, to
`models.default.model`. A deploy binds the agent to the gateway route of the
workspace it deploys into. That route strips only its own workspace prefix
from the request `model`, so a `workspace/name` id from another workspace's
listing fails. The bare name resolves against the deploy workspace, and it is
the form the repo's example `agent.yaml` files use.

