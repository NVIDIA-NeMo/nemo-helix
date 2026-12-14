# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render the taskset E2E matrix for Actions. Only nightlies publish failures to GitHub and Slack.

One marked issue body or comment owns each scheduled failure, including its same-commit rerun verdict.
Slow green runs warn on the issue; a normal green closes it. ACT makes no network requests.
"""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import tee
from math import inf
from pathlib import Path
from typing import Any, Protocol
from urllib.request import Request, urlopen

LABEL = "nightly-taskset-runs-e2e"
WORKFLOW = "nightly-taskset-runs-e2e.yaml"
SLOW_SHARE = 0.5  # a green run that used more than this share of a step's cap gets a warning
FAILING = "Nightly taskset runs e2e is failing"
SLOWING = "Nightly taskset runs e2e is slowing down"
EVIDENCE_NAME = re.compile(r"taskset-runs-e2e-[0-9a-f]{32}\.json$")
STAGE_IN_FAILURE = re.compile(r'<failure[^>]*message="[^"]*?\[([a-z][a-z-]{0,31})\]')
SETUP_ERROR = re.compile(r'<error\b[^>]*message="failed on setup\b')
TEARDOWN_ERROR = re.compile(r'<error\b[^>]*message="failed on teardown\b')
#: A JUnit suite with skips: the workflow fails a row on any, since a skipped step is a check that didn't run.
SKIPPED = re.compile(r'\bskipped="[1-9][0-9]*"')
#: The e2e matrix job's name (``kind-taskset-runs-e2e`` in the workflow); its row matches the artifact name.
E2E_JOB = re.compile(r"^Kind taskset runs e2e \((auth-(?:on|off)), (exchange-(?:true|false)), (\d+)\)$")
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out"})
ROW_ARTIFACT = re.compile(
    r"kind-taskset-runs-e2e-(auth-(?:on|off)-exchange-(?:true|false)-\d+)-attempt-(\d+)-kubernetes-artifacts"
)
SCENARIOS = {
    "test_1": (
        "Build & execute taskset",
        "Build images from a local dataset, execute tasks, verify scores and result bundle.",
    ),
    "test_2": (
        "Reuse published taskset",
        "Resubmit the published taskset and verify existing images are reused without rebuilding.",
    ),
    "hold": ("Cancel running task job", "Cancel one running job and verify the remaining tasks complete."),
    "e1": ("Cancel queued run", "Cancel a queued run and verify no task job is created."),
}


class GitHub(Protocol):
    def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any: ...


class Rejected(RuntimeError):
    """The request was not accepted. Unlike a timeout, this is safe to retry."""


def http_failure(status: int, message: str) -> RuntimeError:
    return Rejected(message) if 400 <= status < 500 and status != 408 else RuntimeError(message)


def gh_api(
    method: str,
    path: str,
    body: Mapping[str, Any] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Any:
    """One REST call through ``gh api``; its JSON response, or ``None`` when it has no body."""
    out = run(
        ["gh", "api", "--method", method, path, *(["--input", "-"] if body is not None else [])],
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:  # CalledProcessError would hide gh's stderr, which holds the API's reason
        message = f"gh api {method} {path} exited {out.returncode}: {out.stderr.strip()}"
        if match := re.search(r"\(HTTP (\d{3})\)$", out.stderr.strip()):
            raise http_failure(int(match[1]), message)
        raise RuntimeError(message)
    return json.loads(out.stdout) if out.stdout.strip() else None


def dry_run_api(method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
    """Print the call instead of making it: no open issue, and a created issue is number 0."""
    print(f"[dry run] {method} {path}" + (f" {json.dumps(body)}" if body is not None else ""))
    if method == "GET":
        return []
    return (
        {"number": 0, "html_url": "https://example.invalid/issues/0"}
        if method == "POST" and path.endswith("/issues")
        else None
    )


@dataclass(frozen=True)
class Run:
    """This workflow run, as the report sees it."""

    repo: str  # owner/name
    server_url: str
    run_id: str
    source_sha: str
    needs: Mapping[str, Mapping[str, Any]]
    classify_for: str = ""
    dispatch_ref: str = "main"
    attempt: int = 1

    def url(self, run_id: str) -> str:
        return f"{self.server_url}/{self.repo}/actions/runs/{run_id}"

    @property
    def commit_url(self) -> str:
        return f"{self.server_url}/{self.repo}/commit/{self.source_sha}"

    @property
    def validated_commit(self) -> bool:
        """The workflow SHA fallback alone cannot identify the requested commit."""
        plan = self.needs.get("plan", {})
        return (
            bool(self.source_sha)
            and plan.get("result") == "success"
            and plan.get("outputs", {}).get("source_sha") == self.source_sha
        )

    @property
    def classification_blocker(self) -> str:
        if not images_ready(self.needs) or self.needs.get("find-images", {}).get("result", "success") != "success":
            return "image prerequisites failed"
        if self.needs.get("kind-taskset-runs-e2e", {}).get("result") not in ("success", "failure"):
            return "the taskset jobs did not finish"
        return ""


#: The image build jobs; runs from before the split have one, ``build-images``.
IMAGE_JOBS = ("build-api-images", "build-task-images", "build-tooling-images")


def _image_jobs(needs: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    # Older workflow runs can still be classified through workflow_dispatch.
    return ("build-images",) if "build-images" in needs else IMAGE_JOBS


def images_ready(needs: Mapping[str, Mapping[str, Any]]) -> bool:
    """This run built the images, or skipped the build because ``find-images`` found them in GHCR."""
    results = [(needs.get(job) or {}).get("result") for job in _image_jobs(needs)]
    found = ((needs.get("find-images") or {}).get("outputs") or {}).get("found") == "true"
    return all(result == "success" for result in results) or (found and all(r == "skipped" for r in results))


def is_green(needs: Mapping[str, Mapping[str, Any]]) -> bool:
    """Every job succeeded, but for a build skipped for images already in GHCR."""
    image_jobs = _image_jobs(needs)
    jobs_green = all(job.get("result") == "success" for name, job in needs.items() if name not in image_jobs)
    return jobs_green and images_ready(needs)


def failure_stage(needs: Mapping[str, Mapping[str, Any]], junit: str) -> str:
    """The job that failed before the test, or the ``[stage]`` the test's own failure message names."""
    # A failed plan skips every job after it; name it, not the first skipped one.
    if "plan" in needs and needs["plan"].get("result") != "success":
        return "plan"
    if "find-images" in needs and needs["find-images"].get("result") != "success":
        return "find-images"
    if not images_ready(needs):
        return "build-images"
    if match := STAGE_IN_FAILURE.search(junit):
        return match.group(1)
    return "test" if junit else "setup"


@dataclass
class Row:
    """One kind cluster. Both pytest cases upload evidence into its artifact."""

    evidence: dict[str, Any] = field(default_factory=dict)
    junit: str = ""
    job: Mapping[str, Any] = field(default_factory=dict)

    @property
    def failed_step(self) -> Mapping[str, Any]:
        return next((s for s in self.job.get("steps", []) if s.get("conclusion") in FAILED_CONCLUSIONS), {})

    @property
    def discovery_failed(self) -> bool:
        return "failed_prerequisite" in self.junit and any(
            "test_1" in keys
            and case.find("failure") is not None
            and case.find("properties/property[@name='failed_prerequisite'][@value='workload_discovery']") is not None
            for keys, case in taskset_cases(self.junit)
        )

    @property
    def has_test_failure(self) -> bool:
        # A failed step can precede pytest. A fixture error or skip isn't a failed taskset check either.
        return self.job.get("conclusion") in (None, "failure") and any(
            case.find("failure") is not None for _, case in taskset_cases(self.junit)
        )

    @property
    def stage(self) -> str:
        if match := STAGE_IN_FAILURE.search(self.junit):
            return match.group(1)
        if "<failure" in self.junit:
            return "test"
        if TEARDOWN_ERROR.search(self.junit):
            return "teardown"
        if SETUP_ERROR.search(self.junit):
            return "setup"
        if "<error" in self.junit:
            return "test"
        if SKIPPED.search(self.junit) or "<skipped" in self.junit:
            return "skipped"
        if self.job.get("conclusion") in FAILED_CONCLUSIONS:
            if self.junit or self.failed_step.get("name") == "Finalize":
                return "job"
            return "test" if self.failed_step.get("name") == "Run taskset runs e2e" else "setup"
        return ""

    def logs(self, fallback: str) -> str:
        url = self.job.get("html_url") or fallback
        number = self.failed_step.get("number")
        return f"{url}#step:{number}:1" if number and url != fallback else url


def read_artifacts(root: Path, attempt: int = 1) -> dict[str, Row]:
    if not root.is_dir():
        return {}
    artifacts = {p.name: p for p in root.iterdir() if p.is_dir() and ROW_ARTIFACT.fullmatch(p.name)}
    if not artifacts:
        # A single match is extracted directly into root, even for a pattern download.
        markers = list(root.rglob("kind-taskset-runs-e2e-*.row"))
        if len(markers) == 1 and markers[0].is_file():
            artifacts[markers[0].stem] = root
    rows = {}
    for name, artifact in artifacts.items():
        match = ROW_ARTIFACT.fullmatch(name)
        if not match or match[2] != str(attempt):
            continue
        row = rows[match[1]] = Row()
        for path in sorted(artifact.rglob("*")):
            try:
                if path.name == "report-kubernetes-taskset-runs-e2e.xml":
                    row.junit = path.read_text(encoding="utf-8")
                elif EVIDENCE_NAME.fullmatch(path.name):
                    evidence = json.loads(path.read_text(encoding="utf-8"))
                    for key in (*SCENARIOS, "c3"):
                        if isinstance(evidence, dict) and isinstance(evidence.get(key), dict):
                            row.evidence[key] = evidence[key]
            except (OSError, ValueError):
                print(f"::warning::Unreadable taskset evidence for {match[1]}")
    return rows


def matrix(github: GitHub, run: Run, rows: dict[str, Row]) -> dict[str, Row]:
    outputs = run.needs.get("plan", {}).get("outputs", {})
    for auth in json.loads(outputs.get("auths") or "[]"):
        for exchange in ["false", "true"] if auth == "on" else ["false"]:
            for copy in json.loads(outputs.get("copies") or "[1]"):
                rows.setdefault(f"auth-{auth}-exchange-{exchange}-{copy}", Row())
    try:
        body = github("GET", f"repos/{run.repo}/actions/runs/{run.run_id}/jobs?per_page=100")
    except RuntimeError as exc:
        print(f"::warning::Could not list jobs; using artifact evidence and run links: {exc}")
        return rows
    for job in body.get("jobs", []) if isinstance(body, Mapping) else []:
        if match := E2E_JOB.fullmatch(job["name"]):
            rows.setdefault("-".join(match.groups()), Row()).job = job
    return rows


def taskset_cases(junit: str) -> Iterator[tuple[tuple[str, str], ET.Element]]:
    """Only these pytest cases exercise taskset runs. Ignore collection errors and incomplete XML."""
    try:
        suite = ET.fromstring(junit)
    except ET.ParseError:
        return
    for case in suite.iter("testcase"):
        name = case.get("name", "")
        if name == "test_taskset_run_on_kubernetes":
            yield ("test_1", "test_2"), case
        elif name == "test_taskset_run_cancel_paths":
            yield ("hold", "e1"), case


def scenario_results(row: Row, blocked: bool) -> dict[str, str]:
    """A terminal run phase alone doesn't prove the test's assertions passed."""
    # A fixture can fail for one pytest case after the other case has already run.
    setup_before_pytest = not row.junit and not row.evidence and row.stage == "setup"
    if blocked or row.job.get("conclusion") == "skipped" or setup_before_pytest:
        return dict.fromkeys(SCENARIOS, "Not run")
    results = dict.fromkeys(SCENARIOS, "Unknown")
    evidence = row.evidence
    for keys, case in taskset_cases(row.junit):
        if case.find("failure") is None and case.find("skipped") is None:
            error = case.find("error")
            if error is not None and not error.get("message", "").startswith("failed on teardown"):
                continue
            for key in keys:
                # pytest puts a teardown error on the successful testcase. A run ID alone isn't proof.
                step = evidence.get(key, {})
                completed = step.get("builds_unchanged" if key == "test_2" else "checks_passed") is True
                if results[key] == "Unknown" and step.get("run_id") and (error is None or completed):
                    results[key] = "Passed"
            continue
        failure = "Failed" if case.find("failure") is not None else "Skipped"
        if keys[0] == "test_1":
            if row.discovery_failed:
                results["test_1"] = results["test_2"] = "Not run"
                continue
            initial, reuse = evidence.get("test_1", {}), evidence.get("test_2", {})
            if initial.get("checks_passed") is False:
                results["test_1"] = "Failed"
            elif initial.get("skipped"):
                results["test_1"] = "Skipped"
            elif initial.get("checks_passed"):
                results["test_1"] = "Passed"
            elif initial and (not reuse.get("taskset_ref") or reuse.get("builds_unchanged")):
                results["test_1"] = failure
            if reuse.get("builds_unchanged"):
                results["test_2"] = "Passed"
            elif reuse.get("taskset_ref"):
                results["test_2"] = failure
            elif initial:
                results["test_2"] = "Not run"
        elif evidence.get("e1", {}).get("checks_passed") or "c3" in evidence:
            results["hold"], results["e1"] = failure, "Passed"
        elif "e1" in evidence:
            results["hold"], results["e1"] = "Not run", failure
        elif "hold" in evidence:
            results["hold"], results["e1"] = failure, "Not run"
    return results


def row_title(key: str, repeated: bool) -> str:
    _, auth, _, exchange, copy = key.split("-")
    title = f"Auth {auth.upper()} · Token exchange {'ON' if exchange == 'true' else 'OFF'}"
    return f"{title} · Repetition {copy}" if repeated else title


def diagnostic(junit: str, key: str) -> tuple[str, str]:
    """Expose only known assertion shapes, never arbitrary CLI stderr or exception text from artifacts."""
    messages = [
        node.get("message", "")
        for keys, case in taskset_cases(junit)
        if key in keys
        for node in case.findall("failure")
        if not re.fullmatch(r"contains \d+ failed subtests?", node.get("message", ""))
    ]
    message = (messages[-1] if key == "test_2" else messages[0]) if messages else ""
    stage = re.search(r"\[([a-z][a-z-]{0,31})\]", message)
    match = re.search(
        r"\[cancel\] (?:task Job [\w.-]+ is (?:failed|cancelled|succeeded) \((?:None|job_cancelled)\), "
        r"expected (?:failed|succeeded) \((?:None|job_cancelled)\)|"
        r"surviving task [\w.-]+: reward [\d.]+ with \d+ errored trials|"
        r"queued run is \w+, expected cancelled|a task Job was created for the queued run)|"
        r"\[dispatch\] run run-[\w-]+ still running after \d+ s|"
        r"\[image-build\] [\w.-]+: HTTP \d{3}|"
        r"\[reuse\] test_2 has no build after test_1",
        message,
    )
    return (stage[1] if stage else "test", match[0][:240] if match else "")


def render_row(run: Run, title: str, row: Row, blocked: bool) -> str:
    url = run.url(run.run_id)
    logs = row.logs(url)
    lines = [f"### {title}", "", "| Scenario | Description | Result | Run ID |", "|---|---|---|---|"]
    details = []
    for key, status in scenario_results(row, blocked).items():
        name, description = SCENARIOS[key]
        run_id = row.evidence.get(key, {}).get("run_id")
        if key == "hold" and not run_id:
            run_id = row.evidence.get("c3", {}).get("run_id")
        identifier = f"`{run_id}`" if re.fullmatch(r"run-[a-zA-Z0-9-]+", str(run_id)) else "—"
        if status in ("Failed", "Skipped"):
            result = f"❌ [{status}]({logs})"
            stage, error = diagnostic(row.junit, key)
            if status == "Skipped":
                stage = "skipped"
            actual = error.partition("] ")[2] or f"{status} during {stage}; see the linked logs."
            details.extend(
                [
                    "",
                    f"**❌ {name}**",
                    f"- **Stage:** `{stage}`",
                    f"- **Expected:** {description}",
                    f"- **Actual:** {actual}",
                    *([f"- **Error:** `AssertionError: {error}`"] if error else []),
                    f"- **Diagnostics:** [Job logs]({logs}) · [Workflow artifacts]({url}#artifacts)",
                ]
            )
        else:
            result = "✅ Passed" if status == "Passed" else f"⚪ {status}"
        lines.append(f"| {name} | {description} | {result} | {identifier} |")
    if row.discovery_failed:
        details.extend(["", f"❌ **Prerequisite failed:** Workload discovery · [View logs]({logs})"])
    if TEARDOWN_ERROR.search(row.junit):
        details.extend(["", f"❌ **Teardown failure:** [View logs]({logs})"])
    elif row.stage and not details:
        step = row.failed_step.get("name") or row.job.get("conclusion") or "See job logs"
        details.extend(["", f"❌ **{row.stage.capitalize()} failure:** {html.escape(step)} · [View logs]({logs})"])
    return "\n".join(lines + details)


def step_timings(rows: Mapping[str, Row]) -> tuple[list[str], bool]:
    """Return slow steps and whether every row timed both submission and execution for build and reuse."""
    slow = []
    complete = bool(rows)
    for row in rows.values():
        for step in ("test_1", "test_2"):
            evidence = row.evidence.get(step, {})
            caps = evidence.get("caps_s")
            durations = evidence.get("durations_s")
            if not isinstance(caps, dict) or not isinstance(durations, dict):
                complete = False
                continue
            for name in ("submit", "run"):
                seconds, cap = durations.get(name), caps.get(name)
                valid_duration = type(seconds) in (int, float) and 0 <= seconds < inf
                valid_cap = type(cap) in (int, float) and 0 < cap < inf
                if not (valid_duration and valid_cap):
                    complete = False
                elif seconds > SLOW_SHARE * cap:
                    slow.append(f"{step}.{name}: {seconds} of {cap} s")
    return slow, complete


@dataclass(frozen=True)
class Summary:
    markdown: str
    stage: str
    failures: list[tuple[str, str]]
    slow: list[str]
    total: int
    failed_test: tuple[str, str] | None = None
    timings_complete: bool = False
    unknown_count: int = 0
    has_taskset_results: bool = False


PENDING = "**Classification:** Pending — rerunning the same commit."
UNKNOWN_JOB = "**Unknown job:** "
NO_TEST_FAILURE = "no failed taskset test in this attempt's JUnit results"


def summarize(run: Run, rows: Mapping[str, Row], *, scheduled: bool) -> Summary:
    green = is_green(run.needs)
    stage = "" if green else failure_stage(run.needs, "")
    blocked = stage in ("plan", "find-images", "build-images")
    url = run.url(run.run_id)
    heading = "Nightly taskset E2E" if scheduled or run.classify_for else "Taskset E2E"
    sections = [
        f"## {heading} — {'Passed' if green else 'Failed'}",
        f"[Workflow run]({url}/attempts/{run.attempt}) · [Commit {run.source_sha[:7]}]({run.commit_url})",
    ]
    repeated = any(not key.endswith("-1") for key in rows)
    failures = []
    unknown = []
    failed_test = None
    for key, row in sorted(rows.items()):
        if green or blocked:
            continue
        if row.stage:
            if not failures:
                stage = row.stage
            detail = row.failed_step.get("name") or row.stage
            failure = (f"{row_title(key, repeated)} — {detail} [{row.stage}]", row.logs(url))
            failures.append(failure)
            # Setup can fail in one configuration while a real assertion fails in another.
            if run.classify_for and failed_test is None and row.has_test_failure:
                failed_test = failure
        elif not row.job.get("conclusion"):
            # Passing pytest does not establish that the job finished successfully.
            unknown.append(row_title(key, repeated))
    if scheduled and not run.classify_for and not green:
        sections.append(PENDING)
    slow, timings_complete = step_timings(rows) if green else ([], False)
    if slow:
        sections.append(f"Steps over {SLOW_SHARE:.0%} of their caps:\n" + "\n".join(f"- {item}" for item in slow))
    total = len(rows) if failures or unknown else 0
    if not green:
        if unknown and not failures:
            stage = "job"
        if not total:
            failures.append((stage, url))
        links = " · ".join(f"[{html.escape(name)}]({link})" for name, link in failures)
        sections.append("**Failure:** " + (links or "Failed job unidentified."))
        sections.extend(UNKNOWN_JOB + name for name in unknown)
    sections.extend(render_row(run, row_title(key, repeated), row, blocked) for key, row in sorted(rows.items()))
    return Summary(
        "\n\n".join(sections),
        stage,
        failures,
        slow,
        total,
        failed_test,
        timings_complete,
        unknown_count=len(unknown),
        has_taskset_results=any(any(taskset_cases(row.junit)) for row in rows.values()),
    )


def pages(github: GitHub, path: str) -> Iterator[dict[str, Any]]:
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        items = github("GET", f"{path}{separator}per_page=100&page={page}")
        yield from items
        if len(items) < 100:
            return
        page += 1


def marker(run: Run) -> str:
    return f"<!-- taskset-e2e:{run.classify_for or run.run_id} -->"


SLACK_READY = "<!-- taskset-ready:slack -->"
DISPATCH_READY = "<!-- taskset-ready:dispatch -->"


@dataclass
class Report:
    """An issue body or comment, with the labels of its parent issue."""

    number: int
    path: str
    body: str
    link: str
    labels: set[str] = field(default_factory=set)

    def edit(self, github: GitHub, body: str) -> None:
        github("PATCH", self.path, {"body": body})
        self.body = body

    def ensure_label(self, github: GitHub, repo: str, label: str) -> None:
        if label not in self.labels:
            github("POST", f"repos/{repo}/issues/{self.number}/labels", {"labels": [label]})
            self.labels.add(label)

    def send_once(self, github: GitHub, ready: str, send: Callable[[], None]) -> None:
        # The workflow serializes publishers and classifiers by ref. Remove permission to send *before* the request:
        # a crash or an ambiguous response must not cause another alert or classification run.
        if ready not in self.body:
            return
        before = self.body
        self.edit(github, before.replace(ready, ""))
        try:
            send()
        except Rejected:
            # A later dispatch edit must also preserve the rejected Slack send's marker.
            self.body = before
            try:
                self.edit(github, before)
            except RuntimeError:
                print(f"::warning::Retrying restoration of {ready} on {self.link}")
                self.edit(github, before)
            raise


def find_report(github: GitHub, run: Run, issues: Iterable[Mapping[str, Any]]) -> Report | None:
    """The first red owns the issue body. Later nights own individual comments, even after closure."""
    base = f"repos/{run.repo}/issues"
    for issue in issues:
        number = issue["number"]
        path = f"{base}/{number}"
        labels = {label["name"] for label in issue.get("labels", [])}
        if issue.get("user", {}).get("login") == "github-actions[bot]" and marker(run) in (issue.get("body") or ""):
            return Report(number, path, issue["body"], issue["html_url"], labels)
        if issue.get("comments"):
            for comment in pages(github, f"{path}/comments"):
                if comment["user"]["login"] == "github-actions[bot]" and marker(run) in (comment.get("body") or ""):
                    return Report(
                        number, f"{base}/comments/{comment['id']}", comment["body"], comment["html_url"], labels
                    )
    return None


def classify(github: GitHub, run: Run, summary: Summary) -> tuple[str, str]:
    """Return the action and the validated classification for the Actions summary."""

    def unclassified(reason: str, action: str = "unmatched") -> tuple[str, str]:
        print(f"::warning::Not classified: {reason}")
        return action, f"Not classified — {reason}"

    if not run.validated_commit:
        return unclassified("Plan did not validate the commit")
    issues = pages(github, f"repos/{run.repo}/issues?labels={LABEL}&state=all")
    target = find_report(github, run, issues)
    if not target:
        return unclassified("no matching nightly report")
    body = target.body
    original = github("GET", f"repos/{run.repo}/actions/runs/{run.classify_for}")
    if (
        original.get("event") != "schedule"
        or original.get("head_sha") != run.source_sha
        or original.get("path") != f".github/workflows/{WORKFLOW}"
        or run.commit_url not in body
    ):
        return unclassified("scheduled workflow or commit mismatch")
    if PENDING not in body:
        # A previous attempt may have saved the verdict but failed to apply its label.
        if stored := re.search(r"^\*\*Classification: (Flaky|Regression)\*\* — \[same-commit rerun\]", body, re.M):
            target.ensure_label(github, run.repo, stored[1].lower())
            return "duplicate", f"{stored[1]} (previously recorded)"
        return unclassified("unrecognized report format", "duplicate")
    if blocker := run.classification_blocker:
        return unclassified(blocker)
    if summary.stage and not summary.failed_test:
        return unclassified(NO_TEST_FAILURE)
    # A Report-only retry inherits the prior jobs' success but has no tests of its own.
    if run.attempt > 1 and not summary.has_taskset_results:
        return unclassified("no taskset results in this attempt")
    verdict = "Regression" if summary.stage else "Flaky"
    line = f"**Classification: {verdict}** — [same-commit rerun]({run.url(run.run_id)}/attempts/{run.attempt})"
    if summary.failed_test:
        name, logs = summary.failed_test
        line += f" failed at [{html.escape(name)}]({logs})."
    else:
        line += " passed."
    target.edit(github, body.replace(PENDING, line, 1))
    target.ensure_label(github, run.repo, verdict.lower())
    return "classified", verdict


def slack_message(run: Run, summary: Summary, issue_url: str) -> str:
    title = "Nightly E2E Evals taskset run failed"
    if summary.unknown_count:
        count = len(summary.failures)
        confirmed = "failed job unidentified"
        if count:
            confirmed = "1 confirmed failure" if count == 1 else f"{count} confirmed failures"
        jobs = "job" if summary.total == 1 else "jobs"
        title += f" — {confirmed}, {summary.unknown_count} unknown ({summary.total} {jobs})"
    elif summary.total:
        title += f" — {len(summary.failures)} of {summary.total} jobs"
    lines = [f":rotating_light: *{title}*", f"{html.escape(run.repo)} · <{run.commit_url}|{run.source_sha[:7]}>"]
    for name, link in summary.failures:
        label = name.replace("Set up the Authentik demo with taskset runs", "Authentik with taskset runs")
        lines.append(f"Failed job: <{link}|{html.escape(label)}>")
    lines.append(f"<{run.url(run.run_id)}|View run> · <{issue_url}|Test matrix and rerun verdict>")
    return "\n".join(lines)


def post_slack(webhook: str, text: str) -> None:
    if not webhook:
        raise Rejected("SLACK_ALERTS_WEBHOOK is required for scheduled failures")
    if not webhook.startswith("https://"):
        raise Rejected("SLACK_ALERTS_WEBHOOK must use HTTPS")
    try:
        request = Request(
            webhook, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"}
        )
        with urlopen(request, timeout=30) as response:
            if not 200 <= response.status < 300:
                raise http_failure(response.status, f"Slack webhook returned HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        raise http_failure(exc.code, f"Slack webhook returned HTTP {exc.code}") from None
    except http.client.InvalidURL:
        raise Rejected("SLACK_ALERTS_WEBHOOK is invalid") from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Slack delivery failed ({type(exc).__name__})") from None


def saved_failure(run: Run, body: str, stage: str) -> Summary:
    """Recover the original failure links, never the classifier's or a later attempt's jobs."""
    url = run.url(run.run_id)
    line = re.search(r"^\*\*Failure:\*\* (.+)$", body, re.M)
    failures = []
    if line:
        for name, link in re.findall(r"\[(.*?)\]\(([^)]*)\)", line[1]):
            if link == url or re.fullmatch(rf"{re.escape(url)}/job/\d+(?:#step:\d+:1)?", link):
                failures.append((html.unescape(name), link))
    unknown = body.count(f"\n{UNKNOWN_JOB}")
    total = body.count("\n### Auth ") if unknown or (failures and failures[0][0] != stage) else 0
    if not failures and not unknown:
        failures.append((stage, url))
    return Summary("", stage, failures, [], total, unknown_count=unknown)


def deliver_failure(
    github: GitHub, run: Run, summary: Summary | None, target: Report, notify: Callable[[str], None]
) -> None:
    """Resume only unfinished work on the original report, even when the retry itself is green."""
    stage = re.search(r"<!-- taskset-stage:([a-z-]+) -->", target.body)
    if not stage or run.commit_url not in target.body:
        return  # Never replay a legacy report or one for a different commit.

    def alert() -> None:
        original = summary or saved_failure(run, target.body, stage[1])
        notify(slack_message(run, original, target.link))

    def dispatch() -> None:
        github(
            "POST",
            f"repos/{run.repo}/actions/workflows/{WORKFLOW}/dispatches",
            {"ref": run.dispatch_ref, "inputs": {"classify_for": run.run_id, "source_sha": run.source_sha}},
        )

    try:
        target.send_once(github, SLACK_READY, alert)
    finally:
        try:
            target.ensure_label(github, run.repo, f"stage:{stage[1]}")
        finally:
            if PENDING in target.body:
                target.send_once(github, DISPATCH_READY, dispatch)


def publish(github: GitHub, run: Run, summary: Summary, notify: Callable[[str], None]) -> str:
    base = f"repos/{run.repo}/issues"
    # A rerun of a closed incident must not publish another failure on the newest open issue.
    state = "all" if run.attempt > 1 else "open"
    candidates = pages(github, f"{base}?labels={LABEL}&state={state}")
    if summary.stage or run.attempt > 1:
        # Reuse the fetched pages for publication only if the search exhausts them.
        search, candidates = tee(candidates)
        target = find_report(github, run, search)
        if target:
            deliver_failure(github, run, None, target, notify)
            return "duplicate"
    issues = [item for item in candidates if item["state"] == "open"]
    issue = issues[0]["number"] if issues else None
    if len(issues) > 1:
        others = ", ".join(f"#{other['number']}" for other in issues[1:])
        print(f"::warning::{len(issues)} open issues are labelled {LABEL}; reporting on #{issue}, not {others}")

    def comment(title: str, body: str) -> Report:
        if issue is not None:
            result = github("POST", f"{base}/{issue}/comments", {"body": body})
            return Report(issue, f"{base}/comments/{result['id']}", body, result["html_url"])
        result = github("POST", base, {"title": title, "body": body, "labels": [LABEL]})
        return Report(result["number"], f"{base}/{result['number']}", body, result["html_url"])

    if not summary.stage:
        if summary.slow:
            comment(SLOWING, summary.markdown)
            return "slow"
        if issue is None:
            return "none"
        if run.attempt > 1 and not summary.timings_complete:
            print(f"::warning::Incomplete timings on retry. Leaving issue #{issue} open.")
            return "none"
        comment(FAILING, f"Green again.\n\n{summary.markdown}")
        github("PATCH", f"{base}/{issue}", {"state": "closed"})
        return "closed"

    metadata = f"{marker(run)}\n<!-- taskset-stage:{summary.stage} -->\n{SLACK_READY}{DISPATCH_READY}\n"
    target = comment(FAILING, metadata + summary.markdown)
    deliver_failure(github, run, summary, target, notify)
    return "reported"


def main(
    env: Mapping[str, str] = os.environ, github: GitHub = gh_api, slack: Callable[[str, str], None] = post_slack
) -> int:
    if env.get("ACT"):
        github = dry_run_api
    scheduled = env.get("GITHUB_EVENT_NAME") == "schedule"
    classify_for = env.get("CLASSIFY_FOR", "")
    if classify_for and not re.fullmatch(r"[0-9]+", classify_for):
        raise ValueError("classify_for must be a numeric workflow run ID")
    run = Run(
        repo=env["GITHUB_REPOSITORY"],
        server_url=env.get("GITHUB_SERVER_URL", "https://github.com"),
        run_id=env["GITHUB_RUN_ID"],
        source_sha=env["SOURCE_SHA"],
        needs=json.loads(env["NEEDS_JSON"]),
        classify_for=classify_for,
        dispatch_ref=env.get("DISPATCH_REF") or "main",
        attempt=int(env.get("GITHUB_RUN_ATTEMPT", "1")),
    )
    rows = read_artifacts(Path(env["ARTIFACTS"]), run.attempt) if env.get("ARTIFACTS") else {}
    summary = summarize(run, matrix(github, run, rows), scheduled=scheduled)

    def append_summary(markdown: str) -> None:
        if path := env.get("GITHUB_STEP_SUMMARY"):
            with Path(path).open("a", encoding="utf-8") as output:
                print(markdown, file=output)

    append_summary(summary.markdown)
    if not scheduled and not classify_for:
        return 0

    def notify(text: str) -> None:
        if env.get("ACT"):
            print(f"[dry run] Slack: {text}")
        else:
            slack(env.get("SLACK_ALERTS_WEBHOOK", ""), text)

    if classify_for:
        action, verdict = classify(github, run, summary)
        append_summary(f"\n**Classification:** {verdict} · [Original run]({run.url(classify_for)})")
    else:
        action = publish(github, run, summary, notify)
    print(json.dumps({"action": action, "stage": summary.stage}))
    if scheduled and summary.stage:
        print(f"::error::nightly taskset runs e2e failed at [{summary.stage}]")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
