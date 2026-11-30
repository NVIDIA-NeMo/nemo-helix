# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fine-tune a speech LLM (SALM) such as Nemotron-3.5-Transcribe with the NeMo Speech fine-tuning toolkit.

The counterpart of ``train_asr.py`` for models the NeMo ASR collection cannot train, with the same contract: it reads a
NeMo manifest (``audio_filepath``, ``duration``, ``text``; relative paths are taken relative to the manifest) and writes
``<out>/model`` (a merged Hugging Face directory that vLLM can serve) and ``<out>/done.json``.

It drives the public toolkit in ``examples/speechlm2/finetuning`` of https://github.com/NVIDIA-NeMo/Speech, in three
steps: ``make_ft_config.py`` derives the training YAML from the checkpoint's own ``config.json``; ``run_training.py``
trains (LoRA adapters, with the LLM and the speech encoder frozen unless ``--train-encoder`` is given), after a
checkpoint coverage preflight and a short smoke test; ``export_checkpoint.py`` merges the LoRA weights into a directory
vLLM can serve. The toolkit resumes by itself from an experiment directory whose fingerprint matches, so running the
same command again after an interruption continues; ``--resume`` is accepted so every training script takes the same
arguments.

Run it in the NeMo Speech environment, with ``--toolkit`` pointing at the root of a NeMo Speech checkout. The base
checkpoint is a directory exported by ``SALMAutomodel`` (the Hugging Face checkout of the model).

    python train_salm.py --base /models/nemotron-transcribe --manifest train.jsonl --out out \\
        --toolkit /src/NeMo-Speech --steps 200 --lr 1e-4
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

DEFAULT_PROMPT = "Transcribe the following audio."


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", required=True, type=Path, help="exported SALM checkpoint directory")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--toolkit", required=True, type=Path, help="root of a NeMo Speech checkout")
    parser.add_argument("--steps", type=int, default=200)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="the instruction given with every clip")
    parser.add_argument("--train-encoder", action="store_true", help="also train the speech encoder (default: frozen)")
    parser.add_argument("--no-smoke", action="store_true", help="skip the toolkit's 20-step smoke test")
    parser.add_argument("--val-every", type=int, default=10, help="every Nth clip is held out for validation")
    parser.add_argument("--resume", action="store_true", help="accepted for compatibility; the toolkit resumes itself")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--max-duration", type=float, default=30.0, help="accepted for compatibility with train_asr.py")
    parser.add_argument("--checkpoint-every", type=int, default=25, help="accepted for compatibility with train_asr.py")
    parser.add_argument("--precision", default="bf16-true", help="accepted for compatibility with train_asr.py")
    parser.add_argument("--seed", type=int, default=0, help="accepted for compatibility with train_asr.py")
    args = parser.parse_args(argv)
    if args.steps < 1 or args.batch_size < 1 or args.val_every < 2:
        parser.error("--steps and --batch-size must be at least 1, and --val-every at least 2")
    return args


def read_manifest(path: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(rows) < 2:
        raise SystemExit(f"{path} needs at least 2 rows: one to train on and one to validate with")
    for index, row in enumerate(rows):
        if not row.get("text", "").strip() or not row.get("audio_filepath"):
            raise SystemExit(f"{path} row {index} needs audio_filepath and non-empty text")
    return rows


def split_manifest(rows: Sequence[dict[str, Any]], base_dir: Path, every: int) -> tuple[list[dict], list[dict]]:
    """Hold out every ``every``-th row for validation, with absolute audio paths as the toolkit expects."""
    train: list[dict[str, Any]] = []
    val: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        resolved = {**row, "audio_filepath": str((base_dir / row["audio_filepath"]).resolve())}
        (val if index % every == every - 1 else train).append(resolved)
    if not val:  # fewer rows than --val-every: the last clip validates
        val.append(train.pop())
    return train, val


def toolkit_commands(args: argparse.Namespace, train: Path, val: Path) -> list[list[str]]:
    """The three toolkit invocations, in order: derive the config, train, export a merged checkpoint."""
    ft = args.toolkit / "examples" / "speechlm2" / "finetuning"
    config, exp = args.out / "ft.yaml", args.out / "exp"
    make = [
        args.python, str(ft / "make_ft_config.py"), "--checkpoint", str(args.base), "--out", str(config),
        "--exp-dir", str(exp), "--train-manifest", str(train), "--val-manifest", str(val), "--prompt", args.prompt,
        "--tune-mode", "lora", "--lr", str(args.lr), "--max-steps", str(args.steps), "--batch-size", str(args.batch_size),
    ]  # fmt: skip
    if args.train_encoder:
        make.append("--train-encoder")
    run = [args.python, str(ft / "run_training.py"), "--config", str(config), "--preflight"]
    if not args.no_smoke:
        run.append("--smoke")
    run += ["--keep-steps", str(args.steps)]
    export = [
        args.python, str(ft / "export_checkpoint.py"), "--exp-dir", str(exp), "--step", str(args.steps),
        "--base-checkpoint", str(args.base), "--out", str(args.out / "model"), "--delete-ckpt",
    ]  # fmt: skip
    return [make, run, export]


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    rows = read_manifest(args.manifest)
    args.out.mkdir(parents=True, exist_ok=True)
    train_rows, val_rows = split_manifest(rows, args.manifest.parent, args.val_every)
    train_path, val_path = args.out / "train_manifest.jsonl", args.out / "val_manifest.jsonl"
    for path, part in ((train_path, train_rows), (val_path, val_rows)):
        path.write_text("".join(json.dumps(row) + "\n" for row in part), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [str(args.toolkit), os.environ.get("PYTHONPATH", "")])),
    }
    print(
        f"training {args.base} on {len(train_rows)} clips ({len(val_rows)} held out) for {args.steps} steps", flush=True
    )
    for command in toolkit_commands(args, train_path, val_path):
        print("+", " ".join(command), flush=True)
        completed = subprocess.run(command, env=env, check=False)
        if completed.returncode != 0:
            print(f"{Path(command[1]).name} failed with exit code {completed.returncode}", file=sys.stderr, flush=True)
            return completed.returncode
    (args.out / "done.json").write_text(
        json.dumps(
            {
                "family": "salm",
                "base": str(args.base),
                "clips": len(train_rows),
                "validation_clips": len(val_rows),
                "steps": args.steps,
                "train_loss": None,
                "encoder_frozen": not args.train_encoder,
                "tune_mode": "lora",
            }
        ),
        encoding="utf-8",
    )
    print(f"saved {args.out / 'model'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
