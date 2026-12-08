# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Register an opensandbox executor with the opensandbox SDK unimportable.

Run as a script in a fresh interpreter by test_registry.py, so imports already performed by
pytest cannot hide the missing dependency.
"""

from __future__ import annotations

import sys


def main() -> None:
    sys.modules["opensandbox"] = None  # ty: ignore[invalid-assignment]

    import pytest
    from nemo_deployments_plugin.backends.registry import ExecutorNotFoundError, ExecutorRegistry, ExecutorSpec
    from nemo_helix_plugin.client.client import AsyncNemoClient

    client = AsyncNemoClient(base_url="http://localhost:8080")
    registry = ExecutorRegistry.from_config(
        client,
        [ExecutorSpec(name="sandbox-local", backend="opensandbox", config={})],
    )
    with pytest.raises(ExecutorNotFoundError, match=r"opensandbox>=1\.2\.0"):
        registry.resolve("sandbox-local")


if __name__ == "__main__":
    main()
