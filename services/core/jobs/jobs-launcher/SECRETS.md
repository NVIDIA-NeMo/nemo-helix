<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Secrets Injection Feature

The jobs-launcher now supports automatic secret injection from the NeMo Helix Secrets API into subprocess environment variables.

## Configuration

The feature uses three environment variables:

1. **`NEMO_JOB_SECRETS`** (required) - A comma-separated list of secret references, e.g  `NEMO_JOB_SECRETS='ENV_VAR=workspace/secret_name#secret_id,OTHER_ENV_VAR=workspace/other_secret_name#other_secret_id'`
2. **`NHX_SECRETS_URL`** (required when NEMO_JOB_SECRETS is set) - The base URL of the NeMo Helix API (e.g., `http://localhost:8080`)
3. **`NHX_PRINCIPAL`** (optional) - JSON containing auth context for authenticated API calls, e.g. `{"id":"user@example.com","email":"user@example.com","groups":["team-a"]}`

The launcher uses configured workload credentials, an access-token file, or the creator in `NHX_PRINCIPAL`. If none is configured, it sends an anonymous request without auth discovery; the Secrets API enforces the platform's authentication and permission settings. Anonymous requests support internal HTTP service URLs. URL-embedded credentials are rejected for anonymous Secret requests. A configured credential that fails is an error, and a failed Secret request prevents the subprocess from starting.

## Usage Example

```bash
# Set the required environment variables
export NHX_SECRETS_URL="http://localhost:8080"
export NEMO_JOB_SECRETS="HF_TOKEN=default/hf-token#secret-1a2b,WANDB_API_KEY=default/wandb-key#secret-3c4d"
export NHX_PRINCIPAL='{"id":"user@example.com"}'

# Run your command - secrets will be injected as environment variables
jobs-launcher run python train.py
```

## How It Works

1. The launcher parses the `NEMO_JOB_SECRETS` environment variable
2. For each secret reference (e.g., `HF_TOKEN=default/hf-token#secret-1a2b`):
   - Extracts the environment variable name (`HF_TOKEN`), secret reference (`default/hf-token`) and secret ID (`secret-1a2b`)
   - Calls the NeMo Helix API: `GET /apis/secrets/v2/workspaces/default/secrets/hf-token/access`
   - Checks that the returned secret has the expected ID, then takes its value
   - Creates an environment variable: `HF_TOKEN=<secret-value>`
3. The subprocess is launched with all inherited environment variables plus the fetched secrets

## Secret Reference Format

Each secret reference must follow the format: `ENV_VAR=workspace/secret_name#secret_id`

The environment variable name (left side of `=`) is what gets set in the subprocess environment.
The workspace/secret_name (between `=` and `#`) is what gets fetched from the API.
The secret ID (after `#`) is the ID the Jobs service recorded for the secret when it authorized the job. Updating a secret's value keeps its ID; a secret deleted and created again under the same name gets a new one, and the launcher refuses it. The ID is empty (`ENV_VAR=system/ngc-api-key#`) for the platform's default NGC API key, which is read from the environment. A reference without `#` comes from a step authorized before IDs were recorded, and the launcher refuses it. The Secrets API must return the ID with the value: a response without one is refused, and only an explicit `null` matches an empty ID.

The format is strict, and the Python subprocess runtime parses it the same way (`cmd/testdata/secret_references.json` holds the cases both run): entries may be padded with spaces and tabs only; the environment variable name is a plain identifier; the reference has exactly one `=` and one `/`; the workspace and name are percent-encoded, so a name holding `,`, `=`, `#`, a space or `$` survives transport and Kubernetes variable expansion (`ngc api key` is written `ngc%20api%20key`), and must decode to valid UTF-8 with no `/`; and the ID contains only letters, digits, `_`, `.` and `-`. The Secrets API response is read by its exact `id` and `value` keys, and is refused unless it is one JSON value in valid UTF-8 with no lone UTF-16 surrogate escape in either field.

The Jobs controller and the launcher must understand the same format. A launcher built before secret IDs were added reads `name#id` as part of the Secret's name, so its fetch fails and the step does not start. If an execution profile pins `launcher_image` or `launcher_tool_path`, upgrade that launcher with the platform.

Examples:

- `HF_TOKEN=default/hf-token#secret-1a2b` - Fetches secret "hf-token" from "default" workspace, checks its ID is `secret-1a2b`, and sets it as HF_TOKEN
- `DATABASE_PASSWORD=production/db-pass#secret-5e6f` - Fetches secret "db-pass" from "production" workspace, checks its ID is `secret-5e6f`, and sets it as DATABASE_PASSWORD

Multiple secrets are separated by commas:

```bash
export NEMO_JOB_SECRETS="HF_TOKEN=default/hf-token#secret-1a2b,WANDB_API_KEY=default/wandb-key#secret-3c4d,DB_PASS=production/db-password#secret-5e6f"
```

## Error Handling

The launcher will exit with an error if:

- `NEMO_JOB_SECRETS` is set but `NHX_SECRETS_URL` is missing
- A secret reference has an invalid format, or has no secret ID
- A fetched secret's ID differs from the reference's: the secret was deleted and created again after the job was submitted. Resubmit the job.
- The API returns an error (e.g., secret not found, authentication failure)
- Network connectivity issues occur

## Logging

The launcher logs secret retrieval operations:

```
[launcher] Fetching secret HF_TOKEN from workspace default...
[launcher] Successfully fetched secret HF_TOKEN
[launcher] Injected 2 secret(s) as environment variables
```

Note: The actual secret values are never logged.
