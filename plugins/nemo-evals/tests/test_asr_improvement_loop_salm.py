# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The speech-LLM (Nemotron Transcribe) path: the toolkit wrapper, the trainer's SALM mode, and the runner's options."""

from __future__ import annotations

import importlib.util
import json
import sys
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


for _name in ("run_loop", "launchers", "synthesize", "asr_trainer"):
    _load(_name)
salm = _load("train_salm")
cli = _load("run")


def _rows(count: int) -> list[dict[str, Any]]:
    return [{"audio_filepath": f"data/clip{i}.wav", "duration": 2.0, "text": f"sentence {i}"} for i in range(count)]


def test_every_nth_clip_is_held_out_and_audio_paths_become_absolute(tmp_path: Path):
    train, val = salm.split_manifest(_rows(20), tmp_path, every=10)

    assert [r["text"] for r in val] == ["sentence 9", "sentence 19"]
    assert len(train) == 18 and not {r["text"] for r in train} & {r["text"] for r in val}
    assert all(Path(r["audio_filepath"]).is_absolute() for r in train + val)
    assert train[0]["audio_filepath"] == str((tmp_path / "data/clip0.wav").resolve())


def test_a_small_manifest_still_gets_a_validation_clip(tmp_path: Path):
    train, val = salm.split_manifest(_rows(3), tmp_path, every=10)

    assert len(train) == 2 and [r["text"] for r in val] == ["sentence 2"]


def test_manifests_with_too_few_or_malformed_rows_are_refused(tmp_path: Path):
    one = tmp_path / "one.jsonl"
    one.write_text(json.dumps(_rows(1)[0]) + "\n")
    bad = tmp_path / "bad.jsonl"
    bad.write_text("".join(json.dumps(r) + "\n" for r in [*_rows(2), {"audio_filepath": "x.wav", "text": " "}]))

    with pytest.raises(SystemExit, match="at least 2 rows"):
        salm.read_manifest(one)
    with pytest.raises(SystemExit, match="row 2 needs"):
        salm.read_manifest(bad)


def test_the_three_toolkit_commands_follow_the_documented_workflow(tmp_path: Path):
    args = salm.parse_args(
        ["--base", "/m/nemotron", "--manifest", "t.jsonl", "--out", str(tmp_path), "--toolkit", "/src/speech",
         "--steps", "200", "--lr", "1e-4", "--batch-size", "4", "--python", "py"]
    )  # fmt: skip

    make, run, export = salm.toolkit_commands(args, tmp_path / "train.jsonl", tmp_path / "val.jsonl")

    ft = "/src/speech/examples/speechlm2/finetuning"
    assert make[:3] == ["py", f"{ft}/make_ft_config.py", "--checkpoint"] and make[3] == "/m/nemotron"
    assert make[make.index("--tune-mode") + 1] == "lora" and "--train-encoder" not in make
    assert make[make.index("--prompt") + 1] == "Transcribe the following audio."
    assert run == [
        "py",
        f"{ft}/run_training.py",
        "--config",
        str(tmp_path / "ft.yaml"),
        "--preflight",
        "--smoke",
        "--keep-steps",
        "200",
    ]
    assert export[:2] == ["py", f"{ft}/export_checkpoint.py"] and export[-3:] == [
        "--out",
        str(tmp_path / "model"),
        "--delete-ckpt",
    ]
    assert (
        export[export.index("--step") + 1] == "200" and export[export.index("--base-checkpoint") + 1] == "/m/nemotron"
    )


def test_the_encoder_can_be_trained_and_the_smoke_test_skipped(tmp_path: Path):
    args = salm.parse_args(
        ["--base", "b", "--manifest", "m", "--out", str(tmp_path), "--toolkit", "t", "--train-encoder", "--no-smoke"]
    )

    make, run, _ = salm.toolkit_commands(args, tmp_path / "a", tmp_path / "b")

    assert "--train-encoder" in make and "--smoke" not in run


@pytest.mark.parametrize("bad", [["--steps", "0"], ["--batch-size", "0"], ["--val-every", "1"]])
def test_nonsense_numbers_are_refused(bad: list[str]):
    with pytest.raises(SystemExit):
        salm.parse_args(["--base", "b", "--manifest", "m", "--out", "o", "--toolkit", "t", *bad])


def _fake_toolkit(root: Path, *, fail: str | None = None) -> Path:
    """A toolkit whose three scripts record their arguments and leave what the real ones leave."""
    ft = root / "examples" / "speechlm2" / "finetuning"
    ft.mkdir(parents=True)
    log = root / "calls.jsonl"
    common = f"import json, sys\nopen({str(log)!r}, 'a').write(json.dumps([__file__.rsplit('/', 1)[1], sys.argv[1:]]) + '\\n')\n"
    scripts = {
        "make_ft_config.py": "import pathlib\nargs = sys.argv[1:]\npathlib.Path(args[args.index('--out') + 1]).write_text('config')\n",
        "run_training.py": "",
        "export_checkpoint.py": "import pathlib\nargs = sys.argv[1:]\nout = pathlib.Path(args[args.index('--out') + 1])\nout.mkdir()\n(out / 'config.json').write_text('{}')\n",
    }
    for name, body in scripts.items():
        failing = "sys.exit(3)\n" if fail == name else ""
        (ft / name).write_text(common + failing + body)
    return log


def _train_dir(tmp_path: Path) -> tuple[Path, Path]:
    work = tmp_path / "work"
    work.mkdir()
    (work / "train.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _rows(12)))
    return work, tmp_path / "toolkit"


def test_the_wrapper_runs_the_three_steps_and_writes_a_done_file(tmp_path: Path):
    work, toolkit = _train_dir(tmp_path)
    log = _fake_toolkit(toolkit)

    code = salm.main(["--base", "/m/base", "--manifest", str(work / "train.jsonl"), "--out", str(work / "out"),
                      "--toolkit", str(toolkit), "--steps", "50", "--python", sys.executable])  # fmt: skip

    assert code == 0
    assert [call[0] for call in map(json.loads, log.read_text().splitlines())] == [
        "make_ft_config.py", "run_training.py", "export_checkpoint.py",
    ]  # fmt: skip
    done = json.loads((work / "out" / "done.json").read_text())
    assert (done["family"], done["steps"], done["clips"], done["validation_clips"]) == ("salm", 50, 11, 1)
    assert (work / "out" / "model" / "config.json").exists()
    assert len((work / "out" / "val_manifest.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("failing", ["make_ft_config.py", "run_training.py", "export_checkpoint.py"])
def test_a_failing_toolkit_step_stops_the_wrapper_with_its_exit_code_and_writes_no_done_file(
    tmp_path: Path, failing: str
):
    work, toolkit = _train_dir(tmp_path)
    log = _fake_toolkit(toolkit, fail=failing)

    code = salm.main(["--base", "b", "--manifest", str(work / "train.jsonl"), "--out", str(work / "out"),
                      "--toolkit", str(toolkit), "--python", sys.executable])  # fmt: skip

    assert code == 3 and not (work / "out" / "done.json").exists()
    assert json.loads(log.read_text().splitlines()[-1])[0] == failing  # nothing ran after the failing step


def test_salm_needs_a_toolkit_and_a_way_to_serve_the_result(capsys: pytest.CaptureFixture[str]):
    base = ["--base-model", "default/nemotron", "--base-checkpoint", "/m/n", "--test-dataset", "default/c#m.jsonl",
            "--audio-fileset", "default/c", "--generator-provider", "default/t", "--generator-model", "m", "--scratch", "s"]  # fmt: skip

    with pytest.raises(SystemExit):
        cli.parse_args([*base, "--model-family", "salm", "--salm-toolkit", "/src/speech"])
    assert "--salm-toolkit and --register-command" in capsys.readouterr().err
    args = cli.parse_args(
        [*base, "--model-family", "salm", "--salm-toolkit", "/src/speech", "--register-command", "serve {name} {path}"]
    )

    options = cli.family_options(args)
    assert (options["train_script"], options["artifact"], options["extra_args"]) == (
        "train_salm.py",
        "model",
        ["--toolkit", "/src/speech"],
    )
    assert cli.family_options(cli.parse_args(base)) == {}


def test_the_registration_command_gets_the_model_name_and_path(tmp_path: Path):
    out = tmp_path / "registered.txt"
    register = cli.build_registrar(
        f"{sys.executable} -c \"import sys; open(sys.argv[1], 'w').write(sys.argv[2] + ' ' + sys.argv[3])\" {out} {{name}} {{path}}"
    )

    register("cand-1", "/runs/cand-1/out/model")

    assert out.read_text() == "cand-1 /runs/cand-1/out/model"
    with pytest.raises(Exception):  # a failing command is a failed registration
        cli.build_registrar(f"{sys.executable} -c 'import sys; sys.exit(1)'")("n", "p")


class _Launcher:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, command: list[str], *, workdir: Path, log: Path, timeout_seconds: float, env: Any = None):
        self.commands.append(command)
        out = workdir / "out"
        (out / "model").mkdir(parents=True)
        (out / "done.json").write_text(json.dumps({"steps": 10, "train_loss": None}))
        log.write_text("ok\n")
        return sys.modules["launchers"].JobResult("completed", 0, log, 1.0)


def _wav() -> bytes:
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(16_000)
        clip.writeframes(b"\x00\x00" * 16_000)
    return buffer.getvalue()


def test_the_trainer_drives_train_salm_and_registers_with_the_given_command(tmp_path: Path):
    registered: list[tuple[str, str]] = []
    launcher = _Launcher()
    client = SimpleNamespace(
        files=SimpleNamespace(download_file=lambda *, workspace, name, path: SimpleNamespace(read=_wav)),
        models=SimpleNamespace(
            list_models=lambda *, workspace: iter(
                [SimpleNamespace(name=n, model_providers=["default/vllm"]) for n, _ in registered]
            )
        ),
    )
    trainer = sys.modules["asr_trainer"].AsrTrainer(
        client, checkpoints={"nemotron": "/models/nemotron"}, launcher=launcher, scratch=tmp_path / "runs", python="py",
        train_script="train_salm.py", artifact="model", extra_args=["--toolkit", "/src/speech"],
        registrar=lambda name, path: registered.append((name, path)), steps=10,
    )  # fmt: skip
    examples = [sys.modules["run_loop"].Candidate(f"text {i}", "noisy", f"audio/{i}.wav") for i in range(3)]

    ref = trainer("default/nemotron", examples)

    name = ref.removeprefix("default/")
    command = launcher.commands[0]
    assert command[:2] == ["py", "train_salm.py"] and command[-2:] == ["--toolkit", "/src/speech"]
    assert command[command.index("--base") + 1] == "/models/nemotron"
    assert (tmp_path / "runs" / name / "train_salm.py").exists()
    assert registered == [(name, str((tmp_path / "runs" / name / "out" / "model").resolve()))]
    assert trainer.last_run.steps == 10 and trainer.last_run.train_loss is None


def test_a_training_script_of_your_own_is_copied_next_to_the_job_and_used(tmp_path: Path):
    mine = tmp_path / "scripts" / "my_trainer.py"
    mine.parent.mkdir()
    mine.write_text("# my script\n")
    launcher = _Launcher()
    client = SimpleNamespace(
        files=SimpleNamespace(download_file=lambda *, workspace, name, path: SimpleNamespace(read=_wav)),
        models=SimpleNamespace(list_models=lambda *, workspace: iter([])),
    )
    trainer = sys.modules["asr_trainer"].AsrTrainer(
        client, checkpoints={"nemotron": "/models/nemotron"}, launcher=launcher, scratch=tmp_path / "runs", python="py",
        train_script=str(mine), artifact="model", registrar=lambda name, path: None, steps=10, register_timeout=0.1,
    )  # fmt: skip

    with pytest.raises(sys.modules["asr_trainer"].TrainingError, match="did not link"):  # no provider in this fake
        trainer("default/nemotron", [sys.modules["run_loop"].Candidate("t", "c", "audio/1.wav")])

    command = launcher.commands[0]
    workdir = next((tmp_path / "runs").iterdir())
    assert command[:2] == ["py", "my_trainer.py"]  # the job runs it by its file name
    assert (workdir / "my_trainer.py").read_text() == "# my script\n"


def test_the_runner_passes_a_custom_training_script_for_either_family():
    base = ["--base-model", "default/m", "--base-checkpoint", "/c", "--test-dataset", "default/c#m.jsonl",
            "--audio-fileset", "default/c", "--generator-provider", "default/t", "--generator-model", "m", "--scratch", "s"]  # fmt: skip

    assert cli.family_options(cli.parse_args([*base, "--train-script", "/x/my.py"])) == {"train_script": "/x/my.py"}
    salm = cli.family_options(cli.parse_args([*base, "--model-family", "salm", "--salm-toolkit", "/t",
                                              "--register-command", "r", "--train-script", "/x/my.py"]))  # fmt: skip
    assert salm["train_script"] == "/x/my.py" and salm["artifact"] == "model"
