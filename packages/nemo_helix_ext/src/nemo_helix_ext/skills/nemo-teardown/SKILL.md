---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-teardown
description: "Guided shutdown of NeMo Helix. Three options: stop and keep data, stop and delete platform data, full cleanup. Always confirms before destructive action. Use over generic shutdown or cleanup skills for any NeMo Helix teardown task."
preconditions:
  - nemo_cli_available
  - user_confirmation_required
compatibility: nemo-helix >= 0.1.0; requires the local CLI and lsof. Docker is needed only to remove an Intake-managed local ClickHouse container before a data wipe.
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash Read
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Helix teardown

Shut NeMo Helix down cleanly. Always confirm the destructive choice before running it. Default to the safest option when the user delegates.

## Pre-flight: identify the instance

Run from the instance's working directory. The commands below assume the default scope and port (8080). For a custom instance or port, identify both first and use the matching `services stop --instance <name>` and listener port throughout. Stop and ask if you cannot identify the instance, its owner, or whether another instance uses the same data directory. Do not stop an unrelated listener.

Define this probe for all the checks below (repeat the definition if using a new shell). On macOS and Linux, `lsof` exits 1 with no output when there is no match. A diagnostic, even with exit 0, means the check is inconclusive.

```bash
probe_listeners() (
  errors=$(mktemp) || exit 1
  trap 'rm -f -- "$errors"' EXIT
  status=0
  rows=$(lsof -nP "-iTCP:$1" -sTCP:LISTEN 2>"$errors") || status=$?
  if [ -s "$errors" ]; then
    cat "$errors" >&2; exit 1
  elif [ "$status" -eq 1 ] && [ -z "$rows" ]; then
    exit 0
  elif [ "$status" -eq 0 ] && [ -n "$rows" ]; then
    printf '%s\n' "$rows"
  else
    printf 'Unexpected lsof result (exit %s): %s\n' "$status" "$rows" >&2; exit 1
  fi
)
```

```bash
listeners=$(probe_listeners 8080) || exit 1
if [ -n "$listeners" ]; then
  printf '%s\n' "$listeners"
else
  echo 'No listener on port 8080'
fi
```

Cross-check any listener PID against `.venv/bin/nemo services ls --all`. Instance locks can be stale; neither a lock nor an empty port check alone establishes ownership. If already stopped, there is no need to stop it again. Offer full cleanup only on explicit request. To remove only stopped instance directories and their logs, offer `.venv/bin/nemo services prune` or `.venv/bin/nemo services rm <scope>` instead.

## Step 1: Snapshot state (what's about to be affected)

Show the user EVERYTHING that's currently on this platform so they can decide whether to keep it. Don't ask which option they want until they've seen the snapshot.

```bash
.venv/bin/nemo services ls
.venv/bin/nemo services ls --all
.venv/bin/nemo agents deployments list
.venv/bin/nemo files filesets list
.venv/bin/nemo jobs list
echo "data dir: ${NHX_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/nemo}"
echo "ClickHouse data dir: ${NHX_INTAKE_CLICKHOUSE_DATA_DIR:-${NHX_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/nemo}/intake-clickhouse}"
```

Report deployments, filesets (including eval results and KBs), and jobs with counts. If the platform is stopped and its API cannot be queried, say that the inventory is unavailable, not empty. List local files with `find agents -type f` if `agents/` exists. Include nested Ethos packages and any downloaded filesets.

Show the resolved paths of the platform data directory, ClickHouse data directory, `.venv`, and `agents/` before confirmation. Check the data directory against the instance's effective configuration; if it differs from the path printed above, stop and resolve the discrepancy. **Stop if a deletion target overlaps `agents/` in either direction**, including through symlinks, or if another user's files or a shared data directory might be affected. The CLI config (`~/.config/nhx/config.yaml`) is separate and preserved by all three options; do not include it in cleanup.

## Step 2: Pick an option

| Option | Removed | Kept |
|---|---|---|
| **1. Stop, keep data** (default) | Nothing on disk | Platform data, `.venv`, and `agents/`. Restart with `nemo services run` or `nemo services start`. |
| **2. Stop and delete platform data** | The platform data directory, including the entity-store DB, encryption key, secrets, registered providers, deployed-agent definitions, filesets, eval results, job history, and traces stored there | `.venv`, `agents/`, and any configured ClickHouse data directory outside the platform data directory |
| **3. Full cleanup** | Same as option 2, plus the working directory's `.venv` | `agents/`, including authored files, nested packages and downloaded results; external ClickHouse data as in option 2 |

Options 2 and 3 remove the Intake-managed local ClickHouse container before wiping platform data. Neither is a backup. If the user needs a fileset, download it **while the platform is still running**, into a new directory under `agents/` outside the wipe targets. For example, for a fileset named `eval-results`:

```bash
.venv/bin/nemo files download eval-results --output agents/eval-results/
```

Check that the download succeeded and the expected files are present. If anything the user wants to keep is missing or cannot be exported, stop before the wipe.

## Step 3: Execute

Name the selected option and the exact paths to remove and keep. Wait for “yes” or equivalent.

**All options:** stop the identified instance. `services stop` succeeds if it is already stopped. If it fails, do not continue to cleanup. For a protected foreground instance, ask the user to Ctrl-C in its terminal. Use `--force` only if explicitly authorized for that instance. Never use `pkill`.

```bash
.venv/bin/nemo services stop || exit 1
```

**All options:** repeat the pre-flight `lsof` check now, before ClickHouse removal or file deletion. Proceed only on a successful check with **empty output** (no listener and no diagnostics). If a listener remains, the check fails, or ownership is uncertain, stop and report what you found. For option 1, this completes teardown.

**Options 2 and 3 only:** after the stop and listener checks pass, remove managed ClickHouse and the confirmed platform data directory:

```bash
DATA_DIR="${NHX_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/nemo}"
# Recheck at the point of deletion. Warnings may accompany a zero exit status.
listeners=$(probe_listeners 8080) || exit 1
if [ -n "$listeners" ]; then
  printf 'Listener remains: %s\n' "$listeners" >&2; exit 1
fi
.venv/bin/python - "$DATA_DIR" <<'PY' || exit 1
import sys
from pathlib import Path

data = Path(sys.argv[1]).resolve()
agents = Path('agents').resolve()
venv = Path('.venv').resolve()
if Path.cwd().is_relative_to(data) or Path.home().is_relative_to(data):
    sys.exit(f'Refusing to remove {data}: contains the working or home directory')
for target in (data, venv):
    if agents.is_relative_to(target) or target.is_relative_to(agents):
        sys.exit(f'Refusing to remove {target}: overlaps {agents}')
PY
CLICKHOUSE_DATA_DIR="${NHX_INTAKE_CLICKHOUSE_DATA_DIR:-$DATA_DIR/intake-clickhouse}"
if [ -f "$CLICKHOUSE_DATA_DIR/.nhx-clickhouse-identity" ]; then
  NHX_DATA_DIR="$DATA_DIR" .venv/bin/python -m nhx.intake.local_clickhouse --remove || {
    echo "CLICKHOUSE_CONTAINER_CLEANUP_FAILED — start Docker and retry; data was not deleted"
    exit 1
  }
fi
rm -rf -- "$DATA_DIR" || exit 1
```

**Option 3 only:** once option 2's cleanup succeeds, remove the confirmed virtual environment:

```bash
rm -rf -- .venv
```

Never delete `agents/` as part of teardown. Do not retry a failed removal with `sudo`.

## Step 4: Verify

Repeat the pre-flight listener check; only a successful check with empty output means the port is clear. For options 2 and 3, verify the confirmed data directory is gone. For option 3, also verify `.venv` is gone. Compare `agents/` with the snapshot and confirm any requested exports are still present. Do not report success if a check failed or the service state is unknown.
