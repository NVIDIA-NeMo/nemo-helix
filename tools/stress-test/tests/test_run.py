# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest
from cluster import ClusterWriteError, JobView
from config import PodSize, Step, Sweep
from controller import _release_barrier, _wait, clean_jobs, clean_results, execute_steps, is_active, selected_steps
from helix import ContextError
from job_profile import ProfileFacts
from records import cohort_path, marker_path, read_json, record_path, write_json

PODS = {
    "exit": PodSize("100m", "256Mi", "500m", "512Mi"),
    "idle": PodSize("100m", "256Mi", "500m", "512Mi"),
    "hammer": PodSize("500m", "512Mi", "1", "1Gi"),
    "barrier": PodSize("100m", "256Mi", "500m", "512Mi"),
}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeCluster:
    def __init__(self) -> None:
        self.jobs_state: dict[str, str] = {}
        self.created: list[str] = []
        self.images: list[str | None] = []
        self.files: dict[str, bytes] = {}
        self.removed: list[str] = []
        self.refuse_after: int | None = None
        self.complete_on_sleep = False
        self.fail_writes = False
        self.end_status = "completed"
        self.delete_status: str | None = None
        self.ready_on_create = False
        self.exit_on_release = False
        self.result: bytes | None = b'{"record":"header","code_fetch_seconds":0.1}\n'

    def create_job(
        self,
        name: str,
        environment: dict[str, str],
        pod: PodSize,
        profile_name: str,
        provider: str = "cpu",
        image: str | None = None,
    ) -> bool:
        del pod, profile_name, provider
        self.images.append(image)
        if self.refuse_after is not None and len(self.created) >= self.refuse_after:
            self.created.append(name)
            return False
        self.created.append(name)
        self.jobs_state[name] = "pending" if self.complete_on_sleep else self.end_status
        if self.ready_on_create:
            self.jobs_state[name] = "active"
            step_id = environment["STRESS_BARRIER_SCOPE"]
            self.files[f"barrier/{step_id}/ready/{name}"] = b"ready\n"
        return True

    def jobs(self, prefix: str) -> list[JobView]:
        return [JobView(name, status) for name, status in sorted(self.jobs_state.items()) if name.startswith(prefix)]

    def cancel(self, name: str) -> None:
        if name in self.jobs_state and self.jobs_state[name] not in {"completed", "error", "cancelled"}:
            self.jobs_state[name] = "cancelled"

    def delete(self, name: str) -> None:
        if self.delete_status is not None and name in self.jobs_state:
            self.jobs_state[name] = self.delete_status
        else:
            self.jobs_state.pop(name, None)

    def read_result(self, name: str) -> bytes | None:
        return self.result

    def diagnose(self, name: str) -> dict[str, object]:
        return {"errors": [f"image pull failed for {name}"], "log_tail": ["Error: pull access denied"]}

    def read_file(self, path: str) -> bytes | None:
        return self.files.get(path)

    def write_file(self, path: str, data: bytes) -> None:
        if self.fail_writes:
            raise ClusterWriteError(path)
        self.files[path] = data
        if self.exit_on_release and path.endswith("/release"):
            signals = path.removesuffix("/release")
            for name, status in list(self.jobs_state.items()):
                self.files[f"{signals}/exit/{name}"] = b"barrier\n"
                if status == "active":
                    self.jobs_state[name] = "completed"

    def remove_prefix(self, prefix: str) -> None:
        self.removed.append(prefix)
        for path in list(self.files):
            if not prefix or path.startswith(prefix):
                del self.files[path]

    def sleep(self, seconds: float, clock: Clock) -> None:
        clock.sleep(seconds)
        if self.complete_on_sleep:
            for name, status in list(self.jobs_state.items()):
                if status == "pending":
                    self.jobs_state[name] = "completed"


def _sweep(*steps: Step) -> Sweep:
    return Sweep(run_key="stress", payload_bytes=8, pods=PODS, steps=steps)


def _exit(step_id: str, count: int) -> Step:
    return Step(step_id, "exit", count, None, None, None)


def _run(
    tmp_path: Path,
    sweep: Sweep,
    cluster: FakeCluster,
    only: str | None,
    budget: int = 100,
    image: str | None = None,
    force: bool = False,
    profile: ProfileFacts | None = None,
) -> int:
    clock = Clock()
    return execute_steps(
        sweep,
        tmp_path,
        selected_steps(sweep, tmp_path, only, force=force),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stress-stress",
        ttl_before=budget // 2,
        ttl_active=budget // 2,
        clock=clock,
        sleep=lambda seconds: cluster.sleep(seconds, clock),
        poll_seconds=2,
        image=image,
        profile=profile,
    )


def test_image_override_is_sent_with_the_job(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(step), cluster, None, image="local/nhx-tasks:dev") == 0
    assert cluster.images == ["local/nhx-tasks:dev"]


def test_force_reruns_a_finished_step(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    write_json(marker_path(tmp_path, step.id), dict(step.measurement()))
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(step), cluster, None, force=True) == 0
    assert cluster.created == ["stress-exit-01-1"]


def test_resume_skips_a_finished_step_and_runs_a_new_id(tmp_path: Path) -> None:
    first = _exit("exit-01", 1)
    second = _exit("exit-10", 1)
    write_json(marker_path(tmp_path, first.id), dict(first.measurement()))
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(first, second), cluster, None) == 0
    assert cluster.created == ["stress-exit-10-1"]


def test_changed_count_replaces_the_step(tmp_path: Path) -> None:
    step = _exit("exit-01", 2)
    stale = dict(step.measurement())
    stale["count"] = 1
    write_json(marker_path(tmp_path, step.id), stale)
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    assert cluster.created == ["stress-exit-01-1", "stress-exit-01-2"]


def test_missing_marker_runs_the_step(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    assert cluster.created == ["stress-exit-01-1"]
    assert marker_path(tmp_path, step.id).is_file()


def _run_on_two(run_dir: Path, step: Step, first: FakeCluster, second: FakeCluster) -> int:
    clock = Clock()
    return execute_steps(
        _sweep(step),
        run_dir,
        [(step, False)],
        first,
        profile_name="default",
        provider="cpu",
        fileset="stress-stress",
        ttl_before=2,
        ttl_active=2,
        clock=clock,
        sleep=clock.sleep,
        poll_seconds=1,
        clusters=[first, second],
        workspaces=["stress-stress-1", "stress-stress-2"],
    )


def test_rerun_keeps_jobs_from_longer_step_id(tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.jobs_state["stress-a-b-1"] = "completed"
    assert _run(tmp_path, _sweep(_exit("a", 1), _exit("a-b", 1)), cluster, "a") == 0
    assert cluster.jobs_state == {"stress-a-b-1": "completed"}
    assert cluster.created == ["stress-a-1"]


def test_changed_image_or_worker_selects_a_completed_step_again(tmp_path: Path) -> None:
    step = Step("files", "hammer", 1, 2, "files", 1.0)
    sweep = _sweep(step)
    inputs = {
        **step.measurement(),
        **PODS["hammer"].measurement(),
        "image": "original",
        "worker_digest": "abc",
        "payload_bytes": "8",
    }
    write_json(marker_path(tmp_path, step.id), inputs)
    assert not selected_steps(sweep, tmp_path, None, image="original", worker_digest="abc")
    assert selected_steps(sweep, tmp_path, None, image="updated", worker_digest="abc") == [(step, False)]
    assert selected_steps(sweep, tmp_path, None, image="original", worker_digest="xyz") == [(step, False)]
    write_json(marker_path(tmp_path, step.id), {**inputs, "cpu_request": "250m"})
    assert selected_steps(sweep, tmp_path, None, image="original", worker_digest="abc") == [(step, False)]


def test_completion_marker_matches_profile_and_files_payload(tmp_path: Path) -> None:
    step = Step("files", "hammer", 1, 2, "files", 1.0)
    sweep = _sweep(step)
    profile = ProfileFacts("default", "cpu", "docker", "image", 50, 50)
    assert _run(tmp_path, sweep, FakeCluster(), None, image="image", profile=profile) == 0
    assert not selected_steps(sweep, tmp_path, None, image="image", profile=profile)
    for changed in (
        replace(profile, backend="kubernetes_job"),
        replace(profile, name="other"),
        replace(profile, provider="gpu"),
    ):
        assert selected_steps(sweep, tmp_path, None, image="image", profile=changed) == [(step, False)]
    assert selected_steps(replace(sweep, payload_bytes=16), tmp_path, None, image="image", profile=profile) == [
        (step, False)
    ]


def test_wait_gives_jobs_from_another_clock_a_bounded_budget(tmp_path: Path) -> None:
    clock = Clock()
    step = _exit("exit", 1)
    name = "stress-exit-1"
    cluster = FakeCluster()
    cluster.jobs_state[name] = "active"
    write_json(record_path(tmp_path, step.id, name), {"submitted_at": 100000, "clock_id": "previous-clock"})

    def bounded_sleep(seconds: float) -> None:
        clock.sleep(seconds)
        assert clock.now <= 4

    assert not _wait(tmp_path, step, "stress-exit-", [name], clock, bounded_sleep, 1, 4, {"space": cluster})
    assert clock.now == 4


def test_resume_recovers_unrecorded_jobs_in_both_workspaces(tmp_path: Path) -> None:
    step = _exit("resume", 1)
    first, second = FakeCluster(), FakeCluster()
    first.jobs_state["stress-resume-1"] = "completed"
    second.jobs_state["stress-resume-2"] = "completed"
    assert _run_on_two(tmp_path, step, first, second) == 0
    assert not first.jobs_state and not second.jobs_state
    assert not first.created and not second.created
    record = read_json(record_path(tmp_path, step.id, "stress-resume-2"))
    assert record["workspace"] == "stress-stress-2"


def test_replacement_drains_previous_workspaces_before_submitting(tmp_path: Path) -> None:
    step = _exit("resize", 1)
    primary, first, second = FakeCluster(), FakeCluster(), FakeCluster()
    first.end_status = second.end_status = "active"
    assert _run_on_two(tmp_path, step, first, second) == 1

    def replace_step() -> int:
        clock = Clock()
        return execute_steps(
            _sweep(step),
            tmp_path,
            [(step, False)],
            primary,
            profile_name="default",
            provider="cpu",
            fileset="stress-stress",
            ttl_before=2,
            ttl_active=2,
            clock=clock,
            sleep=clock.sleep,
            poll_seconds=1,
            workspace_clusters={
                "stressr-stress": primary,
                "stress-stress-1": first,
                "stress-stress-2": second,
            },
        )

    assert replace_step() == 1
    assert not primary.created
    assert second.jobs_state == {"stress-resize-2": "active"}
    assert not marker_path(tmp_path, step.id).is_file()
    first.jobs_state["stress-resize-1"] = "completed"
    second.jobs_state["stress-resize-2"] = "completed"
    assert replace_step() == 0
    assert not first.jobs_state and not second.jobs_state
    assert primary.created == ["stress-resize-1"]


def test_resume_retries_completion_marker_without_new_jobs(tmp_path: Path) -> None:
    class RejectMarker(FakeCluster):
        reject_marker = True

        def write_file(self, path: str, data: bytes) -> None:
            if self.reject_marker and path.endswith("/complete.json"):
                raise ClusterWriteError(path)
            super().write_file(path, data)

    step = _exit("marker", 1)
    first, second = FakeCluster(), RejectMarker()
    first.delete_status = second.delete_status = "deletion_pending"
    assert _run_on_two(tmp_path, step, first, second) == 1
    assert not marker_path(tmp_path, step.id).exists()
    assert first.jobs_state == {"stress-marker-1": "deletion_pending"}
    assert second.jobs_state == {"stress-marker-2": "deletion_pending"}
    second.reject_marker = False
    assert _run_on_two(tmp_path, step, first, second) == 0
    assert marker_path(tmp_path, step.id).is_file()
    assert "steps/marker/complete.json" in second.files
    assert first.created == ["stress-marker-1"]
    assert second.created == ["stress-marker-2"]


def test_result_download_error_keeps_the_job_for_retry(tmp_path: Path) -> None:
    class UnavailableResult(FakeCluster):
        unavailable = True

        def read_result(self, name: str) -> bytes | None:
            if self.unavailable:
                raise ContextError("HTTP 503")
            return super().read_result(name)

    step = Step("hammer", "hammer", 1, 2, "files", 1.0)
    cluster = UnavailableResult()
    with pytest.raises(ContextError, match="503"):
        _run(tmp_path, _sweep(step), cluster, None)
    assert cluster.jobs_state == {"stress-hammer-1": "completed"}
    assert not marker_path(tmp_path, step.id).exists()
    cluster.unavailable = False
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    assert len(cluster.created) == 1
    assert read_json(record_path(tmp_path, step.id, "stress-hammer-1"))["download_succeeded"] is True


def test_clean_results_keeps_foreign_files_and_surfaces_local_removal_errors(tmp_path: Path) -> None:
    first, second = FakeCluster(), FakeCluster()
    first.files["steps/exit/complete.json"] = b"done"
    second.files["barrier/step/release"] = b"release"
    second.files["unrelated.txt"] = b"keep"
    run_dir = tmp_path / "run"
    run_dir.write_text("blocking file")
    with pytest.raises(NotADirectoryError):
        clean_results([first, second], run_dir, tmp_path / "output")
    assert not first.files
    assert second.files == {"unrelated.txt": b"keep"}
    assert run_dir.read_text() == "blocking file"


def test_failed_record_replacement_preserves_previous_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "record.json"
    write_json(path, {"state": "before"})

    def deny_replace(_path: Path, _target: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("records.replace", deny_replace)
    with pytest.raises(OSError, match="replace failed"):
        write_json(path, {"state": "after"})
    assert read_json(path) == {"state": "before"}
    assert list(tmp_path.iterdir()) == [path]


def test_finalize_failure_does_not_submit_the_next_step(tmp_path: Path) -> None:
    first = _exit("exit-01", 1)
    second = _exit("exit-10", 1)
    cluster = FakeCluster()
    cluster.complete_on_sleep = False
    cluster.jobs_state["stress-exit-01-1"] = "pending"
    code = _run(tmp_path, _sweep(first, second), cluster, None, budget=4)
    assert code == 1
    assert cluster.created == []
    assert not marker_path(tmp_path, first.id).is_file()


def test_leftover_jobs_are_deleted_before_another_submit(tmp_path: Path) -> None:
    first = _exit("exit-01", 1)
    second = _exit("exit-10", 1)
    cluster = FakeCluster()
    cluster.complete_on_sleep = True
    cluster.jobs_state["stress-exit-01-1"] = "pending"
    assert _run(tmp_path, _sweep(first, second), cluster, None, budget=20) == 0
    assert "stress-exit-01-1" not in cluster.created
    assert cluster.created == ["stress-exit-10-1"]
    assert "stress-exit-01-1" not in cluster.jobs_state


def test_job_still_draining_after_delete_does_not_block_the_marker(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    cluster.delete_status = "deletion_pending"
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    assert marker_path(tmp_path, step.id).is_file()
    assert cluster.jobs_state == {"stress-exit-01-1": "deletion_pending"}


def test_force_rerun_does_not_submit_while_the_previous_job_is_draining(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    cluster.delete_status = "deletion_pending"
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    cluster.refuse_after = 1
    assert _run(tmp_path, _sweep(step), cluster, None, force=True) == 1
    assert marker_path(tmp_path, step.id).is_file()
    assert cluster.created == ["stress-exit-01-1"]


@pytest.mark.parametrize(
    ("status", "status_history"),
    [
        ("deletion_pending", []),
        ("future_deletion_status", ["completed"]),
    ],
)
def test_unconfirmed_or_unknown_deletion_status_blocks_the_marker(
    tmp_path: Path, status: str, status_history: list[str]
) -> None:
    step = _exit("exit-01", 1)
    name = "stress-exit-01-1"
    cluster = FakeCluster()
    cluster.jobs_state[name] = status
    write_json(
        record_path(tmp_path, step.id, name),
        {"job_name": name, "submit": "accepted", "status_history": status_history, "terminal": True},
    )
    assert _run(tmp_path, _sweep(step), cluster, None, budget=10) == 1
    assert not marker_path(tmp_path, step.id).is_file()


def test_unfinalized_draining_job_blocks_the_marker(tmp_path: Path) -> None:
    step = _exit("exit-01", 1)
    name = "stress-exit-01-1"
    cluster = FakeCluster()
    cluster.jobs_state[name] = "deletion_pending"
    write_json(
        record_path(tmp_path, step.id, name),
        {"job_name": name, "submit": "accepted", "status_history": ["completed"], "terminal": False},
    )
    assert _run(tmp_path, _sweep(step), cluster, None, budget=10) == 1
    assert not marker_path(tmp_path, step.id).is_file()


def test_unrecorded_draining_job_blocks_the_marker(tmp_path: Path) -> None:
    class Stray(FakeCluster):
        def create_job(
            self,
            name: str,
            environment: dict[str, str],
            pod: PodSize,
            profile_name: str,
            provider: str = "cpu",
            image: str | None = None,
        ) -> bool:
            ok = super().create_job(name, environment, pod, profile_name, provider, image)
            self.jobs_state["stress-exit-01-2"] = "deletion_pending"
            return ok

    step = _exit("exit-01", 1)
    cluster = Stray()
    cluster.delete_status = "deletion_pending"
    assert _run(tmp_path, _sweep(step), cluster, None) == 1
    assert not marker_path(tmp_path, step.id).is_file()


def test_clean_jobs_treats_a_job_that_is_deleting_as_removed() -> None:
    cluster = FakeCluster()
    cluster.delete_status = "deletion_pending"
    cluster.jobs_state.update({"stress-exit-01-1": "completed", "stress-exit-01-2": "error"})
    clock = Clock()
    assert clean_jobs(cluster, "stress-", clock=clock, sleep=lambda seconds: cluster.sleep(seconds, clock), budget=10)
    assert set(cluster.jobs_state.values()) == {"deletion_pending"}


@pytest.mark.parametrize(
    ("status", "active"),
    [("active", True), ("queued", True), ("completed", False), ("deletion_pending", False)],
)
def test_only_running_jobs_count_as_active(status: str, active: bool) -> None:
    assert is_active(JobView("stress-exit-01-1", status)) is active


def test_replacing_one_step_does_not_duplicate_another(tmp_path: Path) -> None:
    first = _exit("exit-01", 1)
    second = _exit("exit-10", 1)
    write_json(marker_path(tmp_path, first.id), dict(first.measurement()))
    write_json(marker_path(tmp_path, second.id), dict(second.measurement()))
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(first, second), cluster, "exit-01") == 0
    assert cluster.created == ["stress-exit-01-1"]


def test_refused_create_finalizes_accepted_jobs_and_stops(tmp_path: Path) -> None:
    step = _exit("exit-01", 2)
    cluster = FakeCluster()
    cluster.refuse_after = 1
    assert _run(tmp_path, _sweep(step), cluster, None) == 1
    assert cluster.created == ["stress-exit-01-1", "stress-exit-01-2"]
    assert "stress-exit-01-1" not in cluster.jobs_state
    assert not marker_path(tmp_path, step.id).is_file()


def test_failed_job_logs_an_error_and_keeps_the_log_tail_for_debug(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    cluster.end_status = "error"
    cluster.result = None
    with caplog.at_level(logging.DEBUG, logger="stress"):
        assert _run(tmp_path, _sweep(step), cluster, None) == 0
    info = [record.message for record in caplog.records if record.levelno == logging.INFO]
    errors = [record.message for record in caplog.records if record.levelno >= logging.ERROR]
    debug = [record.message for record in caplog.records if record.levelno == logging.DEBUG]
    assert info == [
        "running 1 step(s): exit-01",
        "preparing step 1/1 exit-01 exit count=1",
        "submitting 1 job(s) for exit-01 on cpu/default",
        "started stress-exit-01-1",
        "waiting for 1 job(s) in exit-01",
        "step exit-01: 1 submitted, 1 error, 0 with results; marker written",
    ]
    assert errors == ["error stress-exit-01-1: image pull failed for stress-exit-01-1"]
    assert "stress-exit-01-1: Error: pull access denied" in debug
    record = read_json(record_path(tmp_path, step.id, "stress-exit-01-1"))
    assert record["platform_errors"] == ["image pull failed for stress-exit-01-1"]


def test_completed_exit_does_not_require_a_result(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    step = _exit("exit-01", 1)
    cluster = FakeCluster()
    cluster.result = None
    with caplog.at_level(logging.INFO, logger="stress"):
        assert _run(tmp_path, _sweep(step), cluster, None) == 0
    messages = [record.message for record in caplog.records if record.levelno >= logging.INFO]
    assert messages == [
        "running 1 step(s): exit-01",
        "preparing step 1/1 exit-01 exit count=1",
        "submitting 1 job(s) for exit-01 on cpu/default",
        "started stress-exit-01-1",
        "waiting for 1 job(s) in exit-01",
        "stopped stress-exit-01-1",
        "step exit-01: 1 submitted, 1 completed, 0 with results; marker written",
    ]
    saved = read_json(record_path(tmp_path, step.id, "stress-exit-01-1"))
    assert saved["finished_at"] == 0


def test_finish_time_is_when_the_wait_saw_the_job_end_not_when_cleanup_reached_it(tmp_path: Path) -> None:
    clock = Clock()

    class SlowDeleteCluster(FakeCluster):
        def delete(self, name: str) -> None:
            clock.sleep(44)
            super().delete(name)

    step = _exit("exit-01", 3)
    cluster = SlowDeleteCluster()
    cluster.complete_on_sleep = True
    code = execute_steps(
        _sweep(step),
        tmp_path,
        selected_steps(_sweep(step), tmp_path, None),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stress-stress",
        ttl_before=50,
        ttl_active=50,
        clock=clock,
        sleep=lambda seconds: cluster.sleep(seconds, clock),
        poll_seconds=2,
        image=None,
    )
    assert code == 0
    finished = [
        read_json(record_path(tmp_path, step.id, f"stress-exit-01-{index}"))["finished_at"] for index in (1, 2, 3)
    ]
    assert finished == [2.0, 2.0, 2.0]


def test_completed_job_logs_started_and_stopped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    step = _exit("exit-01", 1)
    with caplog.at_level(logging.INFO, logger="stress"):
        assert _run(tmp_path, _sweep(step), FakeCluster(), None) == 0
    assert [record.message for record in caplog.records] == [
        "running 1 step(s): exit-01",
        "preparing step 1/1 exit-01 exit count=1",
        "submitting 1 job(s) for exit-01 on cpu/default",
        "started stress-exit-01-1",
        "waiting for 1 job(s) in exit-01",
        "stopped stress-exit-01-1",
        "step exit-01: 1 submitted, 1 completed, 0 with results; marker written",
    ]


def test_sweep_logs_the_next_step_before_its_jobs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    first = _exit("exit-01", 1)
    second = _exit("exit-10", 2)
    with caplog.at_level(logging.INFO, logger="stress"):
        assert _run(tmp_path, _sweep(first, second), FakeCluster(), None) == 0
    messages = [record.message for record in caplog.records if record.levelno == logging.INFO]
    assert messages[0] == "running 2 step(s): exit-01, exit-10"
    prepare_second = messages.index("preparing step 2/2 exit-10 exit count=2")
    assert messages.index("step exit-01: 1 submitted, 1 completed, 0 with results; marker written") < prepare_second
    assert messages[prepare_second + 1] == "submitting 2 job(s) for exit-10 on cpu/default"
    assert "waiting for 2 job(s) in exit-10" in messages


def test_barrier_splits_jobs_and_records_a_barrier_exit(tmp_path: Path) -> None:
    step = Step("barrier-10", "barrier", 2, None, None, None, timeout_seconds=30)
    sweep = Sweep("stress", 8, PODS, (step,))
    first = FakeCluster()
    second = FakeCluster()
    first.ready_on_create = second.ready_on_create = True
    first.exit_on_release = second.exit_on_release = True
    clock = Clock()
    code = execute_steps(
        sweep,
        tmp_path,
        [(step, True)],
        first,
        profile_name="default",
        provider="cpu",
        fileset="stress-stress",
        ttl_before=30,
        ttl_active=30,
        clock=clock,
        sleep=lambda seconds: clock.sleep(seconds),
        poll_seconds=1,
        clusters=[first, second],
        workspaces=["stress-stress-1", "stress-stress-2"],
    )
    assert code == 0
    assert first.created == ["stress-barrier-10-1", "stress-barrier-10-3"]
    assert second.created == ["stress-barrier-10-2", "stress-barrier-10-4"]
    cohort = read_json(tmp_path / "steps" / "barrier-10" / "cohort.json")
    by_workspace = cohort["by_workspace"]
    assert isinstance(by_workspace, dict)
    first_workspace = by_workspace["stress-stress-1"]
    second_workspace = by_workspace["stress-stress-2"]
    assert isinstance(first_workspace, dict)
    assert isinstance(second_workspace, dict)
    assert cohort["released"] is True
    assert cohort["barrier"] == 4
    assert cohort["timeout"] == 0
    assert cohort["peak_active"] == 4
    assert first_workspace["accepted"] == 2
    assert second_workspace["barrier"] == 2
    saved = read_json(record_path(tmp_path, step.id, "stress-barrier-10-1"))
    assert saved["exit_reason"] == "barrier"
    assert saved["workspace"] == "stress-stress-1"


def test_partial_barrier_release_cancels_waiters_and_replaces_the_attempt(tmp_path: Path) -> None:
    class RejectRelease(FakeCluster):
        reject_release = True

        def write_file(self, path: str, data: bytes) -> None:
            if self.reject_release and path.endswith("/release"):
                raise ClusterWriteError(path)
            super().write_file(path, data)

    step = Step("gate", "barrier", 1, None, None, None, timeout_seconds=10)
    first, second = FakeCluster(), RejectRelease()
    first.ready_on_create = second.ready_on_create = True
    first.exit_on_release = second.exit_on_release = True
    assert _run_on_two(tmp_path, step, first, second) == 1
    old_release = next(path for path in first.files if path.endswith("/release"))
    assert second.jobs_state == {"stress-gate-2": "cancelled"}
    assert not marker_path(tmp_path, step.id).exists()
    second.reject_release = False
    assert _run_on_two(tmp_path, step, first, second) == 0
    assert old_release not in first.files and old_release not in second.files
    assert read_json(cohort_path(tmp_path, step.id))["barrier"] == 2


@pytest.mark.parametrize("clock_changed", [False, True])
def test_barrier_recovers_after_delete_without_an_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock_changed: bool
) -> None:
    class InterruptedDelete(FakeCluster):
        def delete(self, name: str) -> None:
            super().delete(name)
            raise OSError("controller stopped after deleting the job")

    step = Step("gate", "barrier", 1, None, None, None, timeout_seconds=10)
    sweep = _sweep(step)
    cluster = InterruptedDelete()
    cluster.ready_on_create = cluster.exit_on_release = True
    with pytest.raises(OSError, match="after deleting"):
        _run(tmp_path, sweep, cluster, None)
    record = record_path(tmp_path, step.id, "stress-gate-1")
    assert read_json(record)["deletion_pending"] is True
    assert not cluster.jobs_state
    if clock_changed:
        monkeypatch.setattr("controller._CLOCK_ID", "new-clock")
    assert _run(tmp_path, sweep, cluster, None) == 0
    saved = read_json(record)
    assert "deletion_pending" not in saved
    assert "deleted_at" not in saved
    assert saved["delete_observed_at"] == 0
    cohort = read_json(cohort_path(tmp_path, step.id))
    assert cohort["finalized_time_inferred"] is True
    assert cohort["release_to_finalized_seconds"] == (None if clock_changed else 0)


def test_barrier_resume_keeps_legacy_counts_without_calculating_duration(tmp_path: Path) -> None:
    step = Step("gate", "barrier", 1, None, None, None, timeout_seconds=10)
    name = "stress-gate-1"
    write_json(
        record_path(tmp_path, step.id, name),
        {
            "job_name": name,
            "workspace": "stress-stress",
            "submit": "accepted",
            "terminal": True,
            "exit_reason": "barrier",
            "deleted_at": 5,
        },
    )
    write_json(
        record_path(tmp_path, step.id, name).parent / "barrier-release.json",
        {"released": True, "released_at": 1},
    )
    cluster = FakeCluster()
    assert _run(tmp_path, _sweep(step), cluster, None) == 0
    assert not cluster.created
    cohort = read_json(cohort_path(tmp_path, step.id))
    assert cohort["barrier"] == 1
    assert cohort["release_to_finalized_seconds"] is None


def test_barrier_poll_keeps_the_first_terminal_timestamp_and_rejects_late_readiness(tmp_path: Path) -> None:
    step = Step("gate", "barrier", 1, None, None, None, timeout_seconds=5)
    cluster = FakeCluster()
    name = "stress-gate-1"
    cluster.jobs_state[name] = "error"
    clock = Clock()

    def wake_up(seconds: float) -> None:
        clock.sleep(seconds)
        cluster.files[f"barrier/gate/ready/{name}"] = b"ready"

    release = _release_barrier(
        tmp_path,
        step,
        "gate",
        [(name, "workspace")],
        {"workspace": cluster},
        prefix="stress-gate-",
        started=0,
        clock=clock,
        sleep=wake_up,
        poll_seconds=5,
    )
    assert release["released"] is False
    assert "barrier/gate/release" not in cluster.files
    assert read_json(record_path(tmp_path, step.id, name))["terminal_seen_at"] == 0


def test_barrier_caches_ready_signals_and_never_releases_after_a_terminal_job(tmp_path: Path) -> None:
    class ReadCounter(FakeCluster):
        reads: list[str]

        def __init__(self) -> None:
            super().__init__()
            self.reads = []

        def read_file(self, path: str) -> bytes | None:
            self.reads.append(path)
            return super().read_file(path)

    step = Step("gate", "barrier", 2, None, None, None, timeout_seconds=5)
    cluster = ReadCounter()
    first, second = "stress-gate-1", "stress-gate-2"
    first_path, second_path = (f"barrier/gate/ready/{name}" for name in (first, second))
    cluster.jobs_state.update({first: "error", second: "active"})
    cluster.files[first_path] = b"ready"
    clock = Clock()

    def next_poll(seconds: float) -> None:
        clock.sleep(seconds)
        cluster.jobs_state.pop(first, None)
        cluster.files[second_path] = b"ready"

    release = _release_barrier(
        tmp_path,
        step,
        "gate",
        [(first, "space"), (second, "space")],
        {"space": cluster},
        prefix="stress-gate-",
        started=0,
        clock=clock,
        sleep=next_poll,
        poll_seconds=1,
    )
    assert release["ready_count"] == 2
    assert release["released"] is False
    assert cluster.reads.count(first_path) == 1
    assert cluster.reads.count(second_path) == 2


def test_barrier_refusal_cancels_accepted_jobs_before_draining(tmp_path: Path) -> None:
    step = Step("gate", "barrier", 2, None, None, None, timeout_seconds=10)
    cluster = FakeCluster()
    cluster.ready_on_create = True
    cluster.refuse_after = 1
    assert _run(tmp_path, _sweep(step), cluster, None, budget=4) == 1
    assert not cluster.jobs_state
    assert read_json(record_path(tmp_path, step.id, "stress-gate-1"))["status_history"] == ["cancelled"]


def test_terminal_time_uses_each_workspaces_listing_time(tmp_path: Path) -> None:
    clock = Clock()

    class SlowListing(FakeCluster):
        def jobs(self, prefix: str) -> list[JobView]:
            clock.sleep(5)
            return super().jobs(prefix)

    step = _exit("exit", 1)
    first, second = FakeCluster(), SlowListing()
    first.jobs_state["stress-exit-1"] = "completed"
    second.jobs_state["stress-exit-2"] = "completed"
    assert _wait(
        tmp_path,
        step,
        "stress-exit-",
        ["stress-exit-1", "stress-exit-2"],
        clock,
        clock.sleep,
        1,
        10,
        {"first": first, "second": second},
    )
    assert read_json(record_path(tmp_path, step.id, "stress-exit-1"))["terminal_seen_at"] == 0
    assert read_json(record_path(tmp_path, step.id, "stress-exit-2"))["terminal_seen_at"] == 5


@pytest.mark.parametrize("ready_at", [4, 9, 10])
def test_active_barrier_has_to_finish_release_upload_before_deadline(tmp_path: Path, ready_at: int) -> None:
    clock = Clock()

    class SlowRelease(FakeCluster):
        def write_file(self, path: str, data: bytes) -> None:
            clock.sleep(3)
            super().write_file(path, data)

    step = Step("gate", "barrier", 1, None, None, None, timeout_seconds=10)
    cluster = SlowRelease()
    name = "stress-gate-1"
    cluster.jobs_state[name] = "active"
    cluster.files[f"barrier/gate/ready/{name}"] = b"ready"
    clock.sleep(ready_at)

    def release() -> dict[str, object]:
        return _release_barrier(
            tmp_path,
            step,
            "gate",
            [(name, "space")],
            {"space": cluster},
            prefix="stress-gate-",
            started=0,
            clock=clock,
            sleep=clock.sleep,
            poll_seconds=1,
        )

    if ready_at == 4:
        result = release()
        assert result["released"] is True
        assert result["ready_seconds"] == 4
        assert clock.now == 7
    elif ready_at == 9:
        with pytest.raises(ClusterWriteError, match="upload finished after the deadline"):
            release()
    else:
        assert release()["released"] is False
        assert "barrier/gate/release" not in cluster.files


def _fake_api_job(name: str, status: str, run_key: str) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        name=name,
        source="stress-test",
        status=SimpleNamespace(value=status),
        platform_spec=SimpleNamespace(
            steps=[SimpleNamespace(environment=[SimpleNamespace(name="STRESS_RUN_KEY", value=run_key)])]
        ),
    )


def test_helix_jobs_retries_when_page_one_shrinks_before_page_two() -> None:
    from types import SimpleNamespace

    from helix import HelixCluster

    class _ShrinkingJobsClient:
        def __init__(self) -> None:
            self.calls = 0

        def list_jobs(self, *, workspace: str, query_params: dict[str, object]) -> object:
            self.calls += 1
            if self.calls == 1:
                pages = [
                    SimpleNamespace(
                        items=[_fake_api_job("stress-exit-01-2", "deletion_pending", "run-1")],
                        metadata={"total_results": 2},
                    ),
                    SimpleNamespace(items=[], metadata={"total_results": 1}),
                ]
            else:
                pages = [
                    SimpleNamespace(
                        items=[_fake_api_job("stress-exit-01-1", "running", "run-1")],
                        metadata={"total_results": 1},
                    ),
                ]
            return SimpleNamespace(pages=lambda: iter(pages))

    cluster = object.__new__(HelixCluster)
    cluster.workspace = "space"
    cluster.run_key = "run-1"
    cluster._jobs = _ShrinkingJobsClient()  # ty: ignore[invalid-assignment]

    listed = cluster.jobs("stress-")
    assert listed == [JobView(name="stress-exit-01-1", status="running")]
    assert cluster._jobs.calls == 2  # type: ignore[attr-defined]


def test_helix_jobs_raises_when_listing_keeps_shrinking() -> None:
    from types import SimpleNamespace

    from helix import ContextError, HelixCluster

    class _AlwaysShrinkingJobsClient:
        def list_jobs(self, *, workspace: str, query_params: dict[str, object]) -> object:
            pages = [
                SimpleNamespace(
                    items=[_fake_api_job("stress-exit-01-2", "deletion_pending", "run-1")],
                    metadata={"total_results": 2},
                ),
                SimpleNamespace(items=[], metadata={"total_results": 1}),
            ]
            return SimpleNamespace(pages=lambda: iter(pages))

    cluster = object.__new__(HelixCluster)
    cluster.workspace = "space"
    cluster.run_key = "run-1"
    cluster._jobs = _AlwaysShrinkingJobsClient()  # ty: ignore[invalid-assignment]

    with pytest.raises(ContextError, match="shrank during pagination"):
        cluster.jobs("stress-")
