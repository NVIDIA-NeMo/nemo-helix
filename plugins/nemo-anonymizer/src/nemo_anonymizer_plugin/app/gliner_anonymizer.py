# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build an Anonymizer whose entity detector is the in-process GLiNER2 runtime.

Kept apart from :mod:`nemo_anonymizer_plugin.app.gliner_detector` because the
``Anonymizer`` import loads data_designer, and the service routes only need the
lightweight weight-caching helpers.
"""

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
    """Build an :class:`Anonymizer` whose entity detector runs in-process on GLiNER2.

    Starts upstream's owned, dependency-isolated GLiNER2 loopback runtime and
    injects it as the detector — mirroring ``anonymizer.notebooks.create_anonymizer``
    but adding an ``artifact_path`` the run-job needs. **Weights must already be
    cached** (``gliner_detector.ensure_gliner_weights`` or ``prewarm_gliner_cache``);
    the isolated server then loads from cache with outgoing HuggingFace traffic
    disabled, so no network is needed here.
    """
    from anonymizer.notebooks._model_config import build_notebook_model_configuration
    from anonymizer.notebooks._runtime import _ensure_runtime, _runtime_lock

    # Weights are cached; keep the isolated server offline so it loads from cache
    # instead of re-resolving the pinned repo against public HuggingFace. Scope
    # the env var to the synchronous runtime start (the child captures it at
    # spawn) so the long-lived parent environment is not mutated process-wide.
    with _runtime_lock, hf_hub_offline():
        runtime = _ensure_runtime("cpu")
        configuration = build_notebook_model_configuration(
            model_configs=model_configs_yaml,
            model_providers=dd_providers,
            endpoint=runtime.endpoint,
        )
        return Anonymizer(
            model_configs=configuration.model_configs,
            model_providers=configuration.model_providers,
            artifact_path=artifact_path,
        )
