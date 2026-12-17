# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unsloth SFT training driver.

Single entry point — :func:`train_sft` — invoked from two call-sites:

- In-process from the plugin's ``UnslothJob.run()``.
- Inside a container by ``nhx.unsloth.tasks.training.__main__`` (when
  container submit is wired).

All heavyweight imports (``unsloth``, ``torch``, ``transformers``,
``trl``, ``peft``, ``datasets``) live inside :func:`train_sft` so the
parent process can import this module for dispatch / type lookups
without dragging in ML dependencies.

``import unsloth`` MUST happen before ``transformers`` is imported —
Unsloth monkey-patches transformer modules at import time. Out-of-order
imports silently degrade performance.
"""

import json
import logging
import os
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from nemo_helix_plugin.job_context import JobContext
from nhx.customization_common.dataset_files import select_split_files, skip_non_array_json
from nhx.customization_common.schemas.values import TrainingPhase
from nhx.customization_common.service.context import NHXJobContext
from nhx.customization_common.training.chat_export_metadata import apply_chat_export_metadata
from nhx.customization_common.training.lora import TRAINED_WEIGHTS_FILE, merge_lora_adapter, split_trained_modules
from nhx.customization_common.training.lora_shard_merge import read_safetensors_header
from nhx.customization_common.training.pause import (
    PausePoller,
    check_resumed_from_pause,
    pause_marker_path,
    take_pause_marker,
    write_pause_marker,
)
from nhx.customization_common.training.reporting import DIAGNOSTIC_TIME_SERIES, ProgressReportingConfig
from nhx.unsloth.app.constants import SERVICE_NAME
from nhx.unsloth.integrations.hf_bridge import apply_integrations_to_sft_config
from nhx.unsloth.schemas import UnslothJobOutput
from nhx.unsloth.tasks.training.backends.callbacks import TrainingProgressCallback
from nhx.unsloth.tasks.training.backends.module_selection import set_trainable_modules, unfrozen_module_paths
from nhx.unsloth.tasks.training.backends.pause import create_pause_callback, newest_complete_checkpoint
from nhx.unsloth.tasks.training.progress import JobsServiceProgressReporter

logger = logging.getLogger(__name__)


def compute_default_eval_steps(
    *,
    num_train_samples: int,
    per_device_train_batch_size: int,
    gradient_accumulation_steps: int,
    max_steps: int | None = None,
) -> int:
    """Default ``eval_steps`` when validation data is present but ``eval_steps`` is unset.

    Runs one validation pass per effective epoch at
    ``max(1, effective_steps - 1)``, where ``effective_steps`` is
    ``min(steps_per_epoch, max_steps)`` when ``max_steps`` is set (same
    cap automodel uses in ``compute_val_check_interval``).
    """
    effective_batch = per_device_train_batch_size * gradient_accumulation_steps
    steps_per_epoch = max(1, (num_train_samples + effective_batch - 1) // effective_batch)
    effective_steps = min(steps_per_epoch, max_steps) if max_steps is not None else steps_per_epoch
    return max(1, effective_steps - 1)


def build_model_load_kwargs(spec: UnslothJobOutput, resolved_model: str) -> dict[str, Any]:
    """Assemble ``FastLanguageModel.from_pretrained`` kwargs (sans torch dtype).

    Kept torch-free so it can be unit-tested without the heavy ML stack; the
    ``dtype`` literal → torch dtype mapping stays in :func:`train_sft`.

    For ``finetuning_type='all_weights'`` we pass ``full_finetuning=True``.
    Unsloth only routes through ``FastModel.from_pretrained`` (which marks every
    parameter trainable and sets up the optimizer/precision state for full FT)
    when this flag is set. Without it — even with 4-/8-bit disabled — Unsloth
    takes its default LoRA-optimized load path and warns that full finetuning
    was not requested, leaving the all-weights run mis-configured.
    """
    kwargs: dict[str, Any] = {
        "model_name": resolved_model,
        "max_seq_length": spec.model.max_seq_length,
        "load_in_4bit": spec.model.load_in_4bit,
        "load_in_8bit": spec.model.load_in_8bit,
        "full_finetuning": spec.training.finetuning_type == "all_weights",
        "trust_remote_code": spec.model.trust_remote_code,
        "device_map": spec.model.device_map if spec.model.device_map is not None else {"": 0},
    }
    # Only pass rope_scaling when set — None lets Unsloth use the model's native context length.
    if spec.model.rope_scaling is not None:
        kwargs["rope_scaling"] = spec.model.rope_scaling
    return kwargs


def build_peft_kwargs(
    spec: UnslothJobOutput, *, gradient_checkpointing: bool | str, unfrozen_modules: Sequence[str] = ()
) -> dict[str, Any]:
    """Assemble ``FastLanguageModel.get_peft_model`` kwargs for a LoRA run.

    Torch-free (unit-testable). Caller resolves ``gradient_checkpointing`` from
    ``spec.training.use_gradient_checkpointing`` (the JSON literal → ``True`` /
    ``False`` / ``"unsloth"`` mapping). Optional knobs (``loftq_config``,
    ``modules_to_save``, ``layers_to_transform``, ``layer_replication``) are only
    emitted when set so PEFT/Unsloth see absence, not ``None``.

    ``unfrozen_modules`` are the module paths ``training.unfreeze_modules`` picked. They join
    ``modules_to_save``, the only place a LoRA adapter keeps fully trained modules.
    """
    lora = spec.training.lora
    assert lora is not None  # guaranteed by TrainingSpec._enforce_lora_invariant
    kwargs: dict[str, Any] = {
        "r": lora.rank,
        "lora_alpha": lora.alpha,
        "lora_dropout": lora.dropout,
        "target_modules": list(lora.target_modules),
        "bias": lora.bias,
        "use_rslora": lora.use_rslora,
        "random_state": lora.random_state,
        "use_dora": lora.use_dora,
        "init_lora_weights": lora.init_lora_weights,
        "use_gradient_checkpointing": gradient_checkpointing,
        "max_seq_length": spec.model.max_seq_length,
    }
    if lora.loftq_config is not None:
        kwargs["loftq_config"] = lora.loftq_config
    if lora.modules_to_save is not None or unfrozen_modules:
        kwargs["modules_to_save"] = list(dict.fromkeys([*(lora.modules_to_save or []), *unfrozen_modules]))
    if lora.layers_to_transform is not None:
        kwargs["layers_to_transform"] = lora.layers_to_transform
    if lora.layer_replication is not None:
        kwargs["layer_replication"] = lora.layer_replication
    return kwargs


def train_sft(
    spec: UnslothJobOutput,
    ctx: JobContext,
    *,
    model_path: str | None = None,
    dataset_path: str | None = None,
    output_path: str | None = None,
    checkpoint_path: str | None = None,
    progress_callback: TrainingProgressCallback | None = None,
) -> dict[str, Any]:
    """Run SFT with Unsloth's FastLanguageModel + LoRA.

    Args:
        spec: Canonical job spec.
        ctx: Live job context (workspace + storage paths).
        model_path: Resolved local path to the model weights. When set,
            overrides ``spec.model.name`` for the call to
            ``FastLanguageModel.from_pretrained``. Pass ``None`` to use
            ``spec.model.name`` directly (legacy behavior, kept for
            tests that exercise raw HF ids).
        dataset_path: Resolved local path to the dataset, holding the
            training files and any validation files. When set, overrides
            ``spec.dataset.path``. ``None`` keeps the spec value verbatim.
        output_path: Resolved local path the saved checkpoint must
            land at. Set by the container entrypoint to the upload
            step's expected location. When ``None`` falls back to
            ``ctx.storage.persistent / spec.output.name`` (matches the
            historical local-run layout — kept for tests).
        checkpoint_path: Resolved local path the trainer saves checkpoints
            to and resumes from. Kept apart from ``output_path``, which is
            published as the model. When ``None`` falls back to
            ``ctx.storage.persistent / "training" / "checkpoints"``.
        progress_callback: Optional Jobs-service progress reporter.
            When ``None``, a callback is created from platform job
            environment variables (no-op when Jobs context is absent).

    Returns:
        A result dict with final training loss, step count, output
        name/type, the resolved local checkpoint path, and the
        ``CUDA_VISIBLE_DEVICES`` value the training process observed.
        When training stopped for a pause, ``paused`` is true and nothing
        was saved to ``output_path``.

    Raises:
        RuntimeError: if the configured ``training.training_type`` is not
            ``"sft"`` (only SFT is implemented today).
    """
    # ── Heavy imports — local to this function ─────────────────────────
    # NB: `unsloth` MUST be imported BEFORE transformers/peft/trl. Do not
    # reorder.
    import unsloth  # noqa: F401  (import-side-effects required)
    from datasets import Dataset, load_dataset
    from trl import SFTConfig, SFTTrainer
    from unsloth import FastLanguageModel

    if spec.training.training_type not in ("sft", "partial_sft"):
        raise RuntimeError(
            f"Unsloth backend only supports training_type 'sft' or 'partial_sft', got {spec.training.training_type!r}",
        )

    # Resolve output path. Container submit passes ``output_path`` (the
    # upload step's expected location); falling back to
    # ``ctx.storage.persistent / spec.output.name`` matches the historic
    # local-run layout and keeps the legacy unit tests green.
    from pathlib import Path

    output_dir = Path(output_path) if output_path else ctx.storage.persistent / spec.output.name
    output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_dir = Path(checkpoint_path) if checkpoint_path else ctx.storage.persistent / "training" / "checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    lora_rank = spec.training.lora.rank if spec.training.lora else None
    lora_alpha = spec.training.lora.alpha if spec.training.lora else None
    logger.info(
        f"Unsloth SFT: model={spec.model.name} max_seq_length={spec.model.max_seq_length} "
        f"steps={spec.schedule.max_steps} epochs={spec.schedule.epochs} "
        f"lora=(r={lora_rank}, alpha={lora_alpha}) "
        f"cuda_visible={os.environ.get('CUDA_VISIBLE_DEVICES', '<unset>')}"
    )

    progress = progress_callback or _create_progress_callback(spec.schedule.progress_reporting)
    try:
        with progress.reporter.training_wall_clock():
            # ── Model loading ──────────────────────────────────────────────
            resolved_model = model_path or spec.model.name
            model_kwargs = build_model_load_kwargs(spec, resolved_model)
            # Unsloth's `dtype` kwarg accepts `None` (auto) or a torch dtype. Map
            # the JSON-friendly literal to a torch dtype lazily.
            if spec.model.dtype != "auto":
                import torch

                dtype_map = {
                    "bfloat16": torch.bfloat16,
                    "float16": torch.float16,
                    "float32": torch.float32,
                }
                model_kwargs["dtype"] = dtype_map[spec.model.dtype]

            model, tokenizer = FastLanguageModel.from_pretrained(**model_kwargs)

            # ── Adapter ────────────────────────────────────────────────────────
            if spec.training.finetuning_type == "lora":
                assert spec.training.lora is not None  # validated by UnslothJobInput
                # use_gradient_checkpointing accepts True / False / "unsloth"; map
                # the JSON literal back.
                gc_value: bool | str
                if spec.training.use_gradient_checkpointing == "unsloth":
                    gc_value = "unsloth"
                elif spec.training.use_gradient_checkpointing == "true":
                    gc_value = True
                else:
                    gc_value = False
                training = spec.training
                unfrozen = unfrozen_module_paths(model, training.unfreeze_modules) if training.unfreeze_modules else []
                try:
                    model = FastLanguageModel.get_peft_model(
                        model,
                        **build_peft_kwargs(spec, gradient_checkpointing=gc_value, unfrozen_modules=unfrozen),
                    )
                except TypeError as e:
                    if not unfrozen:
                        raise
                    raise ValueError(
                        f"Unsloth cannot train {unfrozen} in full alongside LoRA for this model: for Llama, "
                        "Mistral, Gemma, and Qwen2/3 models it allows only embed_tokens and lm_head. Use "
                        f"finetuning_type all_weights to train other modules. Unsloth said: {e}"
                    ) from e
                if training.freeze_modules:
                    # Freezes the adapters inside the selected modules; unfrozen modules stay trainable.
                    set_trainable_modules(model, training.freeze_modules, None)
            elif spec.training.training_type == "partial_sft":
                # `full_finetuning=True` made every parameter trainable; keep only the selected ones.
                set_trainable_modules(model, spec.training.freeze_modules, spec.training.unfreeze_modules)
                # Unsloth's gradient checkpointing gives a layer's weights gradients only when the layer's
                # input needs one. With the embeddings frozen nothing upstream does, so the trainable
                # layers would get none.
                if not model.get_input_embeddings().weight.requires_grad:
                    model.enable_input_require_grads()
            # All-weights FT otherwise: leave `model` as-is. `build_model_load_kwargs` passed
            # `full_finetuning=True`, so `from_pretrained` routed through Unsloth's
            # `FastModel.from_pretrained` and returned an un-wrapped HF model with every
            # parameter trainable (4-/8-bit were already rejected by the spec validator
            # for `finetuning_type='all_weights'`).
            if spec.training.training_type == "partial_sft":
                trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
                total = sum(p.numel() for p in model.parameters())
                logger.info(f"partial_sft: {trainable:,} of {total:,} parameters trainable")

            # ── Dataset ────────────────────────────────────────────────────────
            train_ds, eval_ds = _load_datasets(
                path=dataset_path or spec.dataset.path,
                spec=spec,
                tokenizer=tokenizer,
                load_dataset=load_dataset,
                Dataset=Dataset,
            )

            # ── SFTConfig ───────────────────────────────────────────────────
            bf16 = spec.hardware.precision == "bf16"
            fp16 = spec.hardware.precision == "fp16"

            # Prefer identifiers from the passed JobContext; the in-process UnslothJob.run()
            # path may not have the Job Controller env vars set. Fall back to env-derived
            # values for fields JobContext doesn't carry (step/task).
            job_ctx = NHXJobContext.from_env()
            if ctx.job_id:
                job_ctx = replace(job_ctx, job_id=ctx.job_id, workspace=ctx.workspace)

            report_to, integration_kwargs, integration_env = apply_integrations_to_sft_config(
                integrations=spec.integrations,
                job_ctx=job_ctx,
                output_name=spec.output.name,
                workspace_path=output_dir,
                model_name=spec.model.name,
            )
            for key, value in integration_env.items():
                os.environ[key] = value

            args_kwargs: dict[str, Any] = {
                "output_dir": str(checkpoint_dir),
                # A resume needs only the newest checkpoint. The trainer deletes older ones after a save
                # completes, so a save interrupted mid-write still leaves the previous one.
                "save_total_limit": 1,
                "per_device_train_batch_size": spec.batch.per_device_train_batch_size,
                "gradient_accumulation_steps": spec.batch.gradient_accumulation_steps,
                "learning_rate": spec.optimizer.learning_rate,
                "weight_decay": spec.optimizer.weight_decay,
                "optim": spec.optimizer.optim,
                "adam_beta1": spec.optimizer.adam_beta1,
                "adam_beta2": spec.optimizer.adam_beta2,
                "adam_epsilon": spec.optimizer.adam_epsilon,
                "max_grad_norm": spec.optimizer.max_grad_norm,
                "label_smoothing_factor": spec.optimizer.label_smoothing_factor,
                "lr_scheduler_type": spec.schedule.lr_scheduler_type,
                "warmup_steps": spec.schedule.warmup_steps,
                "logging_steps": spec.schedule.logging_steps,
                "seed": spec.schedule.seed,
                "bf16": bf16,
                "fp16": fp16,
                "report_to": list(report_to),
                # SFT-specific — belong on SFTConfig in trl>=0.13, not on SFTTrainer.
                "dataset_text_field": spec.dataset.text_field,
                "max_length": spec.model.max_seq_length,
                "packing": spec.dataset.packing,
            }
            # Optional knobs: only set when provided so trl/transformers keep their defaults.
            if spec.optimizer.neftune_noise_alpha is not None:
                args_kwargs["neftune_noise_alpha"] = spec.optimizer.neftune_noise_alpha
            if spec.schedule.lr_scheduler_kwargs is not None:
                args_kwargs["lr_scheduler_kwargs"] = spec.schedule.lr_scheduler_kwargs
            if spec.schedule.warmup_ratio is not None:
                args_kwargs["warmup_ratio"] = spec.schedule.warmup_ratio
            # epochs always set (defaults to 1); max_steps, when present, caps/overrides it (trl semantics).
            args_kwargs["num_train_epochs"] = spec.schedule.epochs
            if spec.schedule.max_steps is not None:
                args_kwargs["max_steps"] = spec.schedule.max_steps
            if spec.schedule.save_steps is not None:
                args_kwargs["save_steps"] = spec.schedule.save_steps
                args_kwargs["save_strategy"] = "steps"
            else:
                args_kwargs["save_strategy"] = "epoch"
            eval_steps = spec.schedule.eval_steps
            if eval_ds is not None and eval_steps is None:
                eval_steps = compute_default_eval_steps(
                    num_train_samples=len(train_ds),
                    per_device_train_batch_size=spec.batch.per_device_train_batch_size,
                    gradient_accumulation_steps=spec.batch.gradient_accumulation_steps,
                    max_steps=spec.schedule.max_steps,
                )
                logger.info(
                    "Default eval_steps=%s (validation data present, schedule.eval_steps unset)",
                    eval_steps,
                )
            if eval_ds is not None and eval_steps is not None:
                args_kwargs["eval_steps"] = eval_steps
                args_kwargs["eval_strategy"] = "steps"

            args_kwargs.update(integration_kwargs)

            args = SFTConfig(**args_kwargs)

            from nhx.unsloth.tasks.training.backends.hf_trainer_callback import (
                create_hf_trainer_progress_callback,
            )

            # Resume, or a rerun after a crash, continues from the newest complete checkpoint.
            marker_path = pause_marker_path(checkpoint_dir)
            metadata_path = marker_path.with_suffix(".json")  # what else the pause tells the resume
            metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
            metadata_path.unlink(missing_ok=True)
            paused_step = take_pause_marker(marker_path)
            resume = newest_complete_checkpoint(checkpoint_dir)
            resume_step = 0
            if resume is not None:
                resume_step = resume[1]
                logger.info(f"Resuming training from {resume[0]} at step {resume_step}")
            # Without a checkpoint the trainer starts from scratch, which a resume must not do.
            check_resumed_from_pause(paused_step, resume_step, checkpoint_dir)
            # A rerun can restore an earlier step than the last one reported.
            progress.rewind_to(resume_step)

            # The pause skipped its step's validation; do it once restored, unless an earlier step was restored.
            validate_on_resume = metadata.get("validation_skipped") and paused_step == resume_step

            with PausePoller(job_ctx, SERVICE_NAME) as poller:
                pause = create_pause_callback(poller.requested, validate_on_resume)
                trainer = SFTTrainer(
                    model=model,
                    processing_class=tokenizer,
                    train_dataset=train_ds,
                    eval_dataset=eval_ds,
                    args=args,
                    callbacks=[create_hf_trainer_progress_callback(progress), pause],
                )
                pause.trainer = trainer
                train_result = trainer.train(resume_from_checkpoint=str(resume[0]) if resume is not None else None)

        if pause.stopped:
            # Tells the resumed run that it must restore a checkpoint; the metadata goes first.
            metadata_path.write_text(json.dumps({"validation_skipped": pause.validation_skipped}), encoding="utf-8")
            write_pause_marker(marker_path, trainer.state.global_step)
            logger.info(f"Training paused at step {trainer.state.global_step}; checkpoint saved, nothing published")
            return {
                "paused": True,
                "global_step": trainer.state.global_step,
                "checkpoint_dir": str(checkpoint_dir),
                "backend": "unsloth",
            }

        # ── Save ──────────────────────────────────────────────────────
        progress.report_phase(
            TrainingPhase.FINALIZING_CHECKPOINT if spec.output.save_method == "lora" else TrainingPhase.MERGING_ADAPTER
        )
        saved_path = _save_model(model, tokenizer, output_dir, spec, resolved_model)
        progress.reporter.report_completed("Training completed")
    finally:
        progress.close()

    return {
        "paused": False,
        "loss": float(train_result.training_loss),
        "model": spec.model.name,
        "model_path_used": resolved_model,
        "backend": "unsloth",
        "output_name": spec.output.name,
        "output_type": spec.output.type,
        "output_save_method": spec.output.save_method,
        "output_path": str(saved_path),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
    }


def _create_progress_callback(reporting: ProgressReportingConfig) -> TrainingProgressCallback:
    """Build a Jobs-service progress callback from platform env vars.

    unsloth's default is the shared diagnostic set, and for this backend that is
    a no-op: `create_hf_trainer_progress_callback` reports `loss`, `lr` and
    `grad_norm` on the train path and `loss` on validation, so all four qualified
    names match and nothing is left out. Stated anyway rather than left as None,
    so the policy is written down in the same place as the other two backends'
    and a metric added to that hook later is a deliberate decision rather than a
    silent new curve.

    ``is None`` and not a falsy check: an explicit empty list means "record no
    series at all", which is a different request from "use the default".
    """
    return TrainingProgressCallback(
        JobsServiceProgressReporter(NHXJobContext.from_env()),
        time_series_metrics=(
            DIAGNOSTIC_TIME_SERIES if reporting.time_series_metrics is None else reporting.time_series_metrics
        ),
        min_report_interval_seconds=reporting.min_report_interval_seconds,
    )


def _resolve_local_data_files(
    path: str,
    *,
    split: Literal["train", "validation"] = "train",
) -> str | list[str] | None:
    """Resolve a local dataset path to the JSON/JSONL file(s) of ``split``.

    A file path is training data, returned unchanged, and has no validation
    files. A directory (the file_io download step's output dir) is expanded
    to the files of ``split``, picked by the rule every Customizer backend
    shares (:mod:`nhx.customization_common.dataset_files`): a name matching
    ``TRAIN_PATTERNS`` or ``VAL_PATTERNS`` (``train*.jsonl``, ``val*.jsonl``),
    or a ``train/`` or ``val/``-style directory; with neither, every top-level
    ``.jsonl`` file is training data. One file is returned alone, several as
    a list.

    Returns:
        The files, or ``None`` for a validation split the dataset does not have.

    Raises:
        FileNotFoundError: if the dataset has no training file.
    """
    from pathlib import Path

    p = Path(path).expanduser()
    if not p.is_dir():
        return str(p) if split == "train" else None

    train, validation = select_split_files(f.relative_to(p).as_posix() for f in p.rglob("*") if f.is_file())
    files = skip_non_array_json([p / file for file in (train if split == "train" else validation)])
    if not files:
        if split == "validation":
            return None
        raise FileNotFoundError(
            f"No training .jsonl/.json files found in dataset directory {path!r}. "
            "Expected files matching patterns like train*.jsonl or a train/ directory."
        )
    if len(files) == 1:
        return str(files[0])
    return [str(file) for file in files]


def _load_datasets(
    *,
    path: str,
    spec: UnslothJobOutput,
    tokenizer: Any,
    load_dataset: Any,
    Dataset: Any,
) -> tuple[Any, Any]:
    """Load the training and validation rows; apply the chat template if asked.

    Heuristic for HF id vs local path: presence of a ``.jsonl`` /
    ``.json`` extension or a leading path-ish token (``/``, ``./``,
    ``~``) implies a local path. Anything else is routed through
    ``load_dataset`` as an HF dataset id, and has no validation rows.

    Container submit hands us the dataset *directory* the file_io
    download step populated (``DEFAULT_DATASET_PATH``), not a single
    file. ``Dataset.from_json`` does not expand a directory, so a local
    directory is resolved to the files of each split before loading.
    The validation rows are the dataset's validation files; without any,
    ``schedule.validation_split`` of the training rows is held out with
    ``schedule.seed``, as the automodel backend does.
    """
    is_local = path.endswith((".jsonl", ".json")) or path.startswith(("/", "./", "~"))
    if not is_local:
        return _render_chat_template(load_dataset(path), spec, tokenizer), None

    train = Dataset.from_json(_resolve_local_data_files(path, split="train"))
    validation_files = _resolve_local_data_files(path, split="validation")
    if validation_files is not None:
        validation = Dataset.from_json(validation_files)
    else:
        ratio = spec.schedule.validation_split or 0.1
        if len(train) < 2:
            raise ValueError(
                f"The dataset has {len(train)} training row(s), too few to hold out {ratio:.0%} for validation. "
                "Add rows, or a validation file named like validation*.jsonl."
            )
        split = train.train_test_split(test_size=ratio, seed=spec.schedule.seed)
        train, validation = split["train"], split["test"]
        logger.info(
            "No validation files in the dataset; held out %d of %d training rows (%.0f%%) for validation",
            len(validation),
            len(train) + len(validation),
            ratio * 100,
        )
    return _render_chat_template(train, spec, tokenizer), _render_chat_template(validation, spec, tokenizer)


def _render_chat_template(raw: Any, spec: UnslothJobOutput, tokenizer: Any) -> Any:
    """With ``apply_chat_template``, render each row's ``messages`` into ``text_field``."""
    if not spec.dataset.apply_chat_template:
        return raw
    text_field = spec.dataset.text_field

    def _render(example: dict[str, Any]) -> dict[str, Any]:
        rendered = tokenizer.apply_chat_template(example["messages"], tokenize=False)
        return {**example, text_field: rendered}

    return raw.map(_render)


def _adapter_has_modules_to_save(model: Any) -> bool:
    return any(getattr(config, "modules_to_save", None) for config in getattr(model, "peft_config", {}).values())


def _untie_word_embeddings(checkpoint: Path) -> None:
    """Mark the checkpoint's ``lm_head.weight`` as its own tensor, so a load does not tie it back to the embedding.

    The field is written explicitly rather than only flipped: a config that omits it leaves the default to the model
    class, which may be tied.
    """
    path = checkpoint / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["tie_word_embeddings"] = False
    if isinstance(config.get("text_config"), dict):
        config["text_config"]["tie_word_embeddings"] = False
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _merge_with_trained_modules(model: Any, tokenizer: Any, output_dir: Path, base_path: str, spec: Any) -> None:
    """Merge a LoRA adapter that also trained whole modules (``modules_to_save``, e.g. an unfrozen ``lm_head``).

    Unsloth's own merge counts a tied ``lm_head`` twice and fails (or drops the trained head). Here the LoRA tensors
    merge shard by shard and the trained modules are written over the checkpoint's tensors. A trained ``lm_head``
    unties the embeddings in the output config, because it is no longer the embedding's copy.
    """
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as scratch:
        adapter = Path(scratch)
        model.save_pretrained(str(adapter))
        split_trained_modules(adapter)
        merge_lora_adapter(adapter, base_path, output_dir, spec.model.trust_remote_code, allow_new_weights=True)
        trained = adapter / TRAINED_WEIGHTS_FILE
        if trained.is_file() and "lm_head.weight" in read_safetensors_header(trained):
            _untie_word_embeddings(output_dir)
    tokenizer.save_pretrained(str(output_dir))


def _save_model(model: Any, tokenizer: Any, output_dir: Any, spec: UnslothJobOutput, base_path: str) -> Any:
    """Dispatch on save_method; returns the path actually written to.

    Unsloth's recipes use three methods:
    - ``"lora"``         → ``model.save_pretrained(output_dir)`` (adapter only)
    - ``"merged_16bit"`` → ``model.save_pretrained_merged(..., save_method="merged_16bit")``, or the shard merge
      when the adapter trained whole modules and the base is a local checkpoint
    - ``"merged_4bit"``  → ``model.save_pretrained_merged(..., save_method="merged_4bit")``
    """
    if spec.output.save_method == "lora":
        model.save_pretrained(str(output_dir))
        tokenizer.save_pretrained(str(output_dir))
        return output_dir

    # merged_16bit or merged_4bit
    if spec.output.save_method == "merged_16bit" and _adapter_has_modules_to_save(model) and Path(base_path).is_dir():
        _merge_with_trained_modules(model, tokenizer, Path(output_dir), base_path, spec)
    else:
        model.save_pretrained_merged(
            str(output_dir),
            tokenizer,
            save_method=spec.output.save_method,
        )
    apply_chat_export_metadata(Path(output_dir))
    return output_dir
