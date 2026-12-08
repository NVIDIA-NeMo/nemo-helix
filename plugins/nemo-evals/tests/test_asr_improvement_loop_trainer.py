# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The trainer step: data preparation, the job and its resumes, idempotent reruns, and registration in Helix."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/asr_improvement_loop"


def _load(name: str) -> ModuleType:
    # No bytecode: a `__pycache__` beside the example would be uploaded with it.
    path = EXAMPLE / f"{name}.py"
    sys.path.insert(0, str(EXAMPLE))
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes_bytecode
        sys.path.remove(str(EXAMPLE))
    return module


run_loop = _load("run_loop")
launchers = _load("launchers")
trainer_module = _load("asr_trainer")
Candidate = run_loop.Candidate


def _wav(seconds: float = 2.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(16_000)
        clip.writeframes(b"\x00\x00" * int(16_000 * seconds))
    return buffer.getvalue()


class FakeService:
    """Stands in for the speech service: records /admin/models calls and can be told to fail."""

    def __init__(self) -> None:
        self.loaded: list[dict[str, str]] = []
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if outer.status == 200:
                    outer.loaded.append(body)
                self.send_response(outer.status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def service():
    fake = FakeService()
    yield fake
    fake.close()


class FakeClient:
    """Files and models as the trainer uses them. Helix lists whatever the service loaded."""

    def __init__(self, service: FakeService, *, lists_models: bool = True) -> None:
        self.service, self.lists_models = service, lists_models
        self.downloads: list[str] = []
        self.files = SimpleNamespace(download_file=self._download)
        self.models = SimpleNamespace(list_models=self._list)

    def _download(self, *, workspace: str, name: str, path: str) -> Any:
        self.downloads.append(path)
        return SimpleNamespace(read=lambda: _wav())

    def _list(self, *, workspace: str) -> Any:
        names = [entry["name"] for entry in self.service.loaded] if self.lists_models else []
        # Like the real paginated response: iterable, and no `.data()`.
        return iter([SimpleNamespace(name=n, model_providers=["default/speech"]) for n in ["parakeet-tdt", *names]])


class FakeLauncher:
    """Runs no job. Each call follows the next scripted outcome and leaves what a real job would leave."""

    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = list(outcomes)
        self.commands: list[list[str]] = []

    def run(self, command: list[str], *, workdir: Path, log: Path, timeout_seconds: float, env: Any = None):
        self.commands.append(list(command))
        outcome = self.outcomes.pop(0) if self.outcomes else "completed"
        out = workdir / "out"
        out.mkdir(exist_ok=True)
        log.write_text(f"fake job log, outcome {outcome}\n")
        if outcome == "completed":
            (out / "model.nemo").write_bytes(b"checkpoint")
            (out / "done.json").write_text(json.dumps({"steps": 20, "train_loss": 0.5}))
        else:
            (out / "ckpt").mkdir(exist_ok=True)
            (out / "ckpt" / "last.ckpt").write_bytes(b"partial")
        return launchers.JobResult(outcome, 0 if outcome == "completed" else None, log, 1.0)


EXAMPLES = [Candidate(f"a training sentence {i}", "noisy", f"audio/clip{i}.wav") for i in range(3)]


def _trainer(tmp_path: Path, service: FakeService, launcher: Any, **kwargs: Any):
    client = kwargs.pop("client", None) or FakeClient(service)
    checkpoints = kwargs.pop("checkpoints", {"parakeet-tdt": "nvidia/parakeet-tdt-0.6b-v2"})
    return (
        trainer_module.AsrTrainer(
            client,
            checkpoints=checkpoints,
            launcher=launcher,
            scratch=tmp_path / "runs",
            python="python3",
            service_url=service.url,
            steps=20,
            register_timeout=kwargs.pop("register_timeout", 5.0),
            **kwargs,
        ),
        client,
        checkpoints,
    )


def test_a_candidate_is_trained_registered_and_named_in_the_workspace(tmp_path: Path, service: FakeService):
    launcher = FakeLauncher(["completed"])
    trainer, client, checkpoints = _trainer(tmp_path, service, launcher)

    ref = trainer("default/parakeet-tdt", EXAMPLES)

    name = ref.removeprefix("default/")
    assert ref.startswith("default/parakeet-tdt-ft-")
    workdir = tmp_path / "runs" / name
    rows = [json.loads(line) for line in (workdir / "train.jsonl").read_text().splitlines()]
    assert [(r["audio_filepath"], r["text"]) for r in rows] == [
        (f"data/audio/clip{i}.wav", f"a training sentence {i}") for i in range(3)
    ]
    assert all(r["duration"] == pytest.approx(2.0) for r in rows)
    assert (workdir / "train_asr.py").exists()
    assert client.downloads == [f"audio/clip{i}.wav" for i in range(3)]
    command = launcher.commands[0]
    assert command[:2] == ["python3", "train_asr.py"]
    assert command[command.index("--base") + 1] == "nvidia/parakeet-tdt-0.6b-v2"
    assert "--resume" in command and "--train-encoder" not in command  # an earlier run's checkpoint is picked up
    assert service.loaded == [{"name": name, "path": str((workdir / "out/model.nemo").resolve())}]
    assert checkpoints[name] == str((workdir / "out/model.nemo").resolve())
    assert trainer.last_run.attempts == 1 and not trainer.last_run.reused and trainer.last_run.steps == 20


@pytest.mark.parametrize("first", ["failed", "timeout"])
def test_a_failed_or_timed_out_job_is_resumed_from_its_checkpoint(tmp_path: Path, service: FakeService, first: str):
    launcher = FakeLauncher([first, "completed"])
    trainer, _, _ = _trainer(tmp_path, service, launcher)

    trainer("default/parakeet-tdt", EXAMPLES)

    assert [("--resume" in c) for c in launcher.commands] == [True, True]
    assert trainer.last_run.attempts == 2
    assert len(service.loaded) == 1


def test_resumes_stop_at_the_limit_and_the_error_carries_the_log(tmp_path: Path, service: FakeService):
    launcher = FakeLauncher(["failed", "timeout", "failed"])
    trainer, _, _ = _trainer(tmp_path, service, launcher, max_resumes=2)

    with pytest.raises(trainer_module.TrainingError, match="(?s)3 attempts.*fake job log, outcome failed"):
        trainer("default/parakeet-tdt", EXAMPLES)

    assert len(launcher.commands) == 3
    assert service.loaded == []


def test_a_job_that_exits_cleanly_without_a_checkpoint_counts_as_failed(tmp_path: Path, service: FakeService):
    class Silent(FakeLauncher):
        def run(self, command, *, workdir, log, timeout_seconds, env=None):
            self.commands.append(list(command))
            log.write_text("exited 0 but wrote nothing\n")
            return launchers.JobResult("completed", 0, log, 1.0)

    trainer, _, _ = _trainer(tmp_path, service, Silent([]), max_resumes=1)

    with pytest.raises(trainer_module.TrainingError, match="2 attempts"):
        trainer("default/parakeet-tdt", EXAMPLES)


def test_rerunning_the_same_step_does_not_train_again(tmp_path: Path, service: FakeService):
    launcher = FakeLauncher(["completed"])
    trainer, client, _ = _trainer(tmp_path, service, launcher)
    first = trainer("default/parakeet-tdt", EXAMPLES)

    second = trainer("default/parakeet-tdt", EXAMPLES)

    assert second == first
    assert len(launcher.commands) == 1
    assert trainer.last_run.reused and trainer.last_run.attempts == 0
    assert len(client.downloads) == 3  # the audio was not fetched again either
    assert len(service.loaded) == 2  # registering again is harmless and makes sure the service still has it


def test_the_next_iteration_trains_from_the_new_champion(tmp_path: Path, service: FakeService):
    launcher = FakeLauncher(["completed", "completed"])
    trainer, _, checkpoints = _trainer(tmp_path, service, launcher)
    champion = trainer("default/parakeet-tdt", EXAMPLES)

    second = trainer(champion, [Candidate("a different sentence", "clean", "audio/other.wav")])

    base = launcher.commands[1][launcher.commands[1].index("--base") + 1]
    assert base == checkpoints[champion.removeprefix("default/")]
    assert base.endswith("out/model.nemo")
    assert second != champion and second.startswith(f"{champion}-ft-")


def test_the_name_depends_on_base_examples_and_settings_but_not_order():
    name = trainer_module.candidate_name
    settings = {"steps": 20}
    base = name("m", "src", EXAMPLES, settings)

    assert base == name("m", "src", list(reversed(EXAMPLES)), settings)
    assert base != name("m", "other", EXAMPLES, settings)
    assert base != name("m", "src", EXAMPLES[:2], settings)
    assert base != name("m", "src", EXAMPLES, {"steps": 21})
    assert base.startswith("m-ft-")


def test_no_examples_or_an_unknown_base_is_an_error(tmp_path: Path, service: FakeService):
    trainer, _, _ = _trainer(tmp_path, service, FakeLauncher([]))

    with pytest.raises(trainer_module.TrainingError, match="no examples"):
        trainer("default/parakeet-tdt", [])
    with pytest.raises(trainer_module.TrainingError, match="no checkpoint is known for 'default/mystery'"):
        trainer("default/mystery", EXAMPLES)


def test_a_service_that_cannot_load_the_checkpoint_is_reported(tmp_path: Path, service: FakeService):
    service.status = 500
    trainer, _, _ = _trainer(tmp_path, service, FakeLauncher(["completed"]))

    with pytest.raises(trainer_module.TrainingError, match="speech service could not load"):
        trainer("default/parakeet-tdt", EXAMPLES)


def test_a_model_that_helix_never_lists_is_reported(tmp_path: Path, service: FakeService):
    trainer, _, _ = _trainer(
        tmp_path,
        service,
        FakeLauncher(["completed"]),
        client=FakeClient(service, lists_models=False),
        register_timeout=0.2,
    )

    with pytest.raises(trainer_module.TrainingError, match="did not link"):
        trainer("default/parakeet-tdt", EXAMPLES)


def test_a_launcher_that_cannot_run_the_job_is_reported(tmp_path: Path, service: FakeService):
    class Broken:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise launchers.LauncherError("cluster unreachable")

    trainer, _, _ = _trainer(tmp_path, service, Broken())

    with pytest.raises(trainer_module.TrainingError, match="cluster unreachable"):
        trainer("default/parakeet-tdt", EXAMPLES)


def test_a_stale_entity_without_a_provider_is_not_ready_until_helix_links_it(
    tmp_path: Path, service: FakeService, monkeypatch: pytest.MonkeyPatch
):
    """After a service restart Helix can still list a candidate that no provider serves; calling it gives a 422."""
    trainer, client, _ = _trainer(tmp_path, service, FakeLauncher(["completed"]), register_timeout=10.0)
    polls: list[int] = []

    def list_models(*, workspace: str) -> Any:
        polls.append(1)
        providers = [] if len(polls) < 3 else ["default/speech"]  # linked on the third look
        names = [entry["name"] for entry in service.loaded]
        return iter([SimpleNamespace(name=n, model_providers=providers) for n in names])

    client.models = SimpleNamespace(list_models=list_models)
    monkeypatch.setattr(trainer_module.time, "sleep", lambda seconds: None)  # do not wait out the poll interval

    trainer("default/parakeet-tdt", EXAMPLES)

    assert len(polls) == 3
