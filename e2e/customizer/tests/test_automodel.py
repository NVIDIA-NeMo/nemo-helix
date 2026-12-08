# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""GPU e2e: automodel SFT with uplift and stop-rate eval.

Two checkpoints are covered on SQuAD (F1). The Qwen3-0.6B instruct checkpoint runs LoRA and
full-weight SFT unpacked, plus one packed full-weight run as the control for the packing cases. The
Qwen3-0.6B-Base checkpoint, which has no chat fine-tuning to fall back on for its end-of-turn token,
runs LoRA and full-weight SFT with sequence packing on. The Base checkpoint also runs packed
full-weight SFT on GSM8K, scored on its final answer.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager

import pytest
from nemo_automodel_plugin.schema import AutomodelJobInput
from nemo_helix_plugin.client.client import NemoClient

from e2e.customizer import customizer_eval as ceval
from e2e.customizer import customizer_jobs as jobs
from e2e.customizer.customization_helpers import unique_name

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.platform("docker", "kubernetes"), pytest.mark.feature("gpu", "automodel", "uplift")]

LEARNING_RATES = {"lora": 5e-5, "all_weights": 5e-6}


@pytest.mark.parametrize(
    ("finetuning_type", "packing"),
    [
        pytest.param("lora", False, id="lora"),
        pytest.param("all_weights", False, id="all_weights"),
        pytest.param("all_weights", True, id="all_weights-packed"),
    ],
)
def test_automodel_sft_uplift(
    client: NemoClient,
    customizer_workspace: str,
    platform_base_url: str,
    squad_fileset: str,
    squad_val_rows: list[dict],
    automodel_base_entity: str,
    min_uplift: float,
    finetuning_type: str,
    packing: bool,
) -> None:
    _run_sft_case(
        client,
        customizer_workspace,
        platform_base_url,
        squad_fileset,
        squad_val_rows,
        automodel_base_entity,
        finetuning_type,
        packing,
        base_score=None,
        min_uplift=min_uplift,
    )


@pytest.fixture(scope="module")
def base_ckpt_score(
    client: NemoClient,
    customizer_workspace: str,
    platform_base_url: str,
    squad_val_rows: list[dict],
    automodel_base_ckpt_entity: str,
) -> float:
    """The untuned base checkpoint's score, measured once for all the Base cases."""
    with _deployed(client, customizer_workspace, automodel_base_ckpt_entity):
        return _score_base(
            client,
            customizer_workspace,
            platform_base_url,
            squad_val_rows,
            ceval.base_model_field(customizer_workspace, automodel_base_ckpt_entity),
        )


@pytest.mark.parametrize("finetuning_type", ["lora", "all_weights"])
def test_automodel_sft_base_checkpoint_packed(
    client: NemoClient,
    customizer_workspace: str,
    platform_base_url: str,
    squad_fileset: str,
    squad_val_rows: list[dict],
    automodel_base_ckpt_entity: str,
    base_ckpt_score: float,
    min_uplift: float,
    finetuning_type: str,
) -> None:
    _run_sft_case(
        client,
        customizer_workspace,
        platform_base_url,
        squad_fileset,
        squad_val_rows,
        automodel_base_ckpt_entity,
        finetuning_type,
        True,
        base_score=base_ckpt_score,
        min_uplift=min_uplift,
    )


def test_automodel_sft_gsm8k_uplift(
    client: NemoClient,
    customizer_workspace: str,
    platform_base_url: str,
    gsm8k_fileset: str,
    gsm8k_val_rows: list[dict],
    automodel_base_ckpt_entity: str,
    gsm8k_min_uplift: float,
) -> None:
    _run_sft_case(
        client,
        customizer_workspace,
        platform_base_url,
        gsm8k_fileset,
        gsm8k_val_rows,
        automodel_base_ckpt_entity,
        "all_weights",
        True,
        base_score=None,
        min_uplift=gsm8k_min_uplift,
        metric="number_check",
        max_tokens=ceval.GSM8K_EVAL_MAX_TOKENS,
    )


def _run_sft_case(
    client: NemoClient,
    ws: str,
    base_url: str,
    fileset: str,
    rows: list[dict],
    base_entity: str,
    finetuning_type: str,
    packing: bool,
    *,
    base_score: float | None,
    min_uplift: float,
    metric: str = "f1",
    max_tokens: int = ceval.EVAL_MAX_TOKENS,
) -> None:
    """Train, serve, and require the tuned model to beat the base by ``min_uplift`` and to stop generating.

    ``base_score`` is the untuned score when the caller already has it; otherwise it is measured here.
    """
    scoring = {"metric": metric, "max_tokens": max_tokens}
    output_name = unique_name(f"qwen3-{finetuning_type}")
    batch: dict[str, object] = {"global_batch_size": 8, "micro_batch_size": 1}
    if packing:
        batch["sequence_packing"] = True
    spec = AutomodelJobInput.model_validate(
        {
            "model": f"{ws}/{base_entity}",
            "dataset": {"training": f"{ws}/{fileset}"},
            "training": {"training_type": "sft", "finetuning_type": finetuning_type, "max_seq_length": 1024},
            "schedule": {"epochs": 1},
            "batch": batch,
            # No learning_rate or precision: the schema defaults are what this covers.
            "parallelism": {"num_nodes": 1, "num_gpus_per_node": 1},
            "output": {"name": output_name},
        }
    )

    job_name, final = jobs.submit_and_wait_customization_job(client, "automodel", spec, ws)
    assert final.status == "completed", jobs.get_job_failure_details(client, job_name, ws)
    assert final.spec["optimizer"]["learning_rate"] == LEARNING_RATES[finetuning_type]
    assert bool(final.spec["batch"].get("sequence_packing")) is packing

    if finetuning_type == "lora":
        # One deployment serves the base model and the adapter.
        with _deployed(client, ws, base_entity, lora_enabled=True):
            if base_score is None:
                base_score = _score_base(client, ws, base_url, rows, ceval.base_model_field(ws, base_entity), **scoring)
            tuned_score, stop_rate = _score_tuned(
                client, ws, base_url, rows, ceval.adapter_model_id(ws, base_entity, output_name), **scoring
            )
    else:
        # A full-weight or merged-LoRA model is its own entity, served on its own deployment.
        if base_score is None:
            with _deployed(client, ws, base_entity):
                base_score = _score_base(client, ws, base_url, rows, ceval.base_model_field(ws, base_entity), **scoring)
        with _deployed(client, ws, output_name):
            tuned_score, stop_rate = _score_tuned(
                client, ws, base_url, rows, ceval.base_model_field(ws, output_name), **scoring
            )

    result = ceval.UpliftResult(
        metric=metric, base_score=base_score, tuned_score=tuned_score, tuned_label=finetuning_type
    )
    logger.info(
        "automodel %s packing=%s %s: base=%.4f tuned=%.4f uplift=%.4f stop_rate=%.3f",
        finetuning_type,
        packing,
        metric,
        base_score,
        tuned_score,
        result.uplift,
        stop_rate,
    )
    ceval.assert_stops(stop_rate)
    result.assert_ok(min_uplift)


@contextmanager
def _deployed(client: NemoClient, workspace: str, entity: str, *, lora_enabled: bool = False) -> Generator[None]:
    deployment, config = jobs.deploy_vllm_model(client, workspace, entity, lora_enabled=lora_enabled)
    try:
        yield
    finally:
        jobs.delete_deployment(client, workspace, deployment, config)


def _score_base(
    client: NemoClient,
    workspace: str,
    base_url: str,
    rows: list[dict],
    model_id: str,
    *,
    metric: str = "f1",
    max_tokens: int = ceval.EVAL_MAX_TOKENS,
) -> float:
    jobs.wait_until_entity_routable(client, workspace, model_id)
    return ceval.score_rows(rows, base_url, workspace, model_id, metric=metric, max_tokens=max_tokens)


def _score_tuned(
    client: NemoClient,
    workspace: str,
    base_url: str,
    rows: list[dict],
    model_id: str,
    *,
    metric: str,
    max_tokens: int,
) -> tuple[float, float]:
    """The tuned model's score and its stop rate, both from completions of up to ``max_tokens``."""
    jobs.wait_until_entity_routable(client, workspace, model_id)
    return (
        ceval.score_rows(rows, base_url, workspace, model_id, metric=metric, max_tokens=max_tokens),
        ceval.stop_rate(rows, base_url, workspace, model_id, max_tokens=max_tokens),
    )
