# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Improve a speech model with one command: score, generate, voice, train, re-score, keep or reject.

    python run.py \\
        --base-model default/parakeet-tdt --base-checkpoint nvidia/parakeet-tdt-0.6b-v2 \\
        --test-dataset default/speech-clips#manifest.jsonl --audio-fileset default/speech-clips \\
        --generator-provider default/text-provider --generator-model your/text-model \\
        --python /path/to/nemo-env/bin/python --scratch ./asr-loop

It needs a running NeMo Helix platform, a speech service registered as a provider (``speech_service.py``) that serves the
model to improve and a TTS model, a text model for Data Designer, and a machine with a GPU and NeMo (or a Slurm cluster:
``--launcher slurm``). See the README for the prerequisites and a complete example.
"""

from __future__ import annotations

import argparse
import json
import logging
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from asr_trainer import AsrTrainer, TrainingError
from launchers import Launcher, LocalLauncher, SlurmLauncher
from run_loop import HelixPlatform, LoopConfig, LoopError, run_loop
from synthesize import HelixSynthesizer, SynthesisError

logger = logging.getLogger("asr_improvement_loop")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    model = parser.add_argument_group("model and data")
    model.add_argument("--base-model", required=True, help="the champion as a Helix model, e.g. default/parakeet-tdt")
    model.add_argument("--base-checkpoint", required=True, help="the champion's NeMo checkpoint: a .nemo path or name")
    model.add_argument("--test-dataset", required=True, help="fileset JSONL with audio, text, condition per row")
    model.add_argument(
        "--audio-fileset", required=True, help="the fileset that holds the test audio, e.g. default/clips"
    )
    model.add_argument("--asr-prompt", default="Transcribe the following audio.")
    model.add_argument("--audio-first", action="store_true", help="put the audio before the instruction in the prompt")
    model.add_argument(
        "--inference-param",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="an extra inference parameter for the evaluated model, with a JSON value, e.g. "
        'max_tokens=256, or, for a vLLM-specific field, extra_body=\'{"chat_template_kwargs": {"enable_thinking": false}}\'; '
        "repeatable",
    )
    gen = parser.add_argument_group("text generation (Data Designer)")
    gen.add_argument("--generator-provider", required=True, help="a Helix provider that serves the text model")
    gen.add_argument("--generator-model", required=True)
    gen.add_argument(
        "--describe",
        action="append",
        default=[],
        metavar="CONDITION=TEXT",
        help="what a condition means, in plain words, for the text model; repeatable",
    )
    tts = parser.add_argument_group("speech synthesis")
    tts.add_argument("--tts-provider", default="speech")
    tts.add_argument("--tts-model", default="magpie")
    tts.add_argument("--speakers", type=int, nargs="+", default=[0, 1, 2, 3, 4], help="speaker indices to alternate")
    tts.add_argument("--synthesis-fileset", default="asr-loop-synthetic")
    srv = parser.add_argument_group("the speech service that serves the models")
    srv.add_argument("--service-url", default="http://127.0.0.1:8092", help="its address as this machine sees it")
    train = parser.add_argument_group("training")
    train.add_argument("--python", default=sys.executable, help="a Python with NeMo, as the training machine sees it")
    train.add_argument("--scratch", type=Path, required=True, help="a directory for work files and the report")
    train.add_argument("--steps", type=int, default=200)
    train.add_argument("--lr", type=float, default=1e-4)
    train.add_argument("--batch-size", type=int, default=8)
    train.add_argument("--train-encoder", action="store_true", help="also train the encoder (default: frozen)")
    train.add_argument("--timeout-minutes", type=float, default=120.0, help="limit for one training job")
    train.add_argument(
        "--train-env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="an environment variable for the training job, e.g. HF_HOME=/data/hf; repeatable",
    )
    train.add_argument("--max-resumes", type=int, default=2, help="reruns of a failed or timed-out job, with --resume")
    family = parser.add_argument_group("the model family")
    family.add_argument(
        "--model-family",
        choices=["nemo-asr", "salm"],
        default="nemo-asr",
        help="nemo-asr: a NeMo ASR model (Parakeet, Canary, ...) trained by train_asr.py and served by "
        "speech_service.py. salm: a speech LLM (Nemotron Transcribe) trained by train_salm.py with the NeMo Speech "
        "toolkit; you must say how to serve the result with --register-command.",
    )
    family.add_argument(
        "--train-script",
        help="a training script of your own, with the contract of train_asr.py (reads --manifest, writes "
        "<out>/done.json and the artifact the family expects), instead of the family's default",
    )
    family.add_argument(
        "--salm-toolkit", type=Path, help="salm: the root of a NeMo Speech checkout, on the training machine"
    )
    family.add_argument(
        "--register-command",
        help="salm: a command that makes the trained model servable, with {name} and {path} filled in, e.g. one that "
        "restarts a vLLM server on that directory and registers it as a Helix provider",
    )
    launch = parser.add_argument_group("where training runs")
    launch.add_argument("--launcher", choices=["local", "slurm"], default="local")
    launch.add_argument("--gpus", help="local: CUDA_VISIBLE_DEVICES for the training job, e.g. 0")
    launch.add_argument("--slurm-host", help="slurm: the login node")
    launch.add_argument("--slurm-dir", help="slurm: a directory on a shared filesystem for job files")
    launch.add_argument(
        "--sbatch-option",
        action="append",
        default=[],
        help="slurm: a #SBATCH option such as account=team or gres=gpu:1, repeatable",
    )
    launch.add_argument("--ssh", default="ssh", help="slurm: the ssh command, e.g. 'ssh' or 'ssh -J jump'")
    launch.add_argument("--slurm-setup", default="", help="slurm: shell to run before training, e.g. activate an env")
    launch.add_argument(
        "--slurm-prefix",
        default="",
        help="slurm: goes before the training command, e.g. 'srun --container-image=/x/nemo.sqsh --container-workdir={remote}'",
    )
    launch.add_argument("--no-fetch", action="store_true", help="slurm: leave the trained checkpoint on the cluster")
    launch.add_argument("--max-queue-minutes", type=float, default=60.0)
    loop = parser.add_argument_group("the loop")
    loop.add_argument("--weak-k", type=int, default=3)
    loop.add_argument("--min-units", type=float, default=100.0)
    loop.add_argument("--per-condition", type=int, default=50)
    loop.add_argument("--overlap-n", type=int, default=5)
    loop.add_argument("--min-improvement", type=float, default=0.1)
    loop.add_argument("--max-condition-regression", type=float, default=1.0)
    loop.add_argument(
        "--bootstrap-confidence",
        type=float,
        default=None,
        metavar="C",
        help="also require the paired bootstrap interval of the change (confidence C, e.g. 0.95) to exclude zero; "
        "off by default. See the README for why a fixed threshold can measure noise on a small test set.",
    )
    loop.add_argument("--max-iterations", type=int, default=3)
    parser.add_argument(
        "--also-protect",
        action="append",
        default=[],
        metavar="FILESET#PATH",
        help="another JSONL with a text field whose transcripts the overlap gate must also protect, e.g. "
        "default/clips#test.jsonl; repeatable",
    )
    parser.add_argument("--report", type=Path, help="where to write the JSON report (default: <scratch>/report.json)")
    args = parser.parse_args(argv)
    if args.bootstrap_confidence is not None and not 0 < args.bootstrap_confidence < 1:
        parser.error("--bootstrap-confidence must be between 0 and 1")
    if args.model_family == "salm" and not (args.salm_toolkit and args.register_command):
        parser.error("--model-family salm needs --salm-toolkit and --register-command")
    if args.launcher == "slurm" and not (args.slurm_host and args.slurm_dir):
        parser.error("--launcher slurm needs --slurm-host and --slurm-dir")
    return args


def _pairs(values: Sequence[str], option: str, shape: str) -> dict[str, str]:
    pairs = {}
    for value in values:
        name, sep, text = value.partition("=")
        if not sep or not name.strip() or not text.strip():
            raise SystemExit(f"{option} expects {shape}, got {value!r}")
        pairs[name.strip()] = text.strip()
    return pairs


def parse_descriptions(values: Sequence[str]) -> dict[str, str]:
    return _pairs(values, "--describe", "CONDITION=TEXT")


def parse_inference_params(values: Sequence[str]) -> dict[str, Any]:
    """``KEY=JSON`` pairs; a value that is not valid JSON is taken as a plain string."""
    params: dict[str, Any] = {}
    for key, raw in _pairs(values, "--inference-param", "KEY=JSON").items():
        try:
            params[key] = json.loads(raw)
        except json.JSONDecodeError:
            params[key] = raw
    return params


def parse_env(values: Sequence[str]) -> dict[str, str]:
    return _pairs(values, "--train-env", "KEY=VALUE")


def load_texts(client: Any, ref: str, *, text_key: str = "text") -> list[str]:
    """The ``text_key`` values of a JSONL file in a fileset, given as ``[workspace/]fileset#path``."""
    location, sep, path = ref.partition("#")
    if not sep or not path:
        raise SystemExit(f"--also-protect expects FILESET#PATH, got {ref!r}")
    workspace, _, fileset = location.rpartition("/")
    data = client.files.download_file(workspace=workspace or "default", name=fileset, path=path).read()
    rows = (json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip())
    return [row[text_key] for row in rows if isinstance(row.get(text_key), str)]


def family_options(args: argparse.Namespace) -> dict[str, Any]:
    """The trainer settings that depend on the model family."""
    if args.model_family == "nemo-asr":
        return {"train_script": args.train_script} if args.train_script else {}
    return {
        "train_script": args.train_script or "train_salm.py",
        "artifact": "model",
        "extra_args": ["--toolkit", str(args.salm_toolkit)],
        "registrar": build_registrar(args.register_command),
    }


def build_registrar(command: str) -> Any:
    """A registrar that runs ``command`` with ``{name}`` and ``{path}`` replaced."""

    def register(name: str, path: str) -> None:
        subprocess.run(shlex.split(command.format(name=name, path=path)), check=True)

    return register


def build_launcher(args: argparse.Namespace) -> Launcher:
    if args.launcher == "local":
        return LocalLauncher(gpus=args.gpus)
    return SlurmLauncher(
        host=args.slurm_host,
        remote_dir=args.slurm_dir,
        sbatch_options=["--" + option.lstrip("-") for option in args.sbatch_option],
        ssh=shlex.split(args.ssh),
        setup=args.slurm_setup,
        fetch=not args.no_fetch,
        command_prefix=args.slurm_prefix,
        max_queue_seconds=args.max_queue_minutes * 60,
    )


def build_loop_config(args: argparse.Namespace) -> LoopConfig:
    return LoopConfig(
        weak_k=args.weak_k,
        min_units=args.min_units,
        per_condition=args.per_condition,
        overlap_n=args.overlap_n,
        min_improvement=args.min_improvement,
        max_condition_regression=args.max_condition_regression,
        confidence=args.bootstrap_confidence,
        max_iterations=args.max_iterations,
    )


def build_platform(args: argparse.Namespace, client: Any) -> HelixPlatform:
    workspace = args.base_model.partition("/")[0] if "/" in args.base_model else "default"
    base_name = args.base_model.rpartition("/")[2]
    trainer = AsrTrainer(
        client,
        checkpoints={base_name: args.base_checkpoint},
        launcher=build_launcher(args),
        scratch=args.scratch / "runs",
        python=args.python,
        service_url=args.service_url,
        workspace=workspace,
        fileset=args.synthesis_fileset,
        steps=args.steps,
        lr=args.lr,
        batch_size=args.batch_size,
        train_encoder=args.train_encoder,
        timeout_seconds=args.timeout_minutes * 60,
        max_resumes=args.max_resumes,
        env=parse_env(args.train_env),
        **family_options(args),
    )
    synthesizer = HelixSynthesizer(
        client,
        provider=args.tts_provider,
        model=args.tts_model,
        fileset=args.synthesis_fileset,
        workspace=workspace,
        speakers=args.speakers,
    )
    return HelixPlatform(
        client,
        test_dataset=args.test_dataset,
        audio_fileset=args.audio_fileset,
        asr_prompt=args.asr_prompt,
        audio_first=args.audio_first,
        inference_params=parse_inference_params(args.inference_param),
        generator_provider=args.generator_provider,
        generator_model=args.generator_model,
        trainer=trainer,
        synthesizer=synthesizer,
        cache_dir=args.scratch / "generated",
        condition_descriptions=parse_descriptions(args.describe),
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from nemo_helix_plugin.client.client import NemoClient

    args.scratch.mkdir(parents=True, exist_ok=True)
    client = NemoClient.from_config()
    platform = build_platform(args, client)
    config = build_loop_config(args)
    try:
        protected = [text for ref in args.also_protect for text in load_texts(client, ref)]
        reports = run_loop(platform, args.base_model, config, protected)
    except (LoopError, TrainingError, SynthesisError) as exc:
        logger.error("the loop stopped: %s", exc)
        logger.error("nothing was lost: running the same command again resumes from what finished")
        return 1
    report_path = args.report or args.scratch / "report.json"
    report_path.write_text(
        json.dumps({"config": asdict(config), "iterations": [r.as_dict() for r in reports]}, indent=2), encoding="utf-8"
    )
    for r in reports:
        print(
            f"iteration {r.iteration}: {r.status}  champion {r.champion} {r.champion_rate:.2f}%"
            + (f"  challenger {r.challenger} {r.challenger_rate:.2f}%" if r.challenger else "")
            + f"  ({r.reason})"
        )
        if r.challenger_conditions:
            print(
                "   by condition: "
                + ", ".join(
                    f"{name} {r.champion_conditions[name]:.2f}% -> {rate:.2f}%"
                    for name, rate in r.challenger_conditions.items()
                    if rate is not None and r.champion_conditions.get(name) is not None
                )
            )
    print(f"report: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
