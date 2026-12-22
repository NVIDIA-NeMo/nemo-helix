<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# DeepSWE with a Gym environment FileSet

Prepare inputs on a trusted machine in the NeMo workspace. Keep the output private. The environment contains grading programs and solutions. Only the selected instructions and public task metadata go to the taskset. The agent uses no model for golden verification.

```sh
export GYM=/path/to/Gym
export SOURCE=/path/to/deep-swe
export BUILD=/private/path/to/new-build
# Use clean checkouts at the indicated revisions.
git -C "$GYM" rev-parse HEAD     # b4c8b03daf3f531ee0e43ab6bcbbd0306c013e25
git -C "$SOURCE" rev-parse HEAD  # 435ee89ec2f2e2289f33b0da4f992f0b7b7266b9
export PYTHONPATH="$GYM:plugins/nemo-evals/examples"
curl --fail --location 'https://files.pythonhosted.org/packages/99/91/8acff4f5e50511b911bbccb72b8628a49c68ce14148cd9f6431094859a90/annotated_types-0.8.0-py3-none-any.whl' -o "$BUILD.whl"
uv run --frozen python -m deepswe_gym.deepswe "$GYM" "$SOURCE" "$BUILD" --wheel "$BUILD.whl"
shasum -a 256 "$BUILD/approval.json"
```

Repeat in a different directory and compare approval records before publication. Save the approved SHA-256 separately. The builder verifies the annotated-types wheel against the host lock. The wheels-v1 package uses the image's prebuilt Gym environment offline. The default is three tasks. Use `--full` for the 113-task rehearsal after capacity qualification. The builder checks every task's timeouts in either mode.

Use an authenticated `NemoClient` with permission to publish private environments, tasks and tasksets. Supply a dedicated sandboxed Gym profile with the paired host image and broker installed. Run publication once per approved build. The example below submits a diagnostic golden run.

```python
from pathlib import Path
from deepswe_gym.submit import golden_request, publish, submit_once

workspace = "deepswe-e2e"
environment, suite = publish(client, workspace, Path(build), approved_sha256)
import json
approval = json.loads((Path(build) / "approval.json").read_text())
request = golden_request(workspace, profile, run_id, environment, suite,
                         approval["digest"], approval["concurrency"])
job = submit_once(client, workspace, request)
print(job.name)
```

Use a new run ID for each authorized run. If the reply is lost, look up the original job by workspace and name before taking any further action. The host checks the pinned environment digest before starting Gym. Treat staging, launch and verifier evidence as separate checks.

Run `tests/unit/test_deepswe.py` in the NeMo workspace. Run `test_golden.py` with pytest and asyncio auto mode in the pinned Gym environment.
