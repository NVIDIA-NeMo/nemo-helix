# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pytest>=9.0.3,<10",
# ]
# ///

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the nightly taskset-runs e2e report.

Checks that red runs open or update the tracking issue with the failure stage and taskset run IDs, then
redispatch the same commit once. Classification runs label the issue ``flaky`` or ``regression`` without
closing it or dispatching again. Green runs close an open issue unless a step used more than half its cap.

Also checks artifact loading, missing-evidence fallbacks, the exit code for red reports, and ``gh api`` error
messages. Uses a fake GitHub client and an injected subprocess runner; no real issues or workflows are changed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "nightly_taskset_runs_report.py"
_spec = importlib.util.spec_from_file_location("nightly_taskset_runs_report", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
report_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = report_module  # its dataclass looks itself up there
_spec.loader.exec_module(report_module)

SHA = "a" * 40
REPO = "NVIDIA-NeMo/nemo-helix"
BUILD_JOBS = {
    "build-api-images": {"result": "success"},
    "build-task-images": {"result": "success"},
    "build-tooling-images": {"result": "success"},
}
GREEN = {**BUILD_JOBS, "kind-taskset-runs-e2e": {"result": "success"}}
RED_TEST = {**BUILD_JOBS, "kind-taskset-runs-e2e": {"result": "failure"}}
RED_BUILD = {
    **BUILD_JOBS,
    "build-tooling-images": {"result": "failure"},
    "kind-taskset-runs-e2e": {"result": "skipped"},
}
JUNIT_DISPATCH = '<testcase><failure message="AssertionError: [dispatch] run run-1 still running after 900 s"/>'


class FakeGitHub:
    """Records each call; the issue search returns ``open`` and creating an issue returns number 7."""

    def __init__(
        self, open_issue: int | None = None, older_open: tuple[int, ...] = (), jobs: tuple[dict[str, str], ...] = ()
    ) -> None:
        self.open_issue = open_issue
        self.older_open = older_open
        self.jobs = jobs  # this run's jobs, as the Actions API lists them
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []

    def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET" and "/actions/runs/" in path:
            return {"jobs": list(self.jobs)}
        if method == "GET":
            numbers = ([self.open_issue] if self.open_issue is not None else []) + list(self.older_open)
            return [{"number": number} for number in numbers]
        if path == f"repos/{REPO}/issues":
            return {"number": 7}
        return None

    def written(self, n: int) -> Mapping[str, Any] | None:
        """The body of the ``n``-th call that isn't a read."""
        return [body for method, _, body in self.calls if method != "GET"][n]

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls if method != "GET"]

    def last_body(self) -> Mapping[str, Any]:
        body = self.calls[-1][2]
        assert body is not None
        return body


def make_run(needs: Mapping[str, Any], classify_for: str = "") -> Any:
    return report_module.Run(
        repo=REPO,
        server_url="https://github.com",
        run_id="100",
        source_sha=SHA,
        needs=needs,
        classify_for=classify_for,
    )


def test_failure_stage_names_the_failed_job_before_the_test_else_the_tests_own_stage() -> None:
    assert report_module.failure_stage(RED_BUILD, "") == "build-images"
    assert report_module.failure_stage(RED_TEST, "") == "setup"
    assert report_module.failure_stage(RED_TEST, JUNIT_DISPATCH) == "dispatch"
    assert report_module.failure_stage(RED_TEST, '<failure message="boom"/>') == "test"


FOUND = {"result": "success", "outputs": {"found": "true"}}
NOT_FOUND = {"result": "success", "outputs": {"found": "false"}}
REUSED_GREEN = {
    "find-images": FOUND,
    "build-images": {"result": "skipped"},
    "kind-taskset-runs-e2e": {"result": "success"},
}


def test_a_build_skipped_for_images_in_ghcr_is_green_not_a_build_failure() -> None:
    github = FakeGitHub(open_issue=3)

    assert report_module.report(github, make_run(REUSED_GREEN), [], "") == {"action": "closed"}
    reused_red = {**REUSED_GREEN, "kind-taskset-runs-e2e": {"result": "failure"}}
    assert report_module.failure_stage(reused_red, JUNIT_DISPATCH) == "dispatch"


def test_a_skipped_build_without_images_in_ghcr_is_a_build_failure() -> None:
    needs = {**REUSED_GREEN, "find-images": NOT_FOUND, "kind-taskset-runs-e2e": {"result": "skipped"}}

    assert not report_module.is_green(needs)
    assert report_module.failure_stage(needs, "") == "build-images"


def test_a_failed_image_lookup_is_its_own_stage() -> None:
    needs = {"find-images": {"result": "failure"}, "build-images": {"result": "skipped"}}

    assert not report_module.is_green(needs)
    assert report_module.failure_stage(needs, "") == "find-images"


def test_a_failed_plan_is_its_own_stage_not_the_lookup_it_skipped() -> None:
    skipped = {"result": "skipped"}
    needs = {"plan": {"result": "failure"}, "find-images": skipped, "build-images": skipped}

    assert not report_module.is_green(needs)
    assert report_module.failure_stage(needs, "") == "plan"
    assert report_module.failure_stage({**RED_TEST, "plan": {"result": "success"}}, JUNIT_DISPATCH) == "dispatch"


def test_slow_steps_flags_steps_over_half_their_cap() -> None:
    evidence = [{"test_1": {"durations_s": {"submit": 100, "run": 600}, "caps_s": {"submit": 900, "run": 900}}}]

    assert report_module.slow_steps(evidence) == ["test_1.run: 600 of 900 s"]
    assert report_module.slow_steps([{}]) == []


def test_a_green_scheduled_run_closes_the_open_issue() -> None:
    github = FakeGitHub(open_issue=3)

    assert report_module.report(github, make_run(GREEN), [], "") == {"action": "closed"}
    assert github.writes() == [("POST", f"repos/{REPO}/issues/3/comments"), ("PATCH", f"repos/{REPO}/issues/3")]
    assert github.last_body() == {"state": "closed"}


def test_a_green_run_with_no_issue_does_nothing() -> None:
    github = FakeGitHub()

    assert report_module.report(github, make_run(GREEN), [], "") == {"action": "none"}
    assert github.writes() == []


def test_a_slow_green_run_warns_on_the_issue_instead_of_closing_it() -> None:
    github = FakeGitHub(open_issue=3)
    evidence = [{"test_2": {"durations_s": {"run": 400}, "caps_s": {"run": 600}}}]

    assert report_module.report(github, make_run(GREEN), evidence, "")["action"] == "slow"
    assert github.writes() == [("POST", f"repos/{REPO}/issues/3/comments")]
    assert "test_2.run: 400 of 600 s" in github.last_body()["body"]


def test_a_red_scheduled_run_opens_the_issue_with_the_stage_and_dispatches_one_classification_run() -> None:
    github = FakeGitHub()
    evidence = [{"test_1": {"run_id": "run-1"}}]

    outcome = report_module.report(github, make_run(RED_TEST), evidence, JUNIT_DISPATCH)

    assert outcome == {"action": "reported", "stage": "dispatch"}
    assert github.writes() == [
        ("POST", f"repos/{REPO}/issues"),
        ("POST", f"repos/{REPO}/issues/7/labels"),
        ("POST", f"repos/{REPO}/actions/workflows/nightly-taskset-runs-e2e.yaml/dispatches"),
    ]
    opened = github.written(0)
    assert opened is not None
    assert "Stage: `[dispatch]`" in opened["body"] and "Taskset runs: run-1" in opened["body"]
    assert github.written(1) == {"labels": ["stage:dispatch"]}
    assert github.last_body() == {"ref": "main", "inputs": {"classify_for": "100", "source_sha": SHA}}


def test_a_red_run_without_evidence_still_reports_the_build_stage() -> None:
    github = FakeGitHub(open_issue=3)

    assert report_module.report(github, make_run(RED_BUILD), [], "")["stage"] == "build-images"
    assert github.writes() == [
        ("POST", f"repos/{REPO}/issues/3/comments"),
        ("POST", f"repos/{REPO}/issues/3/labels"),
        ("POST", f"repos/{REPO}/actions/workflows/nightly-taskset-runs-e2e.yaml/dispatches"),
    ]


def test_a_green_classification_run_labels_the_issue_flaky_and_never_closes_it() -> None:
    github = FakeGitHub(open_issue=3)

    assert report_module.report(github, make_run(GREEN, "99"), [], "") == {"action": "classified", "verdict": "flaky"}
    assert github.writes() == [("POST", f"repos/{REPO}/issues/3/comments"), ("POST", f"repos/{REPO}/issues/3/labels")]
    assert github.last_body() == {"labels": ["flaky"]}


def test_a_red_classification_run_labels_the_issue_a_regression_and_dispatches_nothing() -> None:
    github = FakeGitHub(open_issue=3)

    outcome = report_module.report(github, make_run(RED_TEST, "99"), [], "")

    assert outcome == {"action": "classified", "verdict": "regression"}
    assert github.last_body() == {"labels": ["regression"]}
    assert not any(path.endswith("/dispatches") for _, path in github.writes())


def test_main_reads_the_artifacts_and_fails_a_red_report(tmp_path: Path) -> None:
    nested = tmp_path / "kind-taskset-runs-e2e-1-kubernetes-artifacts"
    nested.mkdir()
    (nested / f"taskset-runs-e2e-{'0' * 32}.json").write_text(json.dumps({"test_1": {"run_id": "run-1"}}))
    (nested / "junit.xml").write_text(JUNIT_DISPATCH)
    (nested / "other.json").write_text("{}")  # not evidence
    github = FakeGitHub()
    env = {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "100",
        "SOURCE_SHA": SHA,
        "NEEDS_JSON": json.dumps(RED_TEST),
        "ARTIFACTS": str(tmp_path),
    }

    assert report_module.main(env, github) == 1
    opened = github.written(0)
    assert opened is not None
    assert "Stage: `[dispatch]`" in opened["body"] and "Taskset runs: run-1" in opened["body"]


JUNIT_IMAGE_BUILD = '<testcase><failure message="AssertionError: [image-build] task-image-build-x-1: HTTP 403"/>'
JUNIT_GREEN = '<testsuite failures="0" skipped="0"><testcase name="ok"/></testsuite>'


def test_failed_rows_names_each_red_row_and_its_stage() -> None:
    rows = {
        "auth-on-exchange-true-1": JUNIT_IMAGE_BUILD,
        "auth-on-exchange-false-1": JUNIT_GREEN,
        "auth-off-exchange-false-1": JUNIT_DISPATCH,
        "auth-off-exchange-false-2": None,  # failed before pytest wrote a report
        "auth-on-exchange-false-2": '<testcase><error message="boom"/></testcase>',
    }

    assert report_module.failed_rows(rows) == [
        "auth-off-exchange-false-1: [dispatch]",
        "auth-off-exchange-false-2: [setup]",
        "auth-on-exchange-false-2: [test]",
        "auth-on-exchange-true-1: [image-build]",
    ]


def test_a_red_run_lists_every_failed_row_so_one_red_row_cant_hide_another(tmp_path: Path) -> None:
    for row, junit in [
        ("auth-on-exchange-true-1", JUNIT_IMAGE_BUILD),
        ("auth-off-exchange-false-1", JUNIT_DISPATCH),
        ("auth-on-exchange-false-1", JUNIT_GREEN),
    ]:
        nested = tmp_path / f"kind-taskset-runs-e2e-{row}-kubernetes-artifacts"
        nested.mkdir()
        (nested / "junit.xml").write_text(junit)
    github = FakeGitHub()
    env = {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "100",
        "SOURCE_SHA": SHA,
        "NEEDS_JSON": json.dumps(RED_TEST),
        "ARTIFACTS": str(tmp_path),
    }

    assert report_module.main(env, github) == 1
    opened = github.written(0)
    assert opened is not None
    assert (
        "Failed rows: `auth-off-exchange-false-1: [dispatch]`; `auth-on-exchange-true-1: [image-build]`"
        in opened["body"]
    )
    assert "auth-on-exchange-false-1" not in opened["body"]


def test_failed_rows_names_a_row_that_only_skipped() -> None:
    """The workflow fails a row whose JUnit skipped a test; the report must name it."""
    skipped = '<testsuite failures="0" errors="0" skipped="1"><testcase name="ok"/></testsuite>'

    assert report_module.failed_rows(
        {"auth-on-exchange-true-1": skipped, "auth-off-exchange-false-1": JUNIT_GREEN}
    ) == ["auth-on-exchange-true-1: [skipped]"]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_an_unsuccessful_row_without_an_artifact_is_listed_from_the_runs_jobs(conclusion: str) -> None:
    jobs = (
        {"name": "Kind taskset runs e2e (auth-on, exchange-true, 1)", "conclusion": conclusion},
        {"name": "Kind taskset runs e2e (auth-off, exchange-false, 1)", "conclusion": "success"},
        {"name": "Kind taskset runs e2e (auth-on, exchange-false, 2)", "conclusion": "skipped"},
        {"name": "Build images", "conclusion": "failure"},
    )
    github = FakeGitHub(jobs=jobs)

    report_module.report(github, make_run(RED_TEST), [], "", {"auth-off-exchange-false-1": JUNIT_GREEN})

    opened = github.written(0)
    assert opened is not None
    assert opened["body"].splitlines()[-1] == "Failed rows: `auth-on-exchange-true-1: [setup]`"


def test_read_artifacts_keeps_row_xml_separate_and_preserves_rows_without_junit(tmp_path: Path) -> None:
    row = tmp_path / "kind-taskset-runs-e2e-auth-on-exchange-true-2-kubernetes-artifacts"
    nested = row / "logs"
    nested.mkdir(parents=True)
    (row / "first.xml").write_text(JUNIT_GREEN)
    (nested / "second.xml").write_text(JUNIT_IMAGE_BUILD)
    missing_junit = tmp_path / "kind-taskset-runs-e2e-auth-off-exchange-false-1-kubernetes-artifacts"
    missing_junit.mkdir()
    (missing_junit / "setup.log").write_text("cluster setup failed")
    (tmp_path / "unrelated.xml").write_text(JUNIT_DISPATCH)

    _, junit, rows = report_module.read_artifacts(tmp_path)

    assert JUNIT_DISPATCH in junit
    assert rows == {
        "auth-off-exchange-false-1": None,
        "auth-on-exchange-true-2": f"{JUNIT_GREEN}\n{JUNIT_IMAGE_BUILD}",
    }
    assert report_module.failed_rows(rows) == [
        "auth-off-exchange-false-1: [setup]",
        "auth-on-exchange-true-2: [image-build]",
    ]


def test_a_failed_jobs_lookup_still_files_the_red_report() -> None:
    """Listing the jobs only adds detail: its failure must not suppress the alert."""

    class JobsDown(FakeGitHub):
        def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
            if "/actions/runs/" in path:
                raise RuntimeError("gh api GET .../jobs exited 1: HTTP 502")
            return super().__call__(method, path, body)

    github = JobsDown()

    outcome = report_module.report(github, make_run(RED_TEST), [], JUNIT_DISPATCH, {})

    assert outcome == {"action": "reported", "stage": "dispatch"}
    assert ("POST", f"repos/{REPO}/issues") in github.writes()


def test_a_failed_job_with_passing_junit_is_listed() -> None:
    """A job can fail after pytest passed, such as in finalization; its green JUnit must not hide the failure."""
    jobs = ({"name": "Kind taskset runs e2e (auth-on, exchange-true, 1)", "conclusion": "failure"},)
    github = FakeGitHub(jobs=jobs)

    report_module.report(github, make_run(RED_TEST), [], JUNIT_GREEN, {"auth-on-exchange-true-1": JUNIT_GREEN})

    opened = github.written(0)
    assert opened is not None
    assert "Failed rows: `auth-on-exchange-true-1: [job]`" in opened["body"]


def test_a_green_run_lists_no_failed_rows() -> None:
    github = FakeGitHub(open_issue=3)

    report_module.report(github, make_run(GREEN), [], JUNIT_GREEN, {"auth-on-exchange-true-1": JUNIT_GREEN})

    closed = github.written(0)
    assert closed is not None and "Green again" in closed["body"] and "Failed rows" not in closed["body"]


def test_main_without_artifacts_reports_the_setup_stage() -> None:
    github = FakeGitHub()
    env = {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "100", "SOURCE_SHA": SHA, "NEEDS_JSON": json.dumps(RED_TEST)}

    assert report_module.main(env, github) == 1
    assert github.written(1) == {"labels": ["stage:setup"]}


def test_gh_api_failure_names_the_api_error() -> None:
    def failing_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 1, "", "gh: Resource not accessible by integration (HTTP 403)")

    with pytest.raises(RuntimeError, match=r"POST repos/o/r/issues exited 1: .*HTTP 403"):
        report_module.gh_api("POST", "repos/o/r/issues", {"title": "t"}, run=failing_run)


def test_more_than_one_open_issue_warns_and_reports_on_the_newest(capsys: pytest.CaptureFixture[str]) -> None:
    github = FakeGitHub(open_issue=5, older_open=(3,))

    report_module.report(github, make_run(RED_TEST), [], "")

    assert github.writes()[0] == ("POST", f"repos/{REPO}/issues/5/comments")
    assert "::warning::2 open issues are labelled nightly-taskset-runs-e2e; reporting on #5, not #3" in (
        capsys.readouterr().out
    )


def test_under_act_main_prints_the_calls_instead_of_making_them(capsys: pytest.CaptureFixture[str]) -> None:
    env = {
        "ACT": "true",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "100",
        "SOURCE_SHA": SHA,
        "NEEDS_JSON": json.dumps(RED_TEST),
    }

    assert report_module.main(env) == 1  # same exit status as a real red report

    out = capsys.readouterr().out
    assert f"[dry run] GET repos/{REPO}/issues?labels=nightly-taskset-runs-e2e" in out
    assert f"[dry run] POST repos/{REPO}/issues/0/labels" in out
    assert f"[dry run] POST repos/{REPO}/actions/workflows/nightly-taskset-runs-e2e.yaml/dispatches" in out


def test_dry_run_api_answers_like_an_empty_repo() -> None:
    assert report_module.dry_run_api("GET", "repos/o/r/issues?state=open") == []
    assert report_module.dry_run_api("POST", "repos/o/r/issues", {"title": "t"}) == {"number": 0}
    assert report_module.dry_run_api("PATCH", "repos/o/r/issues/0", {"state": "closed"}) is None


if __name__ == "__main__":
    raise SystemExit(
        pytest.main(
            [
                __file__,
                "-q",
                "-o",
                "addopts=",
                "-c",
                os.devnull,
                "-p",
                "no:cacheprovider",
                "--confcutdir",
                str(Path(__file__).parent),
            ]
        )
    )
