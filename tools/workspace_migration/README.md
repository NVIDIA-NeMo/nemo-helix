<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Workspace migration between NeMo Helix deployments

`migrate_workspaces.py` copies workspace data from one NeMo Helix deployment to another using only
the public REST APIs. It does not need Postgres or ClickHouse access. It is a self-contained `uv`
script (inline dependency: `httpx`).

## What it copies

Per workspace, in this order:

| Data | Source API | Target API | Notes |
|---|---|---|---|
| Workspace | `GET /apis/entities/v2/workspaces/{ws}` | `POST /apis/entities/v2/workspaces` | Target name via `--dst-name-template` |
| Insights | `GET /apis/compass/v2/.../insights` | `POST .../insights` | Title, description, agent, status, severity, confidence, updated date, evidence. New ids. |
| Experiments | `GET /apis/intake/v2/.../experiments` | `POST .../experiments` | `insight_id` remapped; `baseline_evaluation_name` set with PUT at the end |
| Evaluations | `GET .../evaluations` (per experiment above 1,000) | `POST .../evaluations` | `experiment_ids` and `parent_evaluation_id` remapped; pins re-applied |
| Spans (traces) | `GET .../spans?mode=detailed` | `POST .../ingest/spans` | Span, trace, and session ids and `source` preserved |
| Evaluator results | `GET .../evaluator-results` | `POST .../evaluator-results` | Server-side id is idempotent |
| Annotations | `GET .../annotations` | `POST .../annotations` | |

Evaluations must exist before their spans and scores are ingested. Intake rollups only count rows
whose ingest time is after the evaluation's `created_at`. The script enforces that order.

Span, trace, and session ids are preserved, so insight evidence, evaluator results, and annotations
still resolve on the target. Insight, experiment, and evaluation ids are assigned by the target;
the script remaps references and records the id maps in `--state-dir`.

## Usage

```bash
# 1. Counts per workspace, including how many spans fall in the target's retention window
uv run migrate_workspaces.py inventory --src-url "$SRC" --all-workspaces

# 2. Copy (resumable; id maps, span cursor, and rejects land in --state-dir)
export DST_TOKEN=...   # and SRC_TOKEN if the source requires auth
uv run migrate_workspaces.py copy --src-url "$SRC" --dst-url "$DST" \
  --workspace team-a --dst-name-template '{name}' --state-dir ./migration-state

# 3. Verify with the same arguments
uv run migrate_workspaces.py verify --src-url "$SRC" --dst-url "$DST" \
  --workspace team-a --dst-name-template '{name}' --state-dir ./migration-state
```

`verify` compares entity and row counts, insight fields and evidence (and that every evidence
trace resolves on the target), evaluation rollups (run and test-case counts, aggregate scores,
token and cost stats, model, agent, and agent-version facets), pins, and a field-by-field sample
of spans.

Useful flags:

| Flag | Purpose |
|---|---|
| `--phases` | Run a subset, e.g. `spans,evaluator-results` |
| `--since`, `--until` | Span time window. `--since` defaults to the target's retention window; `--since all` attempts everything |
| `--dry-run` | Read everything, write nothing |
| `--allow-existing` | Write into a non-empty target workspace that has no resume state (refused by default) |
| `--concurrency` | Parallel POSTs for evaluator results and annotations |
| `--timeout` | Per-request HTTP timeout in seconds |
| `--dst-token-command` | Command that prints a fresh target token; re-run on 401 |

Re-running is safe. Entities are matched by name (insights by agent and title, or the state map),
and span and evaluator-result ingest upsert on their identity.

## Authentication

Tokens are sent as `Authorization: Bearer <token>`.

**Interactive user.** OIDC access tokens are short-lived. For long copies pass
`--dst-token-command ./helix_token.sh`. That helper refreshes the current `nemo` CLI context
under a file lock and prints the token, so parallel processes share one refresh.

**Service account (Scoped Access Key).** A HelixAdmin mints the key. The script calls three API
areas, so the key needs all of them, or no `--scope` at all:

```bash
nemo auth access-keys create --name workspace-migration \
  --service-account workspace-migrator \
  --scope intake,insights,entities \
  --expires-in <duration>
```

A key scoped to `intake` only fails with 403 on workspace and insight calls. Workspace creation
uses the `WorkspaceCreator` role, which is granted to all authenticated principals by default; the
creator becomes Admin of the new workspace. If an admin pre-creates the target workspaces instead,
grant the service account Editor on each one.

## Large workspaces

A single process copies about 150 to 450 spans per second, depending on span size. For workspaces
with millions of spans:

1. Run entity phases first: `--phases insights,experiments,evaluations,annotations`.
2. Then run span time slices in parallel, each with `--phases spans`, its own `--state-dir`, and
   non-overlapping `--since`/`--until`. Seed each slice's state dir with the main run's
   `<workspace>.json` (clear `span_cursor` and `spans_done`) and `<workspace>.src_evaluations.json`,
   so slices reuse the id maps and the source evaluation listing.
3. Run `--phases evaluator-results` as one more parallel process.

## Known limitations

- **Span retention.** Intake rejects direct span ingest older than its retention window (90 days in
  0.11.x) and ClickHouse TTLs those rows away. Older spans cannot be copied through the API;
  insights whose evidence points at them will have unresolvable evidence on the target.
- **Not preserved.** Entity ids (remapped); `created_at` and `created_by` on insights, experiments,
  evaluations, evaluator results, and annotations (relative order is kept); span `ingested_at`.
- **Span fields the read API does not expose.** `agent.version` (restored from the evaluation
  facet when it is unambiguous), gateway-call and usage-superseded flags, and non-standard `cost.*`
  detail keys.
- **Not copied.** Compass analysis configs and run statuses, models, secrets, agents, files, jobs,
  guardrail configs, and workspace members.
- **Source API quirks handled.** Span `started_at` filters are applied at second precision, so the
  script pages in whole-second buckets. Workspace-wide evaluation listing can time out or reject
  more than 1,000 evaluations, so the script falls back to listing per experiment.

## Tests

```bash
uv run pytest tools/workspace_migration/tests -q
```
