# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Kept apart from gliner_detector: importing Anonymizer loads data_designer and nltk."""

from __future__ import annotations

import os
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from anonymizer.interface.anonymizer import Anonymizer
from anonymizer.interface.factory import NativeGliner, create_anonymizer
from data_designer.config.models import ModelProvider as DDModelProvider
from nemo_anonymizer_plugin.app.gliner_detector import hf_hub_offline

# Upstream's runtime keeps transformers on 4.x, which calls torch.jit.script; torch 2.16 removed it.
GLINER_RUNTIME_CONSTRAINTS = ("torch<2.16",)
_CONSTRAINT_ENV_VARS = ("PIP_CONSTRAINT", "UV_CONSTRAINT")

# The build contexts mutate os.environ, so concurrent builds must not interleave around the child spawn.
_build_lock = threading.Lock()


@contextmanager
def gliner_runtime_constraints() -> Generator[None, None, None]:
    """Constrain upstream's isolated GLiNER2 runtime install, whichever installer it picks."""
    with tempfile.TemporaryDirectory(prefix="gliner-constraints-") as directory:
        constraints = Path(directory) / "constraints.txt"
        constraints.write_text("\n".join(GLINER_RUNTIME_CONSTRAINTS) + "\n")
        previous = {name: os.environ.get(name) for name in _CONSTRAINT_ENV_VARS}
        for name, value in previous.items():
            os.environ[name] = " ".join(filter(None, (value, str(constraints))))
        try:
            yield
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def build_gliner_anonymizer(
    *,
    model_configs_yaml: str,
    dd_providers: list[DDModelProvider] | None,
    artifact_path: str | Path | None = None,
) -> Anonymizer:
    """Anonymizer backed by upstream's GLiNER2 runtime; weights must already be cached."""
    # Offline only while the child spawns (it snapshots the env), so it loads cached weights.
    with _build_lock, hf_hub_offline(), gliner_runtime_constraints():
        return create_anonymizer(
            gliner=NativeGliner(device="cpu"),
            model_configs=model_configs_yaml,
            model_providers=dd_providers,
            artifact_path=artifact_path,
        )
