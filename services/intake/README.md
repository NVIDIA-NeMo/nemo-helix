<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Intake Service

Intake is the telemetry ingestion and read API for NeMo Helix. It stores span
and trace data in ClickHouse, accepts OpenTelemetry traces, and supports
post-hoc annotations and evaluator result lookup.

## API Surface

Active v2 workspace endpoints:

- `GET /apis/intake/v2/workspaces/{workspace}/spans`
- `GET /apis/intake/v2/workspaces/{workspace}/spans/groups`
- `GET /apis/intake/v2/workspaces/{workspace}/spans/{span_id}`
- `GET /apis/intake/v2/workspaces/{workspace}/sessions/{id}`
- `GET /apis/intake/v2/workspaces/{workspace}/traces`
- `GET /apis/intake/v2/workspaces/{workspace}/traces/{id}`
- `GET /apis/intake/v2/workspaces/{workspace}/annotations`
- `POST /apis/intake/v2/workspaces/{workspace}/annotations`
- `DELETE /apis/intake/v2/workspaces/{workspace}/annotations/{annotation_id}`
- `GET`/`POST /apis/intake/v2/workspaces/{workspace}/evaluator-results`
- `POST`/`GET /apis/intake/v2/workspaces/{workspace}/experiment-groups` (+ `GET`/`PUT`/`DELETE .../{name}`)
- `POST`/`GET /apis/intake/v2/workspaces/{workspace}/evaluations` (+ `GET`/`PUT`/`DELETE .../{name}`, `.../{name}/pin`, `.../{name}/sessions`)
- `POST /apis/intake/v2/workspaces/{workspace}/ingest/otlp/v1/traces`
- `POST /apis/intake/v2/workspaces/{workspace}/ingest/chat-completions`
- `POST /apis/intake/v2/workspaces/{workspace}/ingest/atif`
- `POST /apis/intake/v2/workspaces/{workspace}/ingest/spans`

## Logging experiment data (end-to-end)

The Experiments feature captures evaluation runs as leaderboard rows. The flow:

1. Create an **Experiment Group** — `POST /experiment-groups`.
2. Create an **Evaluation** under it — `POST /evaluations`. Use the Evaluation's `name` when
   associating telemetry with it.
3. Log traces + evaluator results to an ingest endpoint. The Evaluation must exist first. Attach
   evaluation identity per endpoint: **ATIF/Harbor** and **chat-completions** carry it in the JSON body
   as `evaluation_context = {evaluation_name, test_case_name}`; **OTLP** carries it as root-span attributes
   `nemo.evaluation.name` (the Evaluation name) and `nemo.test_case.name`.
4. Read the rollups — `GET /evaluations/{name}` and `.../{name}/sessions` — or view them in Studio
   (behind the `VITE_FF_EXPERIMENT` flag).

For the step-by-step guide with copy-pasteable payloads for all three ingest endpoints, the Harbor
mapping, and a troubleshooting table, see the **`nemo-experiments-upload`** agent skill:
`packages/nemo_helix_ext/src/nemo_helix_ext/skills/nemo-experiments-upload/`.

> Naming note: the entity/API is mid-rename. The API surfaces "Evaluation" and "Experiment Group",
> but the stored entity is still `Experiment`. The OTLP evaluation attribute key is
> `nemo.evaluation.name`. This doc follows the current in-code naming.

## Importing historical observability data

`POST /apis/intake/v2/workspaces/{workspace}/ingest/spans` accepts a provider-neutral JSON batch of
1–1000 spans. It supports arbitrary provider IDs, parent references outside the batch, structured
input/output, semantic attributes, and lossless native JSON for unmodeled attributes. Reposting the
same `(workspace, session_id, source, trace_id, span_id)` updates the logical span.

Customers should use the `nemo-intake` skill's bundled MLflow, LangSmith, Phoenix, and Braintrust
scripts. They page bounded provider exports, write spans before scores/annotations, retain native
provider records under namespaced raw attributes, deduplicate annotations, and query imported IDs
back before reporting success. Intake rejects spans outside its 90-day observation-time retention
window with `422` before writing any part of the batch. Increase the ClickHouse `spans` and
`trace_index` TTLs before importing older data.

## Counting model usage once

A model call can reach Intake more than once: the agent reports it in its own trace, and the
Inference Gateway, when a recording middleware is attached, records it too. Two span attributes,
defined in `nemo_helix_plugin.intake.span_attributes` so producers can import them, tell Intake
which record to count:

| Attribute | Set on | Means |
|---|---|---|
| `nemo.inference_gateway.call` | The gateway's span for one upstream call | This span carries the usage the provider reported for the call |
| `nemo.usage.superseded_by_gateway` | The root of an agent's own trace | The gateway recorded this trace's calls in another trace of the same session |

Where the gateway's record lands depends on whether the agent sends a W3C `traceparent`:

- **One trace.** With a `traceparent`, the gateway's span sits beneath the agent's span for the same
  call. Gateway call spans are the trace's first usage tier, so they replace the agent's spans for
  those calls. If any gateway call span in the trace lacks usage, the trace counts the agent's spans
  instead, so no call is dropped or counted twice.
- **Two traces.** Without one, the gateway's spans form their own trace in the session, beside the
  agent's trace. The producer marks the agent's trace as superseded. Per metric, once any trace in
  the session gets that metric from gateway call spans, marked traces stop adding it to the session.

Intake can't tell on its own whether two traces in a session describe the same calls; a session can
hold several traces whose usage really does add up. That is why superseding is an explicit marker
set by the producer, which knows it routed the agent through a recording gateway model.

A marked trace keeps its own totals. It still adds a metric the gateway doesn't report, such as
cost, and every metric when no gateway span in the session reported it. Traces with neither
attribute are counted as they always were.

The tier order and the SQL behind these rules are in `src/nhx/intake/spans/span_rollups.py`.

## Local Development

Run these commands from the repository root unless a command says otherwise.
Intake tests rely on shared platform test helpers, so use the root `uv`
environment instead of package-scoped `uv run --package ...` commands.

Prerequisite for the managed local database: Docker must be installed and the
Docker daemon must be running.

Intake is tested and profiled on ClickHouse 26.3 LTS. Other ClickHouse versions
may not be supported.

The managed image is pinned by tag and digest to ClickHouse 26.3.62.3, which
fixes CVE-2026-116366 (unauthenticated remote code execution). Do not run an
older 26.3 build. When Intake finds its managed container on an older
`clickhouse/clickhouse-server:26.3[.x]` image, it replaces the container on
startup and keeps the data directory. It does not replace containers from
another image repository or release line, the `run_clickhouse.sh`
compatibility container, or any container while `NHX_INTAKE_CLICKHOUSE_IMAGE`
is set. Those block startup until you remove them with
`uv run python -m nhx.intake.local_clickhouse --remove`, which keeps the data
directory.

Start Intake with the platform runner. When `NHX_INTAKE_CLICKHOUSE_URL` is not
set and the configured URL is the default `http://localhost:8123`, Intake
automatically provisions a ClickHouse container before initializing its client:

```bash
uv run nemo services run \
  --services auth,entities,intake \
  --host 127.0.0.1 \
  --port 8000
```

The container is owned by the resolved NeMo data directory, publishes ClickHouse
on a Docker-assigned loopback port, and is reused by platform processes sharing
that data directory. Its data is stored below `$NHX_DATA_DIR/intake-clickhouse/`
(or the normal NeMo data directory when `NHX_DATA_DIR` is unset). Graceful
platform shutdown stops the container without removing it or its data; later
startups restart and reuse it. A hard process termination can leave it running.
The managed lifecycle assumes only one active local platform runner uses a given
data directory. The data directory contains a durable identity marker; Intake replaces rather than
reattaches a stale container after that directory has been deleted and
recreated. Replacing a container does not delete the current directory. Only an
explicitly confirmed full data teardown deletes the default storage under the
NeMo data directory, after removing the managed container. An explicitly
configured `NHX_INTAKE_CLICKHOUSE_DATA_DIR` outside the NeMo data directory is
never deleted by platform teardown.

The managed image and storage location can be overridden through the typed
Intake configuration surface:

```bash
export NHX_INTAKE_CLICKHOUSE_IMAGE=clickhouse/clickhouse-server:26.3.62.3
export NHX_INTAKE_CLICKHOUSE_DATA_DIR=/path/to/clickhouse-data
```

Intake does not change permissions on an explicitly configured data directory.
Changing `NHX_INTAKE_CLICKHOUSE_USER` or
`NHX_INTAKE_CLICKHOUSE_PASSWORD` requires removing the existing managed
container so it can be provisioned with the new credentials; removing the
container does not remove its bind-mounted data. If the image is not installed
locally, startup logs announce the synchronous image pull before it begins.

If Docker is unavailable, Intake still starts, but ClickHouse-backed endpoints
return `503`. Start Docker Desktop on macOS/Windows or the Docker service on
Linux, then rerun `nemo setup` or restart `nemo services run`.

To use an operator-managed ClickHouse and bypass Docker provisioning entirely,
set its URL explicitly before starting the platform:

```bash
export NHX_INTAKE_CLICKHOUSE_URL=https://clickhouse.example.com:8443
```

`services/intake/scripts/spans/run_clickhouse.sh` remains available for callers
that need the historical `nhx-intake-clickhouse` name, fixed localhost ports
`8123`/`9000`, and repository-local data under `tmp/intake-clickhouse`. Point
Intake at that compatibility container explicitly:

```bash
services/intake/scripts/spans/run_clickhouse.sh
NHX_INTAKE_CLICKHOUSE_URL=http://localhost:8123 uv run nemo services run
```

Remove a compatibility container with its wrapper so the same data directory
is targeted, or pass the directory explicitly to the underlying command:

```bash
services/intake/scripts/spans/run_clickhouse.sh --remove
uv run python -m nhx.intake.local_clickhouse --remove --data-dir /path/to/clickhouse-data
```

Running `python -m nhx.intake.local_clickhouse` without compatibility flags uses
the normal managed container naming and dynamic loopback port behavior.

In another terminal, start Studio from the `web/` workspace with the Intake
feature flag enabled:

```bash
VITEST=true VITE_FF_INTAKE_ENABLED=true VITE_PLATFORM_BASE_URL=http://localhost:8000 \
  pnpm --filter nemo-studio-ui start -- --host 127.0.0.1
```

The Studio dev server is available at
`http://127.0.0.1:5173/workspaces/default/intake/traces`.

Configure your local OTLP/HTTP trace exporter, NeMo relay, or collector to send
spans to Intake:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:8000/apis/intake/v2/workspaces/default/ingest/otlp/v1/traces
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Send a minimal OTLP trace after the service is running:

```bash
uv run services/intake/examples/send_otel_sample.py
```

Read it back:

```bash
curl -i "http://127.0.0.1:8000/apis/intake/v2/workspaces/default/spans?filter[session_id]=sample-session"
```

### Filter spans and traces by attributes

Use the existing `filter` parameter to match stored span attribute key/value pairs:

```bash
curl -G 'http://127.0.0.1:8000/apis/intake/v2/workspaces/default/spans' \
  --data-urlencode 'filter={"attributes":{"label.source":"relay","label.task":"pick-place"}}'
curl -G 'http://127.0.0.1:8000/apis/intake/v2/workspaces/default/traces' \
  --data-urlencode 'filter={"attributes":{"label.source":"relay","label.task":"pick-place"}}'
```

Dotted keys are literal stored attribute names. Bracket notation also works:
`filter[attributes][label.source]=relay`. Combine attributes with existing filters,
for example `session_id`, in the same JSON object. Values use exact, type-sensitive
equality: JSON numbers match the numeric bag, booleans match the boolean bag, and
strings match the string bag. Use the **top-level JSON `filter` form** for numbers,
booleans, empty strings, or strings containing commas. The shared bracket parser
turns an empty value into null and splits comma-containing values into lists;
these are rejected rather than matched as literal strings. Bracket values beginning
with `{` or `[` are parsed as JSON objects/arrays, not literal strings, so use the
top-level JSON form for those strings as well. JSON-quoted scalar bracket values
are not decoded. For example, use `filter={"attributes":{"k":"a,b"}}`.

The generated web SDK serializes object filters as deepObject brackets: passing
`{ attributes: { n: 5 } }` does **not** preserve the numeric type on the wire. Use
a top-level JSON-encoded `filter` string when constructing requests that need
typed values. The typed Python client already JSON-encodes its filter objects.

Missing keys never match zero, `false`, or an empty string. Null, arrays,
non-equality operators, OR, and NOT are not supported.

All pairs must match on **one live span**. Trace filtering can match a child span;
root-only filters such as `status` and `started_at` keep their existing meaning.
Filtering happens before counting and pagination, in every response mode. Trace
rollups still include **all** live spans, not just matching spans. Span groups use
the same attribute filters and count only matching spans. The trace metrics endpoint
(`/traces/metrics`) accepts the same attribute syntax and aggregates full matching
traces, with its existing default seven-day window. Attribute qualification first
selects candidate trace identities using the root filters, then restricts spans by
those session/trace identities. Root time bounds are not copied onto child spans:
a matching child after the root's upper time bound still qualifies its trace.
Unbounded list queries remain unbounded, and count and page queries each perform
qualification; use root time, session, or trace filters to narrow large-workspace reads.

Keys address the stored typed attribute bags. Source aliases consumed during
normalization and fields nested inside serialized JSON payloads are not searched;
use existing semantic filters such as `model` for normalized fields.

Seed an Experiment rollup and read it back:

```bash
uv run services/intake/scripts/spans/seed_experiment_rollup_data.py
curl -s "http://127.0.0.1:8000/apis/intake/v2/workspaces/default/evaluations/rollup-smoke-exp" | jq

# Optional larger local workload.
uv run services/intake/scripts/spans/seed_experiment_rollup_data.py \
  --experiment experiment-name \
  --base-url http://127.0.0.1:8000 \
  --runs 10 \
  --cases-per-run 10
```

## Testing

Focused route-surface test:

```bash
uv run --frozen pytest services/intake/tests/integration/test_intake.py -q
```

Focused ingest/read tests:

```bash
uv run --frozen pytest \
  services/intake/tests/integration/spans/test_chat_completions_ingest.py \
  services/intake/tests/test_atif_v17.py \
  -q
```

Run the full Intake service test suite:

```bash
make test-service SERVICE=intake
```

## Generated API Artifacts

Run `make refresh-openapi` after Intake route or schema changes.

## Trace identity and historical collisions

Trace reads and evaluation usage rollups keep `(workspace, session_id, source_format,
trace_id)` together. When opening a trace from a session, pass `session_id` to
`GET /apis/intake/v2/workspaces/{workspace}/traces/{id}`. An omitted session remains
supported for IDs belonging to one session; IDs present in multiple sessions return
`409` with a request to supply `session_id`. A supplied session never falls back to a
trace in another session. Workspace authorization applies to both forms. Individual span detail reads
(`GET /apis/intake/v2/workspaces/{workspace}/spans/{span_id}`) accept the same
optional session and return `409` for an unscoped span ID shared by sessions.

Root selection, page hydration, span usage, and evaluation agent/model facets are
partitioned by session. Reingesting a span updates its session's rollups without
choosing a different session as the winner for the same trace/span IDs.

This is a query correction, not a storage migration. The current `trace_index`
ReplacingMergeTree sorting/replacement key omits `session_id`. Historical records
with different root start times remain distinguishable and are covered by these
queries. If two sessions have the same physical replacement key (including the root
start time), `FINAL` or a background merge can already have discarded one row. Stop
any proposed metadata replay in that case: query changes cannot recover the lost
identity, and replaying it against the existing key can replace another session.
Before such a repair, operators must review a separate migration proposal that adds
session identity to the physical key, inventories surviving rows and authoritative
source evidence, validates counts and identity in a replacement table, and defines
an explicit cutover and rollback. No migration or replay runs automatically.
