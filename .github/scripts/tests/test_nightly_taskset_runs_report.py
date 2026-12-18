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

import http.client
import importlib.util
import json
import os
import subprocess
import sys
import traceback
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
PLAN = {"result": "success", "outputs": {"source_sha": SHA}}
GREEN = {**BUILD_JOBS, "plan": PLAN, "kind-taskset-runs-e2e": {"result": "success"}}
RED_TEST = {**BUILD_JOBS, "plan": PLAN, "kind-taskset-runs-e2e": {"result": "failure"}}
RED_BUILD = {
    **BUILD_JOBS,
    "build-tooling-images": {"result": "failure"},
    "kind-taskset-runs-e2e": {"result": "skipped"},
}
JUNIT_DISPATCH = '<testcase name="test_taskset_run_on_kubernetes"><failure message="AssertionError: [dispatch] run run-1 still running after 900 s"/></testcase>'
JUNIT_GREEN = (
    '<testsuite failures="0" skipped="0"><testcase name="test_taskset_run_on_kubernetes"/>'
    '<testcase name="test_taskset_run_cancel_paths"/></testsuite>'
)
JUNIT_SETUP = (
    '<testcase name="test_taskset_run_cancel_paths"><error message="failed on setup with private detail"/></testcase>'
)
XML = "report-kubernetes-taskset-runs-e2e.xml"
OFF = "auth-off-exchange-false-1"
ON = "auth-on-exchange-false-1"
EXCHANGE = "auth-on-exchange-true-1"
BASE = f"repos/{REPO}/issues"
BOT = {"login": "github-actions[bot]"}
DISPATCH = f"repos/{REPO}/actions/workflows/nightly-taskset-runs-e2e.yaml/dispatches"
EVIDENCE = {
    "test_1": {"run_id": "run-build"},
    "test_2": {"run_id": "run-reuse", "builds_unchanged": True},
    "hold": {"run_id": "run-active"},
    "c3": {"run_id": "run-active"},
    "e1": {"run_id": "run-queued", "checks_passed": True},
}


class FakeGitHub:
    """Persist bodies and comments across attempts and the classification dispatch."""

    def __init__(
        self, open_issue: int | None = None, older_open: tuple[int, ...] = (), jobs: tuple[dict[str, Any], ...] = ()
    ) -> None:
        self.issues: dict[int, dict[str, Any]] = {
            number: {"number": number, "state": "open", "body": "Existing issue", "comments": 0}
            for number in (open_issue, *older_open)
            if number is not None
        }
        self.comments: list[dict[str, Any]] = []
        self.original = {
            "event": "schedule",
            "path": ".github/workflows/nightly-taskset-runs-e2e.yaml",
            "head_sha": SHA,
        }
        self.alerts: list[str] = []
        self.fail_next: dict[str, Exception] = {}
        self.jobs = jobs  # this run's jobs, as the Actions API lists them
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []

    def slack(self, webhook: str, text: str) -> None:
        self.alerts.append(text)

    def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        if method != "GET" and path in self.fail_next:
            raise self.fail_next.pop(path)
        self.calls.append((method, path, body))
        if method == "GET" and "/actions/runs/" in path:
            return {"jobs": list(self.jobs)} if "/jobs?" in path else self.original
        if method == "GET":
            start = (int(path.split("&page=")[1]) - 1) * 100
            if "/comments?" in path:
                number = int(path.split("/")[-2])
                comments = [comment for comment in self.comments if comment["issue"] == number]
                return comments[start : start + 100]
            issues = [item for item in self.issues.values() if "state=all" in path or item["state"] == "open"]
            return issues[start : start + 100]
        assert body is not None
        if path == BASE:
            item = {
                "number": 7,
                "state": "open",
                "user": BOT,
                "html_url": "https://example.org/issues/7",
                "comments": 0,
                **body,
                "labels": [{"name": name} for name in body["labels"]],
            }
            self.issues[7] = item
            return item
        if path.endswith("/comments"):
            number = int(path.split("/")[-2])
            self.issues[number]["comments"] += 1
            item = {
                "id": len(self.comments),
                "issue": number,
                "user": BOT,
                "html_url": "https://example.org/comment",
                **body,
            }
            self.comments.append(item)
            return item
        if path.endswith("/labels"):
            issue = self.issues[int(path.split("/")[-2])]
            issue["labels"] = [*issue.get("labels", []), *({"name": name} for name in body["labels"])]
        if method == "PATCH":
            number = int(path.split("/")[-1])
            target = self.comments[number] if "/comments/" in path else self.issues[number]
            target.update(body)
        return None

    def written(self, n: int) -> Mapping[str, Any] | None:
        """The body of the ``n``-th call that isn't a read."""
        return [body for method, _, body in self.calls if method != "GET"][n]

    def labels(self, number: int) -> set[str]:
        return {label["name"] for label in self.issues[number].get("labels", [])}

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls if method != "GET"]

    def last_body(self) -> Mapping[str, Any]:
        body = self.written(-1)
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


def publish(github: FakeGitHub, needs: Mapping[str, Any], rows: dict[str, Any] | None = None) -> str:
    run = make_run(needs)
    matrix = report_module.matrix(github, run, rows or {})
    summary = report_module.summarize(run, matrix, scheduled=True)
    return report_module.publish(github, run, summary, github.alerts.append)


def environment(needs: Mapping[str, Any], **env: str) -> dict[str, str]:
    return {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "100",
        "SOURCE_SHA": SHA,
        "NEEDS_JSON": json.dumps(needs),
        **env,
    }


def assert_classification(summary: Path, verdict: str, original: str = "100") -> None:
    lines = [line for line in summary.read_text().splitlines() if line.startswith("**Classification:")]
    assert lines == [
        f"**Classification:** {verdict} · [Original run](https://github.com/{REPO}/actions/runs/{original})"
    ]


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

    assert publish(github, REUSED_GREEN) == "closed"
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


def test_step_timings_flags_slow_steps_even_with_partial_evidence() -> None:
    evidence = {"test_1": {"durations_s": {"submit": 100, "run": 600}, "caps_s": {"submit": 900, "run": 900}}}

    assert report_module.step_timings({OFF: report_module.Row(evidence)}) == (["test_1.run: 600 of 900 s"], False)
    assert report_module.step_timings({}) == ([], False)


@pytest.mark.parametrize("duration, cap", [(-1, 90), (False, 90), ("0", 90), (0, 0), (0, float("inf"))])
def test_invalid_measurements_cannot_prove_recovery(duration: int | str, cap: float) -> None:
    timing = {"durations_s": {"submit": duration, "run": 1}, "caps_s": {"submit": cap, "run": 90}}
    row = report_module.Row({"test_1": timing, "test_2": timing})
    assert report_module.step_timings({OFF: row}) == ([], False)


def test_a_green_scheduled_run_closes_the_open_issue() -> None:
    github = FakeGitHub(open_issue=3)

    assert publish(github, GREEN) == "closed"
    assert github.writes() == [("POST", f"repos/{REPO}/issues/3/comments"), ("PATCH", f"repos/{REPO}/issues/3")]
    assert github.last_body() == {"state": "closed"}


def test_a_green_run_with_no_issue_does_nothing() -> None:
    github = FakeGitHub()

    assert publish(github, GREEN) == "none"
    assert github.writes() == []


def test_a_slow_green_run_warns_on_the_issue_instead_of_closing_it() -> None:
    github = FakeGitHub(open_issue=3)
    evidence = {"test_2": {"durations_s": {"run": 400}, "caps_s": {"run": 600}}}

    assert publish(github, GREEN, {OFF: report_module.Row(evidence)}) == "slow"
    assert not github.alerts
    assert github.writes() == [("POST", f"repos/{REPO}/issues/3/comments")]
    assert "test_2.run: 400 of 600 s" in github.last_body()["body"]


@pytest.mark.parametrize("existing", [None, 3])
def test_green_retry_requires_fresh_timings_for_every_row_before_closing(tmp_path: Path, existing: int | None) -> None:
    github = FakeGitHub(open_issue=existing)
    needs = {**GREEN, "plan": {"result": "success", "outputs": {"auths": '["on"]'}}}
    fast = {"durations_s": {"submit": 0, "run": 300}, "caps_s": {"submit": 90, "run": 600}}
    slow = {**fast, "durations_s": {"submit": 1, "run": 400}}

    def write_timings(row: str, attempt: int, reuse: dict[str, Any]) -> None:
        folder = tmp_path / artifact_name(row, attempt)
        folder.mkdir()
        (folder / f"taskset-runs-e2e-{'a' * 32}.json").write_text(json.dumps({"test_1": fast, "test_2": reuse}))

    write_timings(ON, 1, fast)
    write_timings(EXCHANGE, 1, slow)
    env = environment(needs, ARTIFACTS=str(tmp_path))
    assert report_module.main(env, github, github.slack) == 0
    assert "test_2.run: 400 of 600 s" in github.last_body()["body"]
    before = github.writes()
    # Attempt 2 only reruns Report. Later attempts lack a row or an individual timing.
    write_timings(ON, 3, fast)
    write_timings(ON, 4, fast)
    write_timings(EXCHANGE, 4, {**fast, "durations_s": {"submit": 1}})
    for attempt in ("2", "3", "4"):
        assert report_module.main({**env, "GITHUB_RUN_ATTEMPT": attempt}, github, github.slack) == 0
        assert github.writes() == before and github.issues[existing or 7]["state"] == "open"

    for row in (ON, EXCHANGE):
        write_timings(row, 5, fast)
    assert report_module.main({**env, "GITHUB_RUN_ATTEMPT": "5"}, github, github.slack) == 0
    assert github.issues[existing or 7]["state"] == "closed" and not github.alerts
    assert "Green again" in github.comments[-1]["body"]


def test_a_red_scheduled_run_opens_the_issue_with_the_stage_and_dispatches_one_classification_run() -> None:
    github = FakeGitHub()
    evidence = {"test_1": {"run_id": "run-1"}}

    outcome = publish(github, RED_TEST, {OFF: report_module.Row(evidence, JUNIT_DISPATCH)})

    assert outcome == "reported"
    assert github.writes() == [
        ("POST", BASE),
        ("PATCH", f"{BASE}/7"),
        ("POST", f"{BASE}/7/labels"),
        ("PATCH", f"{BASE}/7"),
        ("POST", DISPATCH),
    ]
    opened = github.written(0)
    assert opened is not None
    assert "**Stage:** `dispatch`" in opened["body"] and "`run-1`" in opened["body"]
    assert len(github.alerts) == 1 and "https://example.org/issues/7" in github.alerts[0]
    assert "stage:dispatch" in github.labels(7)
    assert github.last_body() == {"ref": "main", "inputs": {"classify_for": "100", "source_sha": SHA}}


def test_a_red_run_without_evidence_still_reports_the_build_stage() -> None:
    github = FakeGitHub(open_issue=3)

    assert publish(github, RED_BUILD) == "reported"
    assert "build-images" in github.alerts[0]
    assert github.writes() == [
        ("POST", f"{BASE}/3/comments"),
        ("PATCH", f"{BASE}/comments/0"),
        ("POST", f"{BASE}/3/labels"),
        ("PATCH", f"{BASE}/comments/0"),
        ("POST", DISPATCH),
    ]


@pytest.mark.parametrize("existing", [None, 3])
@pytest.mark.parametrize(("needs", "verdict"), [(GREEN, "flaky"), (RED_TEST, "regression")])
def test_two_attempts_and_classification_edit_one_report(
    existing: int | None, needs: dict[str, Any], verdict: str, tmp_path: Path
) -> None:
    github = FakeGitHub(open_issue=existing)
    if existing:
        github.comments = [
            {"issue": existing, "user": {"login": "human"}, "body": "<!-- taskset-e2e:100 -->"} for _ in range(100)
        ]
        github.issues[existing]["comments"] = 100
    assert report_module.main(environment(RED_TEST), github, github.slack) == 1
    target = github.comments[-1] if existing else github.issues[7]
    original = target["body"]
    assert report_module.PENDING in original
    retry = environment(RED_TEST, GITHUB_RUN_ATTEMPT="2")
    assert report_module.main(retry, github, github.slack) == 1
    folder = tmp_path / artifact_name(OFF)
    folder.mkdir()
    (folder / XML).write_text(JUNIT_DISPATCH if verdict == "regression" else JUNIT_GREEN)
    classify = environment(
        needs, GITHUB_EVENT_NAME="workflow_dispatch", CLASSIFY_FOR="100", GITHUB_RUN_ID="200", ARTIFACTS=str(tmp_path)
    )
    summary = tmp_path / "summary"
    assert report_module.main({**classify, "GITHUB_STEP_SUMMARY": str(summary)}, github, github.slack) == 0
    assert_classification(summary, verdict.capitalize())
    assert github.last_body() == {"labels": [verdict]}
    assert f"**Classification: {verdict.capitalize()}**" in target["body"]
    assert f"[same-commit rerun](https://github.com/{REPO}/actions/runs/200/attempts/1)" in target["body"]
    assert report_module.PENDING not in target["body"]
    assert original.split(report_module.PENDING)[0] in target["body"]
    assert github.issues[existing or 7]["state"] == "open"
    assert len(github.alerts) == 1 and github.writes().count(("POST", DISPATCH)) == 1
    assert len(github.comments) == (101 if existing else 0)
    if existing:
        assert "https://example.org/comment" in github.alerts[0]
        assert github.comments[0]["body"] == "<!-- taskset-e2e:100 -->"
    before = github.writes()
    github.issues[existing or 7]["state"] = "closed"
    assert report_module.main(retry, github, github.slack) == 1
    duplicate = tmp_path / "duplicate"
    assert report_module.main({**classify, "GITHUB_STEP_SUMMARY": str(duplicate)}, github, github.slack) == 0
    assert_classification(duplicate, f"{verdict.capitalize()} (previously recorded)")
    assert github.writes() == before and len(github.alerts) == 1


@pytest.mark.parametrize("existing", [None, 3])
def test_rejected_dispatch_retries_only_the_dispatch(existing: int | None) -> None:
    github = FakeGitHub(open_issue=existing)
    github.fail_next[DISPATCH] = report_module.Rejected("HTTP 422")
    with pytest.raises(RuntimeError, match="HTTP 422"):
        publish(github, RED_TEST)
    retry = environment(GREEN, GITHUB_RUN_ATTEMPT="2")
    for _ in range(2):
        assert report_module.main(retry, github, github.slack) == 0
    assert len(github.alerts) == 1 and github.writes().count(("POST", DISPATCH)) == 1
    assert len(github.issues) == 1 and len(github.comments) == int(existing is not None)
    assert github.issues[existing or 7]["state"] == "open"
    assert github.last_body() == {"ref": "main", "inputs": {"classify_for": "100", "source_sha": SHA}}


def test_rejected_slack_send_survives_a_transient_marker_restore_failure() -> None:
    github = FakeGitHub()

    def reject(webhook: str, text: str) -> None:
        github.fail_next[f"{BASE}/7"] = RuntimeError("temporary PATCH failure")
        raise report_module.Rejected("HTTP 429")

    with pytest.raises(report_module.Rejected, match="429"):
        report_module.main(environment(RED_TEST), github, reject)
    assert report_module.SLACK_READY in github.issues[7]["body"]
    for attempt in ("2", "3"):
        report_module.main(environment(RED_TEST, GITHUB_RUN_ATTEMPT=attempt), github, github.slack)
    assert len(github.alerts) == 1 and github.writes().count(("POST", DISPATCH)) == 1


@pytest.mark.parametrize("existing", [None, 3])
def test_green_retry_sends_the_original_failed_job_links(existing: int | None) -> None:
    github = FakeGitHub(
        open_issue=existing,
        jobs=tuple(
            {
                "name": f"Kind taskset runs e2e (auth-on, exchange-{exchange}, 1)",
                "conclusion": "failure",
                "html_url": f"https://github.com/{REPO}/actions/runs/100/job/{number}",
                "steps": [{"name": "Set up <kind> & cluster", "number": 2, "conclusion": "failure"}],
            }
            for number, exchange in enumerate(("false", "true"), 1)
        ),
    )
    rejected = []

    def reject(webhook: str, text: str) -> None:
        rejected.append(text)
        raise report_module.Rejected("HTTP 429")

    with pytest.raises(report_module.Rejected):
        report_module.main(environment(RED_TEST), github, reject)
    github.jobs = ()
    report_module.main(environment(GREEN, GITHUB_RUN_ATTEMPT="2"), github, github.slack)
    assert "/job/1#step:2:1" in rejected[0] and "/job/2#step:2:1" in rejected[0]
    assert github.alerts == rejected


def test_saved_failure_falls_back_to_the_run_for_unrelated_job_links() -> None:
    run = make_run(RED_TEST)
    body = f"**Failure:** [setup]({run.url('200')}/job/7) · [test](https://example.org/job/1)"
    saved = report_module.saved_failure(run, body, "setup")
    assert saved.failures == [("setup", run.url("100"))] and saved.total == 0


def test_failed_stage_label_does_not_block_dispatch_and_is_repaired_from_the_original() -> None:
    github = FakeGitHub()
    github.fail_next[f"{BASE}/7/labels"] = RuntimeError("label failed")
    with pytest.raises(RuntimeError, match="label failed"):
        publish(github, RED_BUILD)
    assert ("POST", DISPATCH) in github.writes()
    before = len(github.writes())
    assert report_module.main(environment(RED_TEST, GITHUB_RUN_ATTEMPT="2"), github, github.slack) == 1
    assert github.writes()[before:] == [("POST", f"{BASE}/7/labels")]
    assert "stage:build-images" in github.labels(7) and len(github.alerts) == 1


@pytest.mark.parametrize("existing", [None, 3])
def test_verdict_label_retry_uses_stored_result_even_if_later_rerun_disagrees(
    existing: int | None, tmp_path: Path
) -> None:
    github = FakeGitHub(open_issue=existing)
    publish(github, RED_TEST)
    labels = f"{BASE}/{existing or 7}/labels"
    github.fail_next[labels] = RuntimeError("label failed")
    args = {"GITHUB_EVENT_NAME": "workflow_dispatch", "CLASSIFY_FOR": "100", "GITHUB_RUN_ID": "200"}
    summary = tmp_path / "summary"
    with pytest.raises(RuntimeError, match="label failed"):
        report_module.main(environment(GREEN, GITHUB_STEP_SUMMARY=str(summary), **args), github, github.slack)
    assert "Nightly taskset E2E — Passed" in summary.read_text() and "Classification:" not in summary.read_text()
    target = github.comments[-1] if existing else github.issues[7]
    original = target["body"]
    before = len(github.writes())
    for attempt, needs in enumerate(({**RED_BUILD, "plan": PLAN}, RED_TEST), 2):
        folder = tmp_path / artifact_name(OFF, attempt)
        folder.mkdir()
        (folder / XML).write_text(JUNIT_DISPATCH)
        retry = tmp_path / f"retry-{attempt}"
        env = environment(
            needs, GITHUB_RUN_ATTEMPT=str(attempt), ARTIFACTS=str(tmp_path), GITHUB_STEP_SUMMARY=str(retry), **args
        )
        report_module.main(env, github, github.slack)
        assert "Nightly taskset E2E — Failed" in retry.read_text()
        assert_classification(retry, "Flaky (previously recorded)")
        assert "flaky" in github.labels(existing or 7)
    assert target["body"] == original and "Classification: Flaky" in original
    assert f"[same-commit rerun](https://github.com/{REPO}/actions/runs/200/attempts/1)" in target["body"]
    assert github.writes()[before:] == [("POST", labels)]
    assert github.last_body() == {"labels": ["flaky"]}


def test_ambiguous_dispatch_is_not_repeated() -> None:
    github = FakeGitHub()
    github.fail_next[DISPATCH] = RuntimeError("lost connection")
    with pytest.raises(RuntimeError, match="lost connection"):
        publish(github, RED_TEST)
    before = github.writes()
    report_module.main(environment(RED_TEST, GITHUB_RUN_ATTEMPT="2"), github, github.slack)
    assert github.writes() == before and len(github.alerts) == 1


def test_new_night_same_commit_gets_a_new_report() -> None:
    github = FakeGitHub()
    for run_id in ("100", "101"):
        assert report_module.main(environment(RED_TEST, GITHUB_RUN_ID=run_id), github, github.slack) == 1
    assert len(github.alerts) == 2 and github.writes().count(("POST", DISPATCH)) == 2
    assert len(github.comments) == 1 and "taskset-e2e:101" in github.comments[0]["body"]


@pytest.mark.parametrize("reason", ["unknown", "wrong sha", "wrong workflow", "wrong event", "unrecognized"])
def test_unmatched_classification_never_writes(reason: str, tmp_path: Path) -> None:
    github = FakeGitHub()
    publish(github, RED_TEST)
    if reason == "wrong workflow":
        github.original["path"] = "other.yaml"
    if reason == "wrong event":
        github.original["event"] = "workflow_dispatch"
    if reason == "unrecognized":
        github.issues[7]["body"] = github.issues[7]["body"].replace(report_module.PENDING, "Old report format")
    before = github.writes()
    sha = "b" * 40 if reason == "wrong sha" else SHA
    summary = tmp_path / "summary"
    env = environment(
        {**GREEN, "plan": {"result": "success", "outputs": {"source_sha": sha}}},
        CLASSIFY_FOR="99" if reason == "unknown" else "100",
        GITHUB_EVENT_NAME="workflow_dispatch",
        GITHUB_STEP_SUMMARY=str(summary),
        SOURCE_SHA=sha,
    )
    assert report_module.main(env, github, github.slack) == 0
    assert github.writes() == before and len(github.alerts) == 1
    detail = {"unknown": "no matching nightly report", "unrecognized": "unrecognized report format"}.get(
        reason, "scheduled workflow or commit mismatch"
    )
    assert_classification(summary, f"Not classified — {detail}", env["CLASSIFY_FOR"])


def test_find_report_returns_the_issue_that_owns_the_comment() -> None:
    github = FakeGitHub(open_issue=5, older_open=(3,))
    run = make_run(RED_TEST)
    github("POST", f"{BASE}/5/comments", {"body": "Unrelated report"})
    github("POST", f"{BASE}/3/comments", {"body": report_module.marker(run)})
    target = report_module.find_report(github, run, github.issues.values())
    assert target is not None and target.number == 3 and target.path == f"{BASE}/comments/1"


@pytest.mark.parametrize("classifier", [False, True])
@pytest.mark.parametrize("target_page", [1, 2])
def test_lookup_stops_at_the_issue_page_with_the_report(target_page: int, classifier: bool) -> None:
    github = FakeGitHub()
    publish(github, RED_TEST)
    target = github.issues.pop(7)
    # Leave at least one more page after the target.
    for page in (1, 2):
        if page == target_page:
            github.issues[7] = target
        for number in range(page * 100, (page + 1) * 100):
            github.issues[number] = {"number": number, "state": "closed"}
    github.calls.clear()
    env = (
        environment(GREEN, GITHUB_EVENT_NAME="workflow_dispatch", CLASSIFY_FOR="100", GITHUB_RUN_ID="200")
        if classifier
        else environment(GREEN, GITHUB_RUN_ATTEMPT="2")
    )
    report_module.main(env, github, github.slack)
    pages = [path for method, path, _ in github.calls if method == "GET" and path.startswith(f"{BASE}?")]
    assert len(pages) == target_page
    assert ("flaky" in github.labels(7)) == classifier


@pytest.mark.parametrize(
    ("result", "planned_sha"), [("failure", ""), ("failure", SHA), ("success", ""), ("success", "b" * 40)]
)
def test_fallback_sha_cannot_classify_a_run(tmp_path: Path, result: str, planned_sha: str) -> None:
    github = FakeGitHub()
    publish(github, RED_TEST)
    before = github.writes()
    summary = tmp_path / "summary"
    needs = {**RED_TEST, "plan": {"result": result, "outputs": {"source_sha": planned_sha}}}
    env = environment(
        needs, GITHUB_EVENT_NAME="workflow_dispatch", CLASSIFY_FOR="100", GITHUB_STEP_SUMMARY=str(summary)
    )
    assert report_module.main(env, github, github.slack) == 0
    assert github.writes() == before and report_module.PENDING in github.issues[7]["body"]
    assert "Not classified" in summary.read_text() and "Regression" not in summary.read_text()


@pytest.mark.parametrize(
    "prerequisites",
    [
        {**RED_BUILD, "find-images": NOT_FOUND},
        {"find-images": {"result": "failure"}, "build-images": {"result": "skipped"}},
        {**REUSED_GREEN, "kind-taskset-runs-e2e": {"result": "cancelled"}},
    ],
)
def test_blocked_classifier_leaves_verdict_open_for_a_valid_rerun(
    prerequisites: dict[str, Any], tmp_path: Path
) -> None:
    github = FakeGitHub()
    publish(github, RED_TEST)
    before = github.writes()
    summary = tmp_path / "summary"
    args = {"GITHUB_EVENT_NAME": "workflow_dispatch", "CLASSIFY_FOR": "100", "GITHUB_RUN_ID": "200"}
    needs = {"plan": PLAN, "kind-taskset-runs-e2e": {"result": "skipped"}, **prerequisites}
    report_module.main(environment(needs, GITHUB_STEP_SUMMARY=str(summary), **args), github, github.slack)
    assert github.writes() == before and report_module.PENDING in github.issues[7]["body"]
    assert "Not classified" in summary.read_text() and "Regression" not in summary.read_text()
    folder = tmp_path / artifact_name(OFF, 2)
    folder.mkdir()
    (folder / XML).write_text(JUNIT_GREEN)
    env = environment({**REUSED_GREEN, "plan": PLAN}, GITHUB_RUN_ATTEMPT="2", ARTIFACTS=str(tmp_path), **args)
    report_module.main(env, github, github.slack)
    assert "Classification: Flaky" in github.issues[7]["body"] and "flaky" in github.labels(7)
    assert f"[same-commit rerun](https://github.com/{REPO}/actions/runs/200/attempts/2)" in github.issues[7]["body"]


def artifact_name(key: str, attempt: int = 1) -> str:
    return f"kind-taskset-runs-e2e-{key}-attempt-{attempt}-kubernetes-artifacts"


def test_report_only_retry_cannot_save_a_new_green_verdict(tmp_path: Path) -> None:
    github = FakeGitHub()
    publish(github, RED_TEST)
    folder = tmp_path / artifact_name(OFF)
    folder.mkdir()
    (folder / XML).write_text(JUNIT_GREEN)
    env = environment(
        GREEN, GITHUB_EVENT_NAME="workflow_dispatch", CLASSIFY_FOR="100", GITHUB_RUN_ID="200", ARTIFACTS=str(tmp_path)
    )
    github.fail_next[f"{BASE}/7"] = RuntimeError("verdict write failed")
    with pytest.raises(RuntimeError, match="verdict write failed"):
        report_module.main(env, github, github.slack)
    before = github.writes()
    summary = tmp_path / "summary"
    report_module.main({**env, "GITHUB_RUN_ATTEMPT": "2", "GITHUB_STEP_SUMMARY": str(summary)}, github, github.slack)
    assert "Not classified" in summary.read_text()
    assert github.writes() == before and report_module.PENDING in github.issues[7]["body"]


@pytest.mark.parametrize(
    ("step", "junit"),
    [
        ("Set up kind", ""),
        ("Pre-pull the platform and build step images", ""),
        ("Run taskset runs e2e", ""),
        ("Run taskset runs e2e", '<testcase name="test_taskset_run_on_kubernetes"><failure>'),
        (
            "Run taskset runs e2e",
            '<testcase name="test_taskset_run_on_kubernetes"><error message="failed on setup"/></testcase>',
        ),
        ("Run taskset runs e2e", '<testcase name="test_taskset_run_cancel_paths"><skipped/></testcase>'),
        ("Run taskset runs e2e", '<testcase name="unrelated"><failure/></testcase>'),
        ("Finalize", JUNIT_GREEN),
    ],
)
def test_failed_job_without_a_failed_taskset_test_does_not_lock_in_regression(
    tmp_path: Path, step: str, junit: str
) -> None:
    github = FakeGitHub(
        jobs=(
            {
                "name": "Kind taskset runs e2e (auth-on, exchange-true, 1)",
                "conclusion": "failure",
                "steps": [{"name": step, "conclusion": "failure"}],
            },
        )
    )
    publish(github, RED_TEST)
    before = github.writes()
    for key, xml in [(OFF, JUNIT_GREEN), (EXCHANGE, junit)]:
        folder = tmp_path / artifact_name(key)
        folder.mkdir()
        if xml:
            (folder / XML).write_text(xml)
    summary = tmp_path / "summary"
    args = {"GITHUB_EVENT_NAME": "workflow_dispatch", "CLASSIFY_FOR": "100", "GITHUB_RUN_ID": "200"}
    env = environment(RED_TEST, ARTIFACTS=str(tmp_path), GITHUB_STEP_SUMMARY=str(summary), **args)
    assert report_module.main(env, github, github.slack) == 0
    assert "Not classified" in summary.read_text() and "Regression" not in summary.read_text()
    assert github.writes() == before and report_module.PENDING in github.issues[7]["body"]
    github.jobs = ()
    folder = tmp_path / artifact_name(EXCHANGE, 2)
    folder.mkdir()
    (folder / XML).write_text(JUNIT_GREEN)
    report_module.main(
        environment(GREEN, GITHUB_RUN_ATTEMPT="2", ARTIFACTS=str(tmp_path), **args), github, github.slack
    )
    assert "Classification: Flaky" in github.issues[7]["body"] and github.labels(7) >= {"flaky"}
    assert len(github.alerts) == 1 and github.writes().count(("POST", DISPATCH)) == 1


def test_mixed_failures_link_the_regression_to_the_failed_test_not_setup(tmp_path: Path) -> None:
    github = FakeGitHub(
        jobs=(
            {"name": "Kind taskset runs e2e (auth-off, exchange-false, 1)", "conclusion": "failure"},
            {
                "name": "Kind taskset runs e2e (auth-on, exchange-true, 1)",
                "conclusion": "failure",
                "html_url": "https://example.org/job/8",
                "steps": [{"name": "Run taskset runs e2e", "number": 14, "conclusion": "failure"}],
            },
        )
    )
    publish(github, RED_TEST)
    folder = tmp_path / artifact_name(EXCHANGE)
    folder.mkdir()
    (folder / XML).write_text(
        '<testcase name="test_taskset_run_cancel_paths"><failure message="[cancel] failed"/></testcase>'
    )
    env = environment(
        RED_TEST,
        ARTIFACTS=str(tmp_path),
        GITHUB_EVENT_NAME="workflow_dispatch",
        CLASSIFY_FOR="100",
        GITHUB_RUN_ID="200",
    )
    report_module.main(env, github, github.slack)
    verdict = next(line for line in github.issues[7]["body"].splitlines() if "Classification:" in line)
    assert "Regression" in verdict and "[cancel]" in verdict and "https://example.org/job/8#step:14:1" in verdict


def test_main_reads_the_artifacts_and_fails_a_red_report(tmp_path: Path) -> None:
    nested = tmp_path / artifact_name(OFF)
    nested.mkdir()
    (nested / f"taskset-runs-e2e-{'0' * 32}.json").write_text(json.dumps({"test_1": {"run_id": "run-1"}}))
    (nested / XML).write_text(JUNIT_DISPATCH)
    (nested / "other.json").write_text("{}")  # not evidence
    github = FakeGitHub()
    env = environment(RED_TEST, ARTIFACTS=str(tmp_path))
    assert report_module.main(env, github, github.slack) == 1
    opened = github.written(0)
    assert opened is not None
    assert "**Stage:** `dispatch`" in opened["body"] and "`run-1`" in opened["body"]


def test_flat_download_requires_exactly_one_matching_row_marker(tmp_path: Path) -> None:
    logs = tmp_path / "runner" / "e2e-services-logs"
    logs.mkdir(parents=True)
    (logs / f"taskset-runs-e2e-{'a' * 32}.json").write_text(json.dumps(EVIDENCE))
    (tmp_path / XML).write_text(JUNIT_GREEN)
    assert not report_module.read_artifacts(tmp_path)
    (logs / f"{artifact_name(EXCHANGE)}.row").touch()
    rows = report_module.read_artifacts(tmp_path)
    assert list(rows) == [EXCHANGE]
    assert rows[EXCHANGE].junit == JUNIT_GREEN and rows[EXCHANGE].evidence == EVIDENCE
    assert not report_module.read_artifacts(tmp_path, attempt=2)
    (logs / f"{artifact_name(OFF)}.row").touch()
    assert not report_module.read_artifacts(tmp_path)


def test_retry_cannot_pair_old_results_with_a_new_setup_failure(tmp_path: Path) -> None:
    for key, attempt in [(ON, 2), (EXCHANGE, 1)]:
        folder = tmp_path / artifact_name(key, attempt)
        folder.mkdir()
        (folder / XML).write_text(JUNIT_GREEN)
        (folder / f"taskset-runs-e2e-{'a' * 32}.json").write_text(json.dumps(EVIDENCE))
    github = FakeGitHub(jobs=({"name": "Kind taskset runs e2e (auth-on, exchange-true, 1)", "conclusion": "failure"},))
    summary = tmp_path / "summary"
    env = environment(
        RED_TEST,
        GITHUB_EVENT_NAME="workflow_dispatch",
        GITHUB_RUN_ATTEMPT="2",
        ARTIFACTS=str(tmp_path),
        GITHUB_STEP_SUMMARY=str(summary),
    )
    assert report_module.main(env, github, github.slack) == 0
    text = summary.read_text()
    assert text.count("✅ Passed") == 4 and text.count("Not run") == 4
    assert text.count("run-active") == 1 and "[setup]" in text
    assert not github.writes() and not github.alerts


JUNIT_IMAGE_BUILD = '<testcase><failure message="AssertionError: [image-build] task-image-build-x-1: HTTP 403"/>'


def test_disambiguates_submissions_and_never_repeats_the_hold_run() -> None:
    failure = '<failure message="AssertionError: [cancel] task Job worker-1 is failed (job_cancelled), expected succeeded (None)"/>'
    junit = JUNIT_GREEN.replace('cancel_paths"/>', f'cancel_paths">{failure}</testcase>')
    job = {
        "conclusion": "failure",
        "html_url": "https://example.org/job/7",
        "steps": [{"number": 13, "name": "Run taskset runs e2e", "conclusion": "failure"}],
    }
    row = report_module.Row(EVIDENCE, junit, job)
    text = report_module.summarize(make_run(RED_TEST), {ON: row}, scheduled=True).markdown
    assert "Auth ON · Token exchange OFF" in text and "Repetition" not in text
    assert "| Scenario | Description | Result | Run ID |" in text
    assert "❌ [Failed](https://example.org/job/7#step:13:1) | `run-active`" in text
    assert text.count("run-active") == 1 and "✅ Passed | `run-queued`" in text
    assert "**❌ Cancel running task job**" in text and "expected succeeded" in text
    assert "✅ Passed | `run-build`" in text and "✅ Passed | `run-reuse`" in text


def test_subtest_failure_does_not_mark_the_other_submission_failed() -> None:
    for first, second in [(True, False), (False, True), (False, False)]:
        row = report_module.Row(
            {
                "test_1": {"run_id": "run-1", "checks_passed": first},
                "test_2": {"run_id": "run-2", "taskset_ref": "ref", "builds_unchanged": second},
            },
            JUNIT_DISPATCH,
        )
        results = report_module.scenario_results(row, False)
        assert results["test_1"] == ("Passed" if first else "Failed")
        assert results["test_2"] == ("Passed" if second else "Failed")


@pytest.mark.parametrize("count", [1, 2])
def test_resubmit_uses_last_actual_assertion_not_subtest_summary(count: int) -> None:
    first = '<failure message="[identity] wrong principal"/>' if count == 2 else ""
    junit = (
        f'<testcase name="test_taskset_run_on_kubernetes">{first}'
        '<failure message="[dispatch] run run-reuse still running after 300 s"/>'
        f'<failure message="contains {count} failed subtest{"s" if count > 1 else ""}"/></testcase>'
    )
    assert report_module.diagnostic(junit, "test_2") == (
        "dispatch",
        "[dispatch] run run-reuse still running after 300 s",
    )
    if first:
        assert report_module.diagnostic(junit, "test_1") == ("identity", "")


def test_teardown_keeps_only_explicitly_completed_checks() -> None:
    junit = JUNIT_GREEN.replace('"/>', '"><error message="failed on teardown with private detail"/></testcase>')
    evidence = {**EVIDENCE, "test_1": {"run_id": "run-build", "checks_passed": True}}
    row = report_module.Row(evidence, junit)
    assert report_module.scenario_results(row, False) == {
        "test_1": "Passed",
        "test_2": "Passed",
        "e1": "Passed",
        "hold": "Unknown",
    }
    evidence["hold"] = {"run_id": "run-active", "checks_passed": True}
    summary = report_module.summarize(make_run(RED_TEST), {ON: row}, scheduled=True)
    assert summary.stage == "teardown" and "Teardown failure" in summary.markdown
    assert summary.markdown.count("✅ Passed") == 4 and "private detail" not in summary.markdown
    setup = report_module.Row(evidence, junit.replace("teardown", "setup"))
    assert set(report_module.scenario_results(setup, False).values()) == {"Unknown"}


def test_fixture_setup_failure_reports_setup_and_leaves_the_verdict_pending(tmp_path: Path) -> None:
    github = FakeGitHub()
    folder = tmp_path / artifact_name(ON)
    folder.mkdir()
    (folder / XML).write_text(JUNIT_SETUP)
    summary = tmp_path / "summary"
    env = environment(RED_TEST, ARTIFACTS=str(tmp_path), GITHUB_STEP_SUMMARY=str(summary))
    assert report_module.main(env, github, github.slack) == 1
    assert "[setup]" in github.alerts[0] and "stage:setup" in github.labels(7)
    assert "Setup failure" in summary.read_text() and "private detail" not in summary.read_text()
    assert report_module.scenario_results(report_module.Row(junit=JUNIT_SETUP), False)["test_1"] == "Unknown"

    before = github.writes()
    retry = tmp_path / "retry"
    env.update(
        GITHUB_EVENT_NAME="workflow_dispatch", CLASSIFY_FOR="100", GITHUB_RUN_ID="200", GITHUB_STEP_SUMMARY=str(retry)
    )
    assert report_module.main(env, github, github.slack) == 0
    assert_classification(retry, f"Not classified — {report_module.NO_TEST_FAILURE}")
    assert github.writes() == before and report_module.PENDING in github.issues[7]["body"]


@pytest.mark.parametrize(
    ("case", "stage"),
    [
        ('<testcase name="test_taskset_run_on_kubernetes"/>', "setup"),
        (JUNIT_DISPATCH, "dispatch"),
        (JUNIT_DISPATCH.replace("[dispatch]", ""), "test"),
    ],
)
def test_setup_error_preserves_the_other_case_in_the_same_row(case: str, stage: str) -> None:
    row = report_module.Row(EVIDENCE, f"<testsuite>{case}{JUNIT_SETUP}</testsuite>")
    assert row.stage == stage
    if stage == "setup":
        results = report_module.scenario_results(row, False)
        assert results["test_1"] == results["test_2"] == "Passed"
    else:
        assert row.has_test_failure


def test_failed_workload_discovery_precedes_both_submissions() -> None:
    failure = '<failure message="AssertionError: [identity] workload token exchange is off"/>'
    marker = '<properties><property name="failed_prerequisite" value="workload_discovery"/></properties>'
    junit = JUNIT_GREEN.replace('kubernetes"/>', f'kubernetes">{marker}{failure}</testcase>')
    row = report_module.Row({"hold": EVIDENCE["hold"], "e1": EVIDENCE["e1"]}, junit)
    assert report_module.scenario_results(row, False) == {
        "test_1": "Not run",
        "test_2": "Not run",
        "hold": "Passed",
        "e1": "Passed",
    }
    summary = report_module.summarize(make_run(RED_TEST), {EXCHANGE: row}, scheduled=True)
    assert "Workload discovery" in summary.markdown and "[identity]" in summary.markdown
    # Identity assertions also run after submission. Missing JSON alone proves nothing.
    unmarked = report_module.Row(junit=junit.replace(marker, ""))
    assert report_module.scenario_results(unmarked, False)["test_1"] == "Unknown"


def test_unavailable_evidence_does_not_invent_passes_or_publish_raw_cli_errors() -> None:
    for row in [report_module.Row({}, JUNIT_GREEN), report_module.Row(EVIDENCE, "<truncated")]:
        assert set(report_module.scenario_results(row, False).values()) == {"Unknown"}
    row = report_module.Row(
        {"test_1": {"run_id": "run-1"}},
        JUNIT_DISPATCH.replace("run run-1 still running after 900 s", "private-cli-argument"),
    )
    github = FakeGitHub()
    publish(github, RED_TEST, {OFF: row})
    assert "private-cli-argument" not in github.issues[7]["body"] + github.alerts[0]


def test_queued_cancel_failure_does_not_claim_a_successful_running_job_check() -> None:
    junit = '<testcase name="test_taskset_run_cancel_paths"><failure message="[cancel] queued run is active, expected cancelled"/></testcase>'
    row = report_module.Row({"hold": {"run_id": "run-1"}, "e1": {"run_id": "run-2"}}, junit)
    results = report_module.scenario_results(row, False)
    assert results["e1"] == "Failed" and results["hold"] == "Not run"


def test_a_red_run_lists_every_failed_row_so_one_red_row_cant_hide_another(tmp_path: Path) -> None:
    for row, junit in [
        ("auth-on-exchange-true-1", JUNIT_IMAGE_BUILD),
        ("auth-off-exchange-false-1", JUNIT_DISPATCH),
        ("auth-on-exchange-false-1", JUNIT_GREEN),
    ]:
        nested = tmp_path / artifact_name(row)
        nested.mkdir()
        (nested / XML).write_text(junit)
    github = FakeGitHub()
    env = environment(RED_TEST, ARTIFACTS=str(tmp_path))
    assert report_module.main(env, github, github.slack) == 1
    opened = github.written(0)
    assert opened is not None
    assert opened["body"].count("### Auth") == 3
    assert len(github.alerts) == 1
    assert "2 confirmed failures, 1 unknown (3 jobs)" in github.alerts[0]
    assert "[image-build]" in github.alerts[0] and "[dispatch]" in github.alerts[0]
    assert "Auth ON · Token exchange OFF" not in github.alerts[0]


def test_failed_rows_names_a_row_that_only_skipped() -> None:
    """The workflow fails a row whose JUnit skipped a test; the report must name it."""
    skipped = '<testsuite failures="0" errors="0" skipped="1"><testcase name="ok"/></testsuite>'

    assert report_module.Row(junit=skipped).stage == "skipped"
    assert report_module.Row(junit='<testcase><error message="boom"/></testcase>').stage == "test"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_an_unsuccessful_row_without_an_artifact_is_listed_from_the_runs_jobs(conclusion: str) -> None:
    jobs = (
        {"name": "Kind taskset runs e2e (auth-on, exchange-true, 1)", "conclusion": conclusion},
        {"name": "Kind taskset runs e2e (auth-off, exchange-false, 1)", "conclusion": "success"},
        {"name": "Kind taskset runs e2e (auth-on, exchange-false, 2)", "conclusion": "skipped"},
        {"name": "Build images", "conclusion": "failure"},
    )
    github = FakeGitHub(jobs=jobs)

    publish(github, RED_TEST, {OFF: report_module.Row(EVIDENCE, JUNIT_GREEN)})

    opened = github.written(0)
    assert opened is not None
    assert "[setup]" in opened["body"] and "Repetition 2" in opened["body"]
    assert "stage:setup" in github.labels(7)


def test_read_artifacts_keeps_row_xml_separate_and_preserves_rows_without_junit(tmp_path: Path) -> None:
    row = tmp_path / artifact_name("auth-on-exchange-true-2")
    nested = row / "logs"
    nested.mkdir(parents=True)
    (row / "unrelated.xml").write_text(JUNIT_GREEN)
    (nested / XML).write_text(JUNIT_IMAGE_BUILD)
    missing_junit = tmp_path / artifact_name(OFF)
    missing_junit.mkdir()
    (missing_junit / "setup.log").write_text("cluster setup failed")
    (tmp_path / "unrelated.xml").write_text(JUNIT_DISPATCH)

    rows = report_module.read_artifacts(tmp_path)
    assert len(rows) == 2 and rows[OFF].junit == ""
    assert rows["auth-on-exchange-true-2"].junit == JUNIT_IMAGE_BUILD


def test_failed_jobs_lookup_separates_unknown_rows_and_preserves_counts_on_retry(tmp_path: Path) -> None:
    class JobsDown(FakeGitHub):
        def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
            if "/jobs?" in path:
                raise RuntimeError("gh api GET .../jobs exited 1: HTTP 502")
            return super().__call__(method, path, body)

    github = JobsDown()
    for key, filename, contents in [
        (OFF, XML, JUNIT_DISPATCH),
        (ON, XML, JUNIT_GREEN),
        (EXCHANGE, "setup.log", "cluster logs"),
    ]:
        folder = tmp_path / artifact_name(key)
        folder.mkdir()
        (folder / filename).write_text(contents)

    rejected = []

    def reject(webhook: str, text: str) -> None:
        rejected.append(text)
        raise report_module.Rejected("HTTP 429")

    with pytest.raises(report_module.Rejected):
        report_module.main(environment(RED_TEST, ARTIFACTS=str(tmp_path)), github, reject)
    body = github.issues[7]["body"]
    assert "**Unknown job:** Auth ON · Token exchange ON" in body
    assert "Token exchange ON" not in next(line for line in body.splitlines() if line.startswith("**Failure:**"))
    assert "1 confirmed failure, 2 unknown (3 jobs)" in rejected[0]
    assert rejected[0].count("Failed job:") == 1 and "[dispatch]" in rejected[0] and "runs/100" in rejected[0]

    report_module.main(environment(GREEN, GITHUB_RUN_ATTEMPT="2"), github, github.slack)
    assert github.alerts == rejected


def test_passing_tests_do_not_prove_job_success_when_the_jobs_api_is_unavailable() -> None:
    github = FakeGitHub()
    publish(github, RED_TEST, {key: report_module.Row(EVIDENCE, JUNIT_GREEN) for key in (OFF, ON, EXCHANGE)})
    body = github.issues[7]["body"]
    assert body.count("✅ Passed") == 12 and body.count("**Unknown job:**") == 3
    assert "failed job unidentified, 3 unknown (3 jobs)" in github.alerts[0]
    assert "setup" not in github.alerts[0] and "stage:setup" not in github.labels(7)


def test_unknown_jobs_alone_do_not_identify_a_failure_or_prove_regression() -> None:
    github = FakeGitHub()
    rows = {OFF: report_module.Row(), ON: report_module.Row(EVIDENCE)}
    publish(github, RED_TEST, rows)
    assert "2 unknown (2 jobs)" in github.alerts[0] and "Failed job:" not in github.alerts[0]
    saved = report_module.saved_failure(make_run(RED_TEST), github.issues[7]["body"], "setup")
    assert saved.unknown_count == saved.total == 2 and not saved.failures
    run = make_run(RED_TEST, classify_for="100")
    summary = report_module.summarize(run, rows, scheduled=False)
    assert report_module.classify(github, run, summary)[0] == "unmatched"
    assert report_module.PENDING in github.issues[7]["body"]


def test_unknown_jobs_exclude_blocked_skipped_and_successful_jobs() -> None:
    rows = {
        OFF: report_module.Row(job={"conclusion": "success"}),
        ON: report_module.Row(job={"conclusion": "skipped"}),
        EXCHANGE: report_module.Row(),
    }
    for needs in (GREEN, RED_BUILD):
        summary = report_module.summarize(make_run(needs), rows, scheduled=True)
        assert "**Unknown job:**" not in summary.markdown
    summary = report_module.summarize(make_run(RED_TEST), rows, scheduled=True)
    assert summary.markdown.count("**Unknown job:**") == 1


def test_a_failed_job_with_passing_junit_is_listed() -> None:
    """A job can fail after pytest passed, such as in finalization; its green JUnit must not hide the failure."""
    jobs = ({"name": "Kind taskset runs e2e (auth-on, exchange-true, 1)", "conclusion": "failure"},)
    github = FakeGitHub(jobs=jobs)

    publish(github, RED_TEST, {EXCHANGE: report_module.Row(EVIDENCE, JUNIT_GREEN)})

    opened = github.written(0)
    assert opened is not None
    assert "[job]" in opened["body"] and opened["body"].count("✅ Passed") == 4


def test_a_green_run_lists_no_failed_rows() -> None:
    github = FakeGitHub(open_issue=3)

    publish(github, GREEN, {EXCHANGE: report_module.Row(EVIDENCE, JUNIT_GREEN)})

    closed = github.written(0)
    assert closed is not None and "Green again" in closed["body"] and "**Failure:**" not in closed["body"]


def test_main_without_artifacts_reports_the_setup_stage() -> None:
    github = FakeGitHub()
    assert report_module.main(environment(RED_TEST), github, github.slack) == 1
    assert "stage:setup" in github.labels(7)


@pytest.mark.parametrize("event", ["workflow_dispatch", "schedule"])
def test_setup_failure_renders_matrix_but_only_scheduled_runs_publish(tmp_path: Path, event: str) -> None:
    needs = {**RED_TEST, "plan": {"result": "success", "outputs": {"auths": '["off","on"]', "copies": "[1]"}}}
    github = FakeGitHub(
        jobs=(
            {"name": "Kind taskset runs e2e (auth-off, exchange-false, 1)", "conclusion": "success"},
            {"name": "Kind taskset runs e2e (auth-on, exchange-false, 1)", "conclusion": "success"},
            {
                "name": "Kind taskset runs e2e (auth-on, exchange-true, 1)",
                "conclusion": "failure",
                "html_url": "https://example.org/job/1",
                "steps": [{"number": 7, "name": "Set up Authentik <test> & cluster", "conclusion": "failure"}],
            },
        )
    )
    for row in [OFF, ON]:
        folder = tmp_path / artifact_name(row)
        folder.mkdir()
        (folder / XML).write_text(JUNIT_GREEN)
        (folder / f"taskset-runs-e2e-{'1' * 32}.json").write_text(json.dumps(EVIDENCE))
    summary = tmp_path / "summary"
    env = environment(needs, GITHUB_EVENT_NAME=event, ARTIFACTS=str(tmp_path), GITHUB_STEP_SUMMARY=str(summary))
    assert report_module.main(env, github, github.slack) == int(event == "schedule")
    text = summary.read_text()
    assert text.count("✅ Passed") == 8 and text.count("Not run") == 4
    assert "https://example.org/job/1#step:7:1" in text
    if event == "workflow_dispatch":
        assert not github.writes() and not github.alerts and report_module.PENDING not in text
    else:
        assert text.strip() in github.issues[7]["body"]
        assert "1 of 3 jobs" in github.alerts[0] and "&lt;test&gt; &amp; cluster" in github.alerts[0]
        assert f"/commit/{SHA}" in github.alerts[0] and "runs/100" in github.alerts[0]
        assert "stage:setup" in github.labels(7)


def test_slack_alert_for_authentik_setup_uses_short_name_and_preserves_links() -> None:
    run = make_run(RED_TEST)
    step = {"name": "Set up the Authentik demo with taskset runs", "number": 2, "conclusion": "failure"}
    job = {"conclusion": "failure", "html_url": "https://example.org/job/7", "steps": [step]}
    rows = {
        OFF: report_module.Row(job={"conclusion": "success"}),
        ON: report_module.Row(job={"conclusion": "success"}),
        EXCHANGE: report_module.Row(job=job),
    }
    summary = report_module.summarize(run, rows, scheduled=True)
    assert report_module.slack_message(run, summary, "https://example.org/issue").splitlines() == [
        ":rotating_light: *Nightly E2E Evals taskset run failed — 1 of 3 jobs*",
        f"{REPO} · <{run.commit_url}|{SHA[:7]}>",
        "Failed job: <https://example.org/job/7#step:2:1|Auth ON · Token exchange ON — Authentik with taskset runs [setup]>",
        f"<{run.url(run.run_id)}|View run> · <https://example.org/issue|Test matrix and rerun verdict>",
    ]


@pytest.mark.parametrize(
    "webhook", ["http://example.invalid/private-token", "https://example.invalid/private-token bad"]
)
def test_invalid_webhook_is_sanitized_and_retryable(monkeypatch: pytest.MonkeyPatch, webhook: str) -> None:
    def invalid(request: Any, timeout: int) -> None:
        assert request.type == "https"
        raise http.client.InvalidURL(request.selector)

    monkeypatch.setattr(report_module, "urlopen", invalid)
    github = FakeGitHub()
    with pytest.raises(report_module.Rejected) as exc:
        report_module.main(environment(RED_TEST, SLACK_ALERTS_WEBHOOK=webhook), github)
    assert "private-token" not in "".join(traceback.format_exception(exc.value))
    assert report_module.SLACK_READY in github.issues[7]["body"]
    assert github.writes().count(("POST", DISPATCH)) == 1


def test_slack_failure_never_leaks_the_secret_or_blocks_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(request: Any, timeout: int) -> None:
        assert timeout == 30 and request.get_method() == "POST"
        assert (
            json.loads(request.data)["text"].splitlines()[0]
            == ":rotating_light: *Nightly E2E Evals taskset run failed*"
        )
        raise TimeoutError(request.full_url)

    monkeypatch.setattr(report_module, "urlopen", timeout)
    for secret in ("", "https://example.invalid/private-token"):
        github = FakeGitHub()
        with pytest.raises(RuntimeError, match="SLACK_ALERTS_WEBHOOK|Slack delivery failed") as exc:
            report_module.main(environment(RED_TEST, SLACK_ALERTS_WEBHOOK=secret), github)
        assert "private-token" not in str(exc.value)
        assert github.writes()[-1] == ("POST", DISPATCH)
        report_module.main(environment(RED_TEST, GITHUB_RUN_ATTEMPT="2"), github, github.slack)
        assert len(github.alerts) == int(not secret)  # Missing configuration is retryable; a timeout is ambiguous.
        assert github.writes().count(("POST", DISPATCH)) == 1


@pytest.mark.parametrize(("code", "retryable"), [(None, True), (403, True), (429, True), (408, False), (503, False)])
def test_only_confirmed_slack_rejections_can_be_retried(
    monkeypatch: pytest.MonkeyPatch, code: int | None, retryable: bool
) -> None:
    def reject(request: Any, timeout: int) -> None:
        assert code is not None
        raise report_module.urllib.error.HTTPError(request.full_url, code, "rejected", {}, None)

    monkeypatch.setattr(report_module, "urlopen", reject)
    github = FakeGitHub(open_issue=3)
    webhook = "https://example.invalid/private-token" if code else ""
    with pytest.raises(RuntimeError) as exc:
        report_module.main(environment(RED_BUILD, SLACK_ALERTS_WEBHOOK=webhook), github)
    assert "private-token" not in str(exc.value) + github.comments[0]["body"]
    for _ in range(2):
        report_module.main(environment(GREEN, GITHUB_RUN_ATTEMPT="2"), github, github.slack)
    assert len(github.alerts) == int(retryable)
    if retryable:
        assert "build-images" in github.alerts[0] and "https://example.org/comment" in github.alerts[0]
    assert len(github.comments) == 1 and github.writes().count(("POST", DISPATCH)) == 1


@pytest.mark.parametrize(
    ("error", "retryable"), [("gh: rejected (HTTP 422)", True), ("gh: timeout (HTTP 504)", False), ("EOF", False)]
)
def test_gh_api_distinguishes_dispatch_rejection_from_unknown_delivery(error: str, retryable: bool) -> None:
    def failing_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 1, "", error)

    with pytest.raises(RuntimeError) as exc:
        report_module.gh_api("POST", DISPATCH, run=failing_run)
    assert isinstance(exc.value, report_module.Rejected) == retryable


def test_gh_api_failure_names_the_api_error() -> None:
    def failing_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 1, "", "gh: Resource not accessible by integration (HTTP 403)")

    with pytest.raises(RuntimeError, match=r"POST repos/o/r/issues exited 1: .*HTTP 403"):
        report_module.gh_api("POST", "repos/o/r/issues", {"title": "t"}, run=failing_run)


def test_more_than_one_open_issue_warns_and_reports_on_the_newest(capsys: pytest.CaptureFixture[str]) -> None:
    github = FakeGitHub(open_issue=5, older_open=(3,))

    publish(github, RED_TEST)

    assert github.writes()[0] == ("POST", f"repos/{REPO}/issues/5/comments")
    assert "::warning::2 open issues are labelled nightly-taskset-runs-e2e; reporting on #5, not #3" in (
        capsys.readouterr().out
    )


def test_under_act_main_prints_the_calls_instead_of_making_them(capsys: pytest.CaptureFixture[str]) -> None:
    env = environment(RED_TEST, ACT="true")

    assert report_module.main(env) == 1  # same exit status as a real red report

    out = capsys.readouterr().out
    assert "[dry run] Slack:" in out
    assert f"[dry run] GET repos/{REPO}/issues?labels=nightly-taskset-runs-e2e" in out
    assert f"[dry run] POST repos/{REPO}/issues/0/labels" in out
    assert f"[dry run] POST repos/{REPO}/actions/workflows/nightly-taskset-runs-e2e.yaml/dispatches" in out


def test_dry_run_api_answers_like_an_empty_repo() -> None:
    assert report_module.dry_run_api("GET", "repos/o/r/issues?state=open") == []
    assert report_module.dry_run_api("POST", "repos/o/r/issues", {"title": "t"})["number"] == 0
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
