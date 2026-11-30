# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one-command runner: options, the launcher it builds, and how it reports a stopped loop."""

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
cli = _load("run")

REQUIRED = [
    "--base-model", "default/parakeet-tdt", "--base-checkpoint", "nvidia/parakeet-tdt-0.6b-v2",
    "--test-dataset", "default/clips#manifest.jsonl", "--audio-fileset", "default/clips",
    "--generator-provider", "default/text", "--generator-model", "some/model", "--scratch", "scratch",
]  # fmt: skip


def test_the_required_options_give_a_local_run_with_the_documented_defaults():
    args = cli.parse_args(REQUIRED)

    assert args.launcher == "local" and args.steps == 200 and args.max_iterations == 3
    assert args.tts_provider == "speech" and args.tts_model == "magpie"
    assert isinstance(cli.build_launcher(args), cli.LocalLauncher)


@pytest.mark.parametrize("missing", ["--base-model", "--base-checkpoint", "--test-dataset", "--scratch"])
def test_a_missing_required_option_is_refused(missing: str, capsys: pytest.CaptureFixture[str]):
    index = REQUIRED.index(missing)
    argv = REQUIRED[:index] + REQUIRED[index + 2 :]

    with pytest.raises(SystemExit):
        cli.parse_args(argv)

    assert missing in capsys.readouterr().err


def test_slurm_needs_a_host_and_a_directory(capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit):
        cli.parse_args([*REQUIRED, "--launcher", "slurm"])

    assert "--slurm-host and --slurm-dir" in capsys.readouterr().err


def test_a_slurm_launcher_is_built_from_the_options():
    args = cli.parse_args(
        [*REQUIRED, "--launcher", "slurm", "--slurm-host", "login", "--slurm-dir", "/shared/x",
         "--sbatch-option", "account=team", "--sbatch-option=--gres=gpu:1", "--ssh", "ssh -J jump", "--no-fetch"]
    )  # fmt: skip

    launcher = cli.build_launcher(args)

    assert isinstance(launcher, cli.SlurmLauncher)
    assert launcher._ssh == ["ssh", "-J", "jump"] and launcher._options == ["--account=team", "--gres=gpu:1"]
    assert launcher._fetch is False and launcher._remote_dir == "/shared/x"
    assert launcher._prefix == ""
    with_prefix = cli.build_launcher(
        cli.parse_args(
            [
                *REQUIRED,
                "--launcher",
                "slurm",
                "--slurm-host",
                "h",
                "--slurm-dir",
                "/d",
                "--slurm-prefix",
                "srun --x={remote}",
            ]
        )
    )
    assert with_prefix._prefix == "srun --x={remote}"


def test_descriptions_and_training_environment_are_parsed_and_checked():
    assert cli.parse_descriptions(["a=meetings, casual", "b = formal speech "]) == {
        "a": "meetings, casual",
        "b": "formal speech",
    }
    assert cli.parse_env(["HF_HOME=/data/hf"]) == {"HF_HOME": "/data/hf"}
    for bad in ("no-equals", "=value", "key="):
        with pytest.raises(SystemExit, match="expects"):
            cli.parse_env([bad])


def test_the_platform_is_assembled_from_the_options(tmp_path: Path):
    args = cli.parse_args(
        [*REQUIRED, "--describe", "noisy=a noisy room", "--train-env", "HF_HOME=/h", "--speakers", "1", "2"]
    )
    args.scratch = tmp_path

    platform = cli.build_platform(args, client="client")

    assert platform._descriptions == {"noisy": "a noisy room"}
    assert platform._cache_dir == tmp_path / "generated"
    assert platform._synthesizer._speakers == [1, 2]
    assert platform._trainer._env == {"HF_HOME": "/h"}
    assert platform._trainer._checkpoints == {"parakeet-tdt": "nvidia/parakeet-tdt-0.6b-v2"}


def _fake_nemo_client(monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType("nemo_helix_plugin.client.client")
    module.NemoClient = SimpleNamespace(from_config=lambda: "client")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "nemo_helix_plugin.client.client", module)


def test_a_finished_loop_writes_a_report_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _fake_nemo_client(monkeypatch)
    report = cli.run_loop.__globals__["IterationReport"](
        iteration=1, status="kept", champion="default/a", champion_rate=6.0, weak_conditions=["x"],
        challenger="default/a-ft-1", challenger_rate=5.5, keep=True, reason="improved",
    )  # fmt: skip
    monkeypatch.setattr(cli, "build_platform", lambda args, client: "platform")
    monkeypatch.setattr(cli, "run_loop", lambda platform, champion, config, protected: [report])

    code = cli.main([*REQUIRED[:-2], "--scratch", str(tmp_path)])

    assert code == 0
    written = json.loads((tmp_path / "report.json").read_text())
    assert written["iterations"][0]["status"] == "kept" and written["iterations"][0]["challenger_rate"] == 5.5
    assert "iteration 1: kept" in capsys.readouterr().out


@pytest.mark.parametrize("error", ["LoopError", "TrainingError", "SynthesisError"])
def test_a_stopped_loop_exits_nonzero_and_says_a_rerun_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture, error: str
):
    _fake_nemo_client(monkeypatch)
    exc = {"LoopError": cli.LoopError, "TrainingError": cli.TrainingError, "SynthesisError": cli.SynthesisError}[error]

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise exc("something broke")

    monkeypatch.setattr(cli, "build_platform", lambda args, client: "platform")
    monkeypatch.setattr(cli, "run_loop", boom)

    with caplog.at_level("ERROR"):
        code = cli.main([*REQUIRED[:-2], "--scratch", str(tmp_path)])

    assert code == 1
    assert "something broke" in caplog.text and "running the same command again resumes" in caplog.text
    assert not (tmp_path / "report.json").exists()


def test_extra_protected_transcripts_are_read_from_a_fileset_jsonl():
    class Files:
        def download_file(self, *, workspace: str, name: str, path: str) -> Any:
            assert (workspace, name, path) == ("team", "clips", "dir/test.jsonl")
            rows = [{"text": "first reference"}, {"audio": "no text"}, {"text": "second reference"}]
            return SimpleNamespace(read=lambda: "".join(json.dumps(row) + "\n" for row in rows).encode())

    texts = cli.load_texts(SimpleNamespace(files=Files()), "team/clips#dir/test.jsonl")

    assert texts == ["first reference", "second reference"]
    with pytest.raises(SystemExit, match="FILESET#PATH"):
        cli.load_texts(SimpleNamespace(files=Files()), "team/clips")


def test_the_gate_protects_the_evaluation_transcripts_and_the_extra_ones():
    run_loop = sys.modules["run_loop"]
    platform = SimpleNamespace(
        evaluate=lambda model: [
            {"item": {"condition": "noisy", "text": "alpha beta gamma delta epsilon"},
             "metrics": {"asr": [{"name": "errors", "value": 40.0}, {"name": "units", "value": 100.0}]}}
        ],
        generate=lambda conditions, per_condition, *, champion: [
            run_loop.Candidate("alpha beta gamma delta epsilon zeta", "noisy"),
            run_loop.Candidate("one two three four five six", "noisy"),
            run_loop.Candidate("fresh words nobody protects here", "noisy"),
        ],
        synthesize=lambda candidates: [run_loop.Candidate(c.text, c.condition, "a.wav") for c in candidates],
        train=lambda base, examples: "model-v2",
    )  # fmt: skip

    reports = run_loop.run_loop(
        platform, "v1", run_loop.LoopConfig(min_units=50, max_iterations=1), ["one two three four five six"]
    )

    assert reports[0].generated == 3 and reports[0].dropped_by_gate == 2 and reports[0].kept_after_gate == 1


def test_the_bootstrap_guard_is_off_by_default_and_validated_when_given(capsys: pytest.CaptureFixture[str]):
    assert cli.build_loop_config(cli.parse_args(REQUIRED)).confidence is None
    assert cli.build_loop_config(cli.parse_args([*REQUIRED, "--bootstrap-confidence", "0.95"])).confidence == 0.95
    with pytest.raises(SystemExit):
        cli.parse_args([*REQUIRED, "--bootstrap-confidence", "1.5"])

    assert "--bootstrap-confidence must be between 0 and 1" in capsys.readouterr().err


def test_inference_parameters_are_parsed_as_json_with_a_string_fallback():
    params = cli.parse_inference_params(
        ["max_tokens=256", 'extra_body={"chat_template_kwargs": {"enable_thinking": false}}', "stop=END"]
    )

    assert params == {
        "max_tokens": 256,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        "stop": "END",
    }
    with pytest.raises(SystemExit, match="expects KEY=JSON"):
        cli.parse_inference_params(["nokey"])
    args = cli.parse_args([*REQUIRED, "--audio-first", "--inference-param", "max_tokens=64"])
    platform = cli.build_platform(args, client="client")
    assert platform._audio_first and platform._inference_params == {"temperature": 0, "max_tokens": 64}
