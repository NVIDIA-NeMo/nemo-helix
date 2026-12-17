# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Kept apart from gliner_detector: importing Anonymizer loads data_designer and nltk."""

from __future__ import annotations

from pathlib import Path

from anonymizer.interface.anonymizer import Anonymizer
from data_designer.config.models import ModelProvider as DDModelProvider
from nemo_anonymizer_plugin.app.gliner_detector import hf_hub_offline


def build_gliner_anonymizer(
    *,
    model_configs_yaml: str,
    dd_providers: list[DDModelProvider] | None,
    artifact_path: str | Path | None = None,
) -> Anonymizer:
    """Anonymizer backed by upstream's GLiNER2 runtime; weights must already be cached."""
    from anonymizer.interface.factory import NativeGliner, create_anonymizer

    # The runtime child inherits offline mode and loads the weights cached through Files.
    with hf_hub_offline():
        return create_anonymizer(
            gliner=NativeGliner(device="cpu"),
            model_configs=model_configs_yaml,
            model_providers=dd_providers,
            artifact_path=artifact_path,
        )
