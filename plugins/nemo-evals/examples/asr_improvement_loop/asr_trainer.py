# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fine-tune an ASR model on the loop's synthetic audio and register the result in NeMo Helix as a new model.

``AsrTrainer`` is the loop's ``train`` step. It downloads the examples' audio from the Helix fileset, writes a NeMo
manifest, runs ``train_asr.py`` through a launcher (this machine or a Slurm cluster), and loads the trained checkpoint
into the speech service so that Helix lists it as a model next to the champion. The loop then scores it exactly as it
scored the champion.

- The new model's name comes from a hash of the base checkpoint, the examples, and the training settings. The same
  inputs give the same name and the same work directory, so a rerun finds the finished checkpoint and does not train
  again.
- Every attempt passes ``--resume``, so a job that failed or timed out, in this run or an earlier one, continues from
  its last checkpoint. A failed attempt is retried up to ``max_resumes`` times. After that, ``TrainingError`` carries the end of the job log.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sys
import time
import urllib.error
import urllib.request
import wave
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from launchers import Launcher, LauncherError
from run_loop import Candidate

logger = logging.getLogger(__name__)

HERE = Path(__file__).parent
Registrar = Callable[[str, str], None]


class TrainingError(RuntimeError):
    """Training or registering the candidate failed in a way a rerun of the same step may fix."""


def candidate_name(base_name: str, base_source: str, examples: Sequence[Candidate], settings: Mapping[str, Any]) -> str:
    """A stable name for the model trained from this base, these examples, and these settings."""
    payload = json.dumps(
        {
            "base": base_source,
            "examples": sorted((c.audio or "", c.text) for c in examples),
            "settings": dict(settings),
        },
        sort_keys=True,
    )
    return f"{base_name}-ft-{hashlib.sha1(payload.encode()).hexdigest()[:8]}"


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as clip:
        return clip.getnframes() / clip.getframerate()


@dataclass(frozen=True)
class TrainingRun:
    name: str
    attempts: int
    reused: bool
    seconds: float
    steps: int | None
    train_loss: float | None


class AsrTrainer:
    """Train a candidate from the champion with the loop's examples and register it in Helix.

    ``checkpoints`` maps a model name to the checkpoint it was made from (a ``.nemo`` path or a NeMo pretrained name);
    each trained candidate is added, so a later iteration can train from it. ``python`` is the interpreter that has
    NeMo, as the launcher's machine sees it. The loop passes the champion as ``<workspace>/<name>``.
    """

    def __init__(
        self,
        client: Any,
        *,
        checkpoints: MutableMapping[str, str],
        launcher: Launcher,
        scratch: Path,
        python: str = sys.executable,
        service_url: str = "http://127.0.0.1:8092",
        workspace: str = "default",
        fileset: str = "asr-loop-synthetic",
        steps: int = 200,
        lr: float = 1e-4,
        batch_size: int = 8,
        train_encoder: bool = False,
        timeout_seconds: float = 3600.0,
        max_resumes: int = 2,
        register_timeout: float = 180.0,
        env: Mapping[str, str] | None = None,
        train_script: str = "train_asr.py",
        artifact: str = "model.nemo",
        extra_args: Sequence[str] = (),
        registrar: Registrar | None = None,
    ) -> None:
        self._client, self._checkpoints, self._launcher = client, checkpoints, launcher
        self._scratch, self._python = Path(scratch), python
        self._service_url, self._workspace, self._fileset = service_url.rstrip("/"), workspace, fileset
        self._settings = {
            "steps": steps,
            "lr": lr,
            "batch_size": batch_size,
            "train_encoder": train_encoder,
            "script": train_script if Path(train_script).parent != Path(".") else Path(train_script).name,
        }
        script = Path(train_script)
        # A bare name is one of the scripts next to this file; a path is a script of your own with the same contract.
        self._script_source = script if script.parent != Path(".") else HERE / script
        self._train_script, self._artifact = script.name, artifact
        self._extra_args, self._registrar = list(extra_args), registrar
        self._timeout, self._max_resumes, self._register_timeout = timeout_seconds, max_resumes, register_timeout
        self._env = dict(env or {})
        self.last_run: TrainingRun | None = None

    def __call__(self, base_model: str, examples: Sequence[Candidate]) -> str:
        if not examples:
            raise TrainingError("no examples to train on")
        base_name = base_model.rpartition("/")[2]
        source = self._checkpoints.get(base_name)
        if source is None:
            raise TrainingError(
                f"no checkpoint is known for {base_model!r}; pass it in checkpoints={{{base_name!r}: ...}}"
            )
        name = candidate_name(base_name, source, examples, self._settings)
        workdir = self._scratch / name
        out = workdir / "out"
        started = time.monotonic()
        reused = (out / "done.json").exists() and (out / self._artifact).exists()
        attempts = 0
        if reused:
            logger.info("%s is already trained; not training again", name)
        else:
            self._prepare(workdir, examples)
            attempts = self._train(workdir, source)
        self._checkpoints[name] = str((out / self._artifact).resolve())
        self._register(name, self._checkpoints[name])
        info = json.loads((out / "done.json").read_text(encoding="utf-8"))
        self.last_run = TrainingRun(
            name, attempts, reused, time.monotonic() - started, info.get("steps"), info.get("train_loss")
        )
        return f"{self._workspace}/{name}"

    def _prepare(self, workdir: Path, examples: Sequence[Candidate]) -> None:
        """Download the audio, write the manifest, and put the training script next to them."""
        rows = []
        for example in examples:
            target = workdir / "data" / str(example.audio)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                response = self._client.files.download_file(
                    workspace=self._workspace, name=self._fileset, path=example.audio
                )
                target.write_bytes(response.read())
            rows.append(
                {
                    "audio_filepath": f"data/{example.audio}",
                    "duration": round(wav_seconds(target), 3),
                    "text": example.text,
                }
            )
        (workdir / "train.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        shutil.copy(self._script_source, workdir / self._train_script)

    def _command(self, source: str) -> list[str]:
        s = self._settings
        command = [
            self._python,
            self._train_script,
            "--base",
            source,
            "--manifest",
            "train.jsonl",
            "--out",
            "out",
            "--steps",
            str(s["steps"]),
            "--lr",
            str(s["lr"]),
            "--batch-size",
            str(s["batch_size"]),
        ]
        if s["train_encoder"]:
            command.append("--train-encoder")
        command.append("--resume")  # picks up the last checkpoint of an earlier run or attempt, if there is one
        return [*command, *self._extra_args]

    def _train(self, workdir: Path, source: str) -> int:
        """Run the job, resuming after a failure. Returns how many attempts it took."""
        out = workdir / "out"
        for attempt in range(self._max_resumes + 1):
            log = workdir / f"train.{attempt}.log"
            try:
                result = self._launcher.run(
                    self._command(source),
                    workdir=workdir,
                    log=log,
                    timeout_seconds=self._timeout,
                    env=self._env,
                )
            except LauncherError as exc:
                raise TrainingError(f"could not run the training job: {exc}") from exc
            if result.ok and (out / self._artifact).exists() and (out / "done.json").exists():
                return attempt + 1
            logger.warning(
                "training attempt %d %s (exit %s); log %s", attempt + 1, result.status, result.returncode, log
            )
        tail = log.read_text(errors="replace")[-1500:] if log.exists() else ""
        raise TrainingError(
            f"training did not finish after {self._max_resumes + 1} attempts (last: {result.status}). Log tail:\n{tail}"
        )

    def _register(self, name: str, path: str) -> None:
        """Make the model servable, then wait until Helix lists it linked to a provider.

        By default the checkpoint is loaded into the speech service. A ``registrar`` replaces that, for models that
        another server serves.
        """
        if self._registrar is not None:
            try:
                self._registrar(name, path)
            except Exception as exc:  # the command is the caller's; any failure is a failed registration
                raise TrainingError(f"could not make {name} servable: {exc}") from exc
            self._wait_linked(name)
            return
        request = urllib.request.Request(
            f"{self._service_url}/admin/models",
            data=json.dumps({"name": name, "path": path}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise TrainingError(f"the speech service could not load {name}: {exc}") from exc
        self._wait_linked(name)

    def _wait_linked(self, name: str) -> None:
        deadline = time.monotonic() + self._register_timeout
        while time.monotonic() < deadline:
            page = self._client.models.list_models(workspace=self._workspace)
            # An entity can outlive a service restart without a provider; only a linked one can be called.
            if any(entity.name == name and entity.model_providers for entity in page):
                return
            time.sleep(2.0)
        raise TrainingError(f"Helix did not link {name!r} to a provider within {self._register_timeout:.0f} s")
