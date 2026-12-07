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
script is not part of the installed skill; reinstall the updated skill to use
its new cache.
