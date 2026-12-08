<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Staleness notice (Step 5)

```txt
The benchmark cache was generated on <date from generated_at>. LLM rankings
shift often. Check the current leaderboards for newer measurements.

Raw leaderboards:
  Tool calling:        https://gorilla.cs.berkeley.edu/leaderboard.html
  Human preference:    https://lmarena.ai
                       (live Elo data: huggingface.co/datasets/lmarena-ai/leaderboard-dataset)
```

For maintainers: from the NeMo Helix source checkout root, run
`uv run scripts/refresh-benchmark-cache.py` to update the source cache. This
script is not part of the installed skill. From the same bootstrapped checkout,
use `.venv/bin/nemo skills install --skill nemo-model-selection` with the
original install target. For example, add `--agent claude --project-dir
/path/to/project` for a Claude project install, or `--path /path/to/skills`
for a custom skills directory. Running an older wheel's `nemo` instead would
copy that wheel's cache.
