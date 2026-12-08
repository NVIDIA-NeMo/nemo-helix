# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The launchers: real subprocesses for the local one, shell stand-ins for ssh, rsync and Slurm for the cluster one."""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/asr_improvement_loop"


def _load(name: str) -> ModuleType:
    # No bytecode: a `__pycache__` beside the example would be uploaded with it.
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, EXAMPLE / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes_bytecode
    return module


launchers = _load("launchers")
PY = sys.executable


def _run_local(tmp_path: Path, code: str, *, timeout: float = 20.0, **kwargs):
    workdir = tmp_path / "job"
    workdir.mkdir(exist_ok=True)
    result = launchers.LocalLauncher(**kwargs).run(
        [PY, "-c", code], workdir=workdir, log=tmp_path / "job.log", timeout_seconds=timeout
    )
    return result, workdir


def test_a_command_that_exits_zero_completes_and_its_output_is_logged(tmp_path: Path):
    result, workdir = _run_local(tmp_path, "import os; print('cwd', os.getcwd())")

    assert (result.status, result.returncode, result.ok) == ("completed", 0, True)
    assert f"cwd {workdir}" in result.log.read_text()


def test_a_command_that_exits_nonzero_fails_with_its_code(tmp_path: Path):
    result, _ = _run_local(tmp_path, "import sys; print('boom'); sys.exit(3)")

    assert (result.status, result.returncode, result.ok) == ("failed", 3, False)
    assert "boom" in result.log.read_text()


def test_a_command_past_its_time_limit_is_stopped_with_its_children(tmp_path: Path):
    marker = tmp_path / "child_alive"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', \"import time, pathlib; time.sleep(30); pathlib.Path(r'{marker}').write_text('x')\"])\n"
        "time.sleep(30)\n"
    )
    started = time.monotonic()

    result, _ = _run_local(tmp_path, code, timeout=1.0)

    assert result.status == "timeout" and result.returncode is None
    assert time.monotonic() - started < 15
    time.sleep(0.5)
    assert not marker.exists()


def test_gpus_and_extra_environment_reach_the_command(tmp_path: Path):
    workdir = tmp_path / "job"
    workdir.mkdir()
    result = launchers.LocalLauncher(gpus="1").run(
        [PY, "-c", "import os; print(os.environ['CUDA_VISIBLE_DEVICES'], os.environ['EXTRA'])"],
        workdir=workdir,
        log=tmp_path / "env.log",
        timeout_seconds=20,
        env={"EXTRA": "yes"},
    )

    assert result.ok and "1 yes" in result.log.read_text()


def test_a_command_that_cannot_start_is_a_launcher_error(tmp_path: Path):
    workdir = tmp_path / "job"
    workdir.mkdir()

    with pytest.raises(launchers.LauncherError, match="cannot start"):
        launchers.LocalLauncher().run(["/no/such/program"], workdir=workdir, log=tmp_path / "x.log", timeout_seconds=5)


def test_the_sbatch_script_has_the_time_limit_options_environment_and_a_quoted_command():
    launcher = launchers.SlurmLauncher(
        host="login",
        remote_dir="/shared/jobs",
        sbatch_options=["--account=team", "--gres=gpu:1"],
        setup="source env.sh",
    )

    script = launcher.script(
        ["python", "train asr.py", "--text", "it's"],
        remote="/shared/jobs/run1",
        timeout_seconds=90 * 60 + 1,
        env={"HF_HOME": "/cache dir"},
    )

    lines = script.splitlines()
    assert lines[0] == "#!/usr/bin/env bash"
    assert "#SBATCH --time=1:31:00" in lines  # rounded up to whole minutes
    assert "#SBATCH --account=team" in lines and "#SBATCH --gres=gpu:1" in lines
    assert "#SBATCH --output=/shared/jobs/run1/slurm.log" in lines
    assert lines.index("source env.sh") < lines.index("export HF_HOME='/cache dir'")
    assert lines[-1] == "python 'train asr.py' --text 'it'\"'\"'s'"


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A fake login node: `ssh` runs the command locally, and sbatch/squeue/sacct/scancel are shell stand-ins."""
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    scripts = {
        "ssh": 'shift\nexec bash -c "$1"\n',
        "rsync": 'shift 2\nsrc="${@: -2:1}"\ndst="${@: -1}"\nsrc="${src#*:}"\ndst="${dst#*:}"\nmkdir -p "$dst"\ncp -a "$src". "$dst"\n',
        "sbatch": (
            f"id=$((100 + $(ls {state} | wc -l)))\n"
            f"echo RUNNING > {state}/$id\n"
            f'( bash "$2" > "$PWD/slurm.log" 2>&1; code=$?; '
            f"if [ $code -eq 0 ]; then echo COMPLETED:0 > {state}/$id; else echo FAILED:$code > {state}/$id; fi ) >/dev/null 2>&1 &\n"
            f"echo $id\n"
        ),
        "squeue": f'id="$3"\ngrep -q RUNNING {state}/$id 2>/dev/null && echo RUNNING\nexit 0\n',
        "sacct": f'id="$5"\ns=$(cat {state}/$id)\necho "${{s%%:*}}|${{s##*:}}:0"\n',
        "scancel": f'echo CANCELLED:0 > {state}/$1\npkill -f "bash job.sh" || true\n',
    }
    for name, body in scripts.items():
        path = bin_dir / name
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "remote"


def _slurm(cluster: Path, **kwargs):
    return launchers.SlurmLauncher(
        host="login", remote_dir=str(cluster), ssh=["ssh"], poll_seconds=0.1, grace_seconds=0, **kwargs
    )


def _workdir(tmp_path: Path) -> Path:
    workdir = tmp_path / "run1"
    workdir.mkdir()
    (workdir / "input.txt").write_text("hello")
    return workdir


def test_a_slurm_job_runs_remotely_and_its_results_and_log_come_back(tmp_path: Path, cluster: Path):
    workdir = _workdir(tmp_path)
    command = [
        PY,
        "-c",
        "import pathlib; pathlib.Path('out').mkdir(exist_ok=True); pathlib.Path('out/result.txt').write_text(pathlib.Path('input.txt').read_text() + ' world'); print('remote ran')",
    ]

    result = _slurm(cluster).run(command, workdir=workdir, log=tmp_path / "slurm.log", timeout_seconds=60)

    assert (result.status, result.returncode) == ("completed", 0)
    assert (workdir / "out" / "result.txt").read_text() == "hello world"
    assert "remote ran" in result.log.read_text()


def test_a_failing_slurm_job_is_reported_failed_with_its_exit_code(tmp_path: Path, cluster: Path):
    result = _slurm(cluster).run(
        [PY, "-c", "import sys; print('bad'); sys.exit(2)"],
        workdir=_workdir(tmp_path),
        log=tmp_path / "s.log",
        timeout_seconds=60,
    )

    assert (result.status, result.returncode) == ("failed", 2)
    assert "bad" in result.log.read_text()


def test_a_slurm_job_past_its_deadline_is_cancelled_and_reported_as_timeout(tmp_path: Path, cluster: Path):
    started = time.monotonic()

    result = _slurm(cluster, max_queue_seconds=0).run(
        [PY, "-c", "import time; time.sleep(60)"], workdir=_workdir(tmp_path), log=tmp_path / "t.log", timeout_seconds=1
    )

    assert result.status == "timeout" and result.returncode is None
    assert time.monotonic() - started < 20


def test_without_fetch_the_results_stay_on_the_cluster(tmp_path: Path, cluster: Path):
    workdir = _workdir(tmp_path)

    result = _slurm(cluster, fetch=False).run(
        [
            PY,
            "-c",
            "import pathlib; pathlib.Path('out').mkdir(exist_ok=True); pathlib.Path('out/big.bin').write_text('x')",
        ],
        workdir=workdir,
        log=tmp_path / "f.log",
        timeout_seconds=60,
    )

    assert result.ok
    assert not (workdir / "out").exists()
    assert (cluster / "run1" / "out" / "big.bin").exists()


def test_an_unreachable_cluster_is_a_launcher_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    launcher = launchers.SlurmLauncher(host="nowhere", remote_dir="/x", ssh=["/no/such/ssh"], poll_seconds=0.1)

    with pytest.raises(FileNotFoundError):
        launcher.run(["true"], workdir=_workdir(tmp_path), log=tmp_path / "u.log", timeout_seconds=5)


def test_a_command_prefix_runs_the_command_in_a_container_with_the_job_directory_filled_in():
    launcher = launchers.SlurmLauncher(
        host="login",
        remote_dir="/shared/jobs",
        command_prefix="srun --container-image=/shared/nemo.sqsh --container-workdir={remote}",
    )

    script = launcher.script(["python", "train.py", "--x", "a b"], remote="/shared/jobs/run1", timeout_seconds=60)

    assert script.splitlines()[-1] == (
        "srun --container-image=/shared/nemo.sqsh --container-workdir=/shared/jobs/run1 python train.py --x 'a b'"
    )


def test_without_a_prefix_the_command_runs_as_is():
    script = launchers.SlurmLauncher(host="h", remote_dir="/d").script(
        ["python", "t.py"], remote="/d/r", timeout_seconds=60
    )

    assert script.splitlines()[-1] == "python t.py"
