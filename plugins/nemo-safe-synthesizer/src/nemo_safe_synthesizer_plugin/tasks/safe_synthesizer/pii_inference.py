# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Point Safe Synthesizer's PII inference at the job's model provider."""

from dataclasses import dataclass

from nemo_safe_synthesizer.config.inference_environment import InferenceEnvironment
from nemo_safe_synthesizer.config.job import SafeSynthesizerParameters

# Matches the auth proxy's 300s read timeout; reasoning models outlast NSS's 60s default.
PII_INFERENCE_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class PiiInference:
    """The model provider route and model that Safe Synthesizer's PII inference calls."""

    endpoint_url: str
    model_id: str


def pii_replay_needs_local_llm(config: SafeSynthesizerParameters, pii_inference: PiiInference | None) -> bool:
    """Return whether evaluation would start an LLM in the task container to detect PII for the replay check."""
    return config.replace_pii is None and pii_inference is None and config.evaluation.pii_replay_enabled


def inference_environment(pii_inference: PiiInference | None) -> InferenceEnvironment | None:
    """Return the Safe Synthesizer inference settings for ``pii_inference``, or None to leave them to NSS."""
    if pii_inference is None:
        return None
    return InferenceEnvironment(
        endpoint=pii_inference.endpoint_url,
        model_id=pii_inference.model_id,
        timeout_seconds=PII_INFERENCE_TIMEOUT_SECONDS,
    )
