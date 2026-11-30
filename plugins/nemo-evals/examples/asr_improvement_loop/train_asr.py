# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fine-tune a NeMo ASR checkpoint on a manifest of audio and transcripts. Runs outside NeMo Helix.

By default the Customizer freezes the audio tower and does not document training on audio rows, so the improvement loop launches this script with NeMo (locally or as a
Slurm job). It reads ``--manifest`` (NeMo format: one JSON object per line with ``audio_filepath``, ``duration`` and
``text``; relative paths are taken relative to the manifest), fine-tunes ``--base`` (a ``.nemo`` file or a pretrained
name such as ``nvidia/parakeet-tdt-0.6b-v2``), and writes ``<out>/model.nemo`` and ``<out>/done.json``.

The encoder is frozen by default, so only the decoder and joint network adapt. That trains in minutes on one GPU, keeps
the model close to the base, and is the safest choice for a small, synthetic training set. A checkpoint is saved
every ``--checkpoint-every`` steps; rerun with ``--resume`` to continue from it after an interruption.

    python train_asr.py --base nvidia/parakeet-tdt-0.6b-v2 --manifest train.jsonl --out out --steps 200
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

SAMPLE_RATE = 16_000


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", required=True, help="a .nemo file or a NeMo pretrained model name")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--steps", type=int, default=200, help="optimizer steps to train in total")
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--max-duration", type=float, default=30.0, help="seconds; longer clips are skipped")
    parser.add_argument("--checkpoint-every", type=int, default=25)
    parser.add_argument("--precision", default="bf16-mixed")
    parser.add_argument("--train-encoder", action="store_true", help="also train the encoder (default: frozen)")
    parser.add_argument("--resume", action="store_true", help="continue from <out>/ckpt/last.ckpt if it exists")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    if args.steps < 1 or args.batch_size < 1:
        parser.error("--steps and --batch-size must be at least 1")
    return args


def read_manifest(path: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        raise SystemExit(f"{path} has no rows to train on")
    for index, row in enumerate(rows):
        if not row.get("text", "").strip() or not row.get("audio_filepath"):
            raise SystemExit(f"{path} row {index} needs audio_filepath and non-empty text")
    return rows


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    rows = read_manifest(args.manifest)
    args.out.mkdir(parents=True, exist_ok=True)

    import lightning.pytorch as pl
    import nemo.collections.asr as nemo_asr
    from lightning.pytorch.callbacks import Callback, ModelCheckpoint
    from omegaconf import OmegaConf

    pl.seed_everything(args.seed, workers=True)
    base = Path(args.base).expanduser()
    if base.suffix == ".nemo":
        model = nemo_asr.models.ASRModel.restore_from(str(base))
    else:
        model = nemo_asr.models.ASRModel.from_pretrained(args.base)

    class EncoderStaysFrozen(Callback):
        """Lightning puts every module back in train mode each epoch; keep a frozen encoder in eval mode."""

        def on_train_epoch_start(self, trainer: Any, module: Any) -> None:
            module.encoder.eval()

    callbacks: list[Callback] = [
        ModelCheckpoint(
            dirpath=str(args.out / "ckpt"),
            every_n_train_steps=args.checkpoint_every,
            save_last=True,
            save_top_k=0,
            enable_version_counter=False,  # overwrite last.ckpt instead of keeping a copy per save
        )
    ]
    if not args.train_encoder:
        model.encoder.freeze()
        callbacks.append(EncoderStaysFrozen())

    trainer = pl.Trainer(
        accelerator="gpu",
        devices=1,
        max_steps=args.steps,
        precision=args.precision,
        callbacks=callbacks,
        logger=False,
        enable_progress_bar=False,
        enable_model_summary=False,
        log_every_n_steps=5,
        limit_val_batches=0,
        num_sanity_val_steps=0,
    )
    model.set_trainer(trainer)
    model.setup_training_data(
        OmegaConf.create(
            {
                "manifest_filepath": str(args.manifest),
                "sample_rate": SAMPLE_RATE,
                "batch_size": args.batch_size,
                "shuffle": True,
                "num_workers": 2,
                "pin_memory": True,
                "max_duration": args.max_duration,
                "min_duration": 0.1,
                "trim_silence": False,
                "use_start_end_token": False,
            }
        )
    )
    model.setup_optimization(
        OmegaConf.create(
            {
                "name": "adamw",
                "lr": args.lr,
                "betas": [0.9, 0.98],
                "weight_decay": 1e-3,
                "sched": {"name": "CosineAnnealing", "warmup_steps": max(1, args.steps // 10), "min_lr": 1e-7},
            }
        )
    )

    last = args.out / "ckpt" / "last.ckpt"
    resume = str(last) if args.resume and last.exists() else None
    print(f"training {args.base} on {len(rows)} clips for {args.steps} steps (resume={resume is not None})", flush=True)
    trainer.fit(model, ckpt_path=resume)

    loss = trainer.callback_metrics.get("train_loss")
    model.save_to(str(args.out / "model.nemo"))
    (args.out / "done.json").write_text(
        json.dumps(
            {
                "base": args.base,
                "clips": len(rows),
                "steps": int(trainer.global_step),
                "train_loss": None if loss is None else float(loss),
                "encoder_frozen": not args.train_encoder,
                "resumed": resume is not None,
            }
        ),
        encoding="utf-8",
    )
    shutil.rmtree(args.out / "ckpt", ignore_errors=True)  # only needed to resume; the finished model is saved
    print(f"saved {args.out / 'model.nemo'} after {trainer.global_step} steps", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
