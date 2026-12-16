# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deterministic base-vs-tuned uplift eval for customizer GPU e2e tests."""

import json
import logging
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

CHAT_USER_PROMPT_TEMPLATE: dict[str, Any] = {"messages": "{{ item.messages[:-1] }}"}
CHAT_REFERENCE_TEMPLATE = "{{ item.messages[-1].content }}"
MetricKind = str

# Long enough that a model which fails to emit its end-of-turn token reaches the limit instead of
# being cut off at it. The stop-rate check and the F1 scoring share it so they see the same outputs.
EVAL_MAX_TOKENS = 256
# GSM8K answers reason step by step before the final number, so they need more room than a SQuAD span.
GSM8K_EVAL_MAX_TOKENS = 512


def assert_chat_row(row: dict[str, Any], index: int | None = None) -> None:
    label = f"row {index}" if index is not None else "row"
    messages = row.get("messages")
    if not isinstance(messages, list) or len(messages) < 2:
        raise ValueError(f"{label}: expected a 'messages' list with a prompt turn + final assistant label")
    last = messages[-1]
    if not isinstance(last, dict):
        raise ValueError(f"{label}: expected final messages[-1] to be a dict, got {type(last).__name__}")
    if last.get("role") != "assistant":
        raise ValueError(f"{label}: expected final messages[-1] role='assistant' (the label to score)")


def load_chat_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        assert_chat_row(row, index=index)
        rows.append(row)
    return rows


def openai_route_url(base_url: str, workspace: str) -> str:
    """The gateway route users call: it routes on the entity ID in the request's ``model``."""
    return f"{base_url.rstrip('/')}/apis/inference-gateway/v2/workspaces/{workspace}/openai/-/v1"


def base_model_field(workspace: str, entity: str) -> str:
    """A model entity's ID, which is also the name vLLM serves a full model under."""
    return f"{workspace}/{entity}"


def adapter_model_id(workspace: str, base_entity: str, adapter: str) -> str:
    """A LoRA adapter's entity ID; the gateway serves it through its base model's route."""
    return f"{workspace}/{base_entity}&adapters/{workspace}/{adapter}"


def lora_model_field(workspace: str, adapter: str) -> str:
    """The name vLLM serves a LoRA adapter under, for requests on a deployment's provider route."""
    return f"{workspace}--{adapter}"


def _build_target(base_url: str, workspace: str, model_id: str):
    from nhx_evals_sdk.enums import ModelFormat
    from nhx_evals_sdk.values.models import Model

    # The evaluator builds its own client. On an auth-enabled cluster it sends the e2e
    # access token, read from the environment variable that api_key_secret names.
    return Model(
        url=openai_route_url(base_url, workspace),
        name=model_id,
        format=ModelFormat.OPEN_AI,
        api_key_secret="NHX_ACCESS_TOKEN" if os.environ.get("NHX_ACCESS_TOKEN") else None,
    )


def _build_config(max_tokens: int, parallelism: int, limit_samples: int | None, enable_thinking: bool):
    from nhx_evals_sdk.values import InferenceParams, RunConfigOnlineModel

    inference_kwargs: dict[str, Any] = {"max_tokens": max_tokens, "temperature": 0}
    if not enable_thinking:
        inference_kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    return RunConfigOnlineModel(
        parallelism=parallelism,
        limit_samples=limit_samples,
        inference=InferenceParams(**inference_kwargs),
    )


def _metric(kind: MetricKind):
    if kind == "f1":
        from nhx_evals_sdk.metrics.f1 import F1Metric

        return F1Metric(reference=CHAT_REFERENCE_TEMPLATE)
    if kind == "exact_match":
        from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric

        return ExactMatchMetric(reference=CHAT_REFERENCE_TEMPLATE)
    if kind == "rouge":
        from nhx_evals_sdk.metrics.rouge import ROUGEMetric

        return ROUGEMetric(reference=CHAT_REFERENCE_TEMPLATE)
    if kind == "number_check":
        from nhx_evals_sdk.metrics.number_check import NumberCheckMetric

        # Each side's last number: the answer after "####" in the reference, the final number the model wrote.
        return NumberCheckMetric(
            operation="equals", left_template=CHAT_REFERENCE_TEMPLATE, right_template="{{ sample.output_text }}"
        )
    raise ValueError(f"Unknown metric kind: {kind!r} (expected 'f1', 'exact_match', 'rouge', or 'number_check')")


def score_rows(
    rows: Sequence[dict[str, Any]],
    base_url: str,
    workspace: str,
    model_id: str,
    *,
    metric: MetricKind = "f1",
    max_tokens: int = EVAL_MAX_TOKENS,
    parallelism: int = 8,
    limit_samples: int | None = None,
    enable_thinking: bool = False,
) -> float:
    from nhx_evals_sdk import Evaluator

    for index, row in enumerate(rows):
        assert_chat_row(row, index=index)

    target = _build_target(base_url, workspace, model_id)
    config = _build_config(max_tokens, parallelism, limit_samples, enable_thinking)
    result = Evaluator().run_sync(
        metrics=[_metric(metric)],
        dataset=list(rows),
        target=target,
        prompt_template=CHAT_USER_PROMPT_TEMPLATE,
        config=config,
    )
    score = result.aggregate_scores.scores[0]
    if score.mean is None:
        raise RuntimeError(
            f"eval {model_id}: metric {metric} returned no mean score (n={len(rows)}). All rows "
            "likely failed inference — treating as an eval-pipeline failure rather than a 0.0 score."
        )
    mean = score.mean
    if metric == "number_check" and score.nan_count:
        # NumberCheckMetric scores an answer with no number NaN, and the mean leaves NaN rows out. An answer
        # with no number is wrong, so count those rows: one right answer and one "I don't know" is 0.5, not 1.0.
        mean = (score.sum or 0.0) / ((score.count or 0) + score.nan_count)
    logger.info(
        "eval %s: metric=%s mean=%.4f (n=%d)",
        model_id,
        metric,
        mean,
        len(rows),
    )
    return round(float(mean), 4)


def stop_rate(
    rows: Sequence[dict[str, Any]],
    base_url: str,
    workspace: str,
    model_id: str,
    *,
    max_tokens: int = EVAL_MAX_TOKENS,
    limit_samples: int = 50,
    parallelism: int = 8,
    enable_thinking: bool = False,
) -> float:
    """Fraction of completions that end on a stop token (``finish_reason == "stop"``).

    A model that never emits its end-of-turn token runs on until ``max_tokens`` and reports
    ``finish_reason == "length"``. F1 hides it when the limit is short, so it is measured directly.
    """
    sampled = list(rows)[:limit_samples]
    for index, row in enumerate(sampled):
        assert_chat_row(row, index=index)
    headers = (
        {"Authorization": f"Bearer {os.environ['NHX_ACCESS_TOKEN']}"} if os.environ.get("NHX_ACCESS_TOKEN") else {}
    )
    url = f"{openai_route_url(base_url, workspace)}/chat/completions"

    def finish_reason(row: dict[str, Any]) -> str | None:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": row["messages"][:-1],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if not enable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        response = httpx.post(url, json=body, headers=headers, timeout=300)
        response.raise_for_status()
        return response.json()["choices"][0]["finish_reason"]

    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        reasons = list(pool.map(finish_reason, sampled))
    rate = sum(reason == "stop" for reason in reasons) / len(reasons)
    logger.info("stop rate %s: %.3f (n=%d, max_tokens=%d)", model_id, rate, len(reasons), max_tokens)
    return round(rate, 4)


def assert_stops(rate: float, minimum: float = 0.95) -> None:
    assert rate >= minimum, (
        f"only {rate:.1%} of completions ended on a stop token (need >= {minimum:.0%}); "
        "the rest ran to max_tokens, so the model is not emitting its end-of-turn token"
    )


@dataclass
class UpliftResult:
    metric: MetricKind
    base_score: float
    tuned_score: float
    base_label: str = "base"
    tuned_label: str = "tuned"
    extras: dict[str, float] = field(default_factory=dict)

    @property
    def uplift(self) -> float:
        return round(self.tuned_score - self.base_score, 4)

    def assert_ok(self, min_uplift: float) -> None:
        """Require ``tuned >= base + min_uplift`` and, whatever the margin, ``tuned > base``."""
        assert self.uplift > 0 and self.uplift >= min_uplift, (
            f"expected {self.metric} uplift of at least {min_uplift}: "
            f"tuned={self.tuned_score} base={self.base_score} (uplift={self.uplift})"
        )
