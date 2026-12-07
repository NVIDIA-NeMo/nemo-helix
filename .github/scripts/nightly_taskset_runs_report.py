# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The nightly taskset-runs e2e's report.

Keeps a single GitHub issue for the nightly test and posts each night's result there:

- Test failed -> open the issue, or comment on it if already open. Then rerun the same commit once: the rerun
  labels the failure ``flaky`` (passed this time) or ``regression`` (failed again).
- Test passed, but a step was slow -> comment on the issue, opening it if needed.
- Test passed -> comment "Green again" and close the issue; nothing to do if none is open.

A red report also lists each failed matrix row (auth, workload token exchange, copy) with its own stage, so a row
that stays red, such as one waiting on a bug fix, can't hide a new failure in another.

Reads the workflow's environment (``NEEDS_JSON``, ``SOURCE_SHA``, ``CLASSIFY_FOR``, ``ARTIFACTS`` and GitHub's
defaults) and calls the API through ``gh api``, which authenticates with ``GH_TOKEN``. Exits 1 on a red report.

Under nektos/act (``ACT`` set) it calls nothing: each call is printed and answered with a harmless stand-in, so
the report runs locally without a token or side effects.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

LABEL = "nightly-taskset-runs-e2e"
WORKFLOW = "nightly-taskset-runs-e2e.yaml"
SLOW_SHARE = 0.5  # a green run that used more than this share of a step's cap gets a warning
FAILING = "Nightly taskset runs e2e is failing"
SLOWING = "Nightly taskset runs e2e is slowing down"
EVIDENCE_NAME = re.compile(r"taskset-runs-e2e-[0-9a-f]{32}\.json$")
STAGE_IN_FAILURE = re.compile(r'<failure[^>]*message="[^"]*?\[([a-z][a-z-]*)\]')
#: A JUnit suite with skips: the workflow fails a row on any, since a skipped step is a check that didn't run.
SKIPPED = re.compile(r'\bskipped="[1-9][0-9]*"')
#: The e2e matrix job's name (``kind-taskset-runs-e2e`` in the workflow); its row matches the artifact name.
E2E_JOB = re.compile(r"^Kind taskset runs e2e \((?P<auth>[^,]+), (?P<exchange>[^,]+), (?P<copy>[^)]+)\)$")
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out"})
ROW_ARTIFACT = re.compile(r"^kind-taskset-runs-e2e-(?P<row>.+)-kubernetes-artifacts$")


class GitHub(Protocol):
    def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any: ...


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
        raise RuntimeError(f"gh api {method} {path} exited {out.returncode}: {out.stderr.strip()}")
    return json.loads(out.stdout) if out.stdout.strip() else None


def dry_run_api(method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
    """Print the call instead of making it: no open issue, and a created issue is number 0."""
    print(f"[dry run] {method} {path}" + (f" {json.dumps(body)}" if body is not None else ""))
    if method == "GET":
        return []
    return {"number": 0} if method == "POST" and path.endswith("/issues") else None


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

    def url(self, run_id: str) -> str:
        return f"{self.server_url}/{self.repo}/actions/runs/{run_id}"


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


def failed_rows(rows: Mapping[str, str | None], failed_jobs: Collection[str] = ()) -> list[str]:
    """``<row>: [<stage>]`` for each row whose JUnit failed or skipped a test, or that has none (it failed before
    pytest, or uploaded nothing). A row in ``failed_jobs`` whose JUnit passed failed after pytest: ``[job]``."""
    failed = []
    for row, junit in sorted(rows.items()):
        if junit is None:
            failed.append(f"{row}: [setup]")
        elif match := STAGE_IN_FAILURE.search(junit):
            failed.append(f"{row}: [{match.group(1)}]")
        elif "<failure" in junit or "<error" in junit:
            failed.append(f"{row}: [test]")
        elif SKIPPED.search(junit):
            failed.append(f"{row}: [skipped]")
        elif row in failed_jobs:
            failed.append(f"{row}: [job]")
    return failed


def failed_job_rows(github: GitHub, run: Run) -> list[str]:
    """The rows whose e2e matrix job failed, from the run's jobs: a row that failed early may upload no artifact.

    Only adds detail to a red report, so a failed lookup is a warning and the report goes out without it.
    """
    try:
        body = github("GET", f"repos/{run.repo}/actions/runs/{run.run_id}/jobs?per_page=100")
    except RuntimeError as exc:
        print(f"::warning::couldn't list this run's jobs, so rows without artifacts aren't listed: {exc}")
        return []
    jobs = body.get("jobs", []) if isinstance(body, Mapping) else []
    return sorted(
        f"auth-{m['auth'].removeprefix('auth-')}-exchange-{m['exchange'].removeprefix('exchange-')}-{m['copy']}"
        for job in jobs
        if job.get("conclusion") in FAILED_CONCLUSIONS and (m := E2E_JOB.match(job.get("name", "")))
    )


def run_ids(evidence: Sequence[Mapping[str, Any]]) -> list[str]:
    return [e[step]["run_id"] for e in evidence for step in ("test_1", "test_2") if (e.get(step) or {}).get("run_id")]


def slow_steps(evidence: Sequence[Mapping[str, Any]]) -> list[str]:
    """Steps of green runs that used more than SLOW_SHARE of their cap: ``test_1.run: 610 of 900 s``."""
    slow = []
    for e in evidence:
        for step in ("test_1", "test_2"):
            caps = (e.get(step) or {}).get("caps_s") or {}
            for name, seconds in ((e.get(step) or {}).get("durations_s") or {}).items():
                if caps.get(name) and seconds > SLOW_SHARE * caps[name]:
                    slow.append(f"{step}.{name}: {seconds} of {caps[name]} s")
    return slow


def report(
    github: GitHub,
    run: Run,
    evidence: Sequence[Mapping[str, Any]],
    junit: str,
    rows: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """File this run's outcome on the tracking issue; returns what it did.

    ``rows`` maps each matrix row to its own JUnit (None without one), for the failed-rows line.
    """
    green = is_green(run.needs)
    stage = None if green else failure_stage(run.needs, junit)
    if green:
        failed = []
    else:  # every failed matrix job counts, with or without an artifact
        failed_jobs = failed_job_rows(github, run)
        failed = failed_rows({**{row: None for row in failed_jobs}, **(rows or {})}, failed_jobs)
    ids = run_ids(evidence)
    facts = "\n".join(
        [f"Run: {run.url(run.run_id)}", f"Commit: {run.source_sha}"]
        + ([f"Stage: `[{stage}]`"] if stage else [])
        + ([f"Failed rows: {'; '.join(f'`{r}`' for r in failed)}"] if failed else [])
        + ([f"Taskset runs: {', '.join(ids)}"] if ids else [])
    )
    issues = github("GET", f"repos/{run.repo}/issues?labels={LABEL}&state=open&per_page=10") or []
    issue = issues[0]["number"] if issues else None  # the newest: the API lists newest first
    if len(issues) > 1:
        others = ", ".join(f"#{other['number']}" for other in issues[1:])
        print(f"::warning::{len(issues)} open issues are labelled {LABEL}; reporting on #{issue}, not {others}")

    def comment(title: str, body: str) -> int:
        """Comment on the open issue, or open one; returns its number."""
        if issue is not None:
            github("POST", f"repos/{run.repo}/issues/{issue}/comments", {"body": body})
            return issue
        return github("POST", f"repos/{run.repo}/issues", {"title": title, "body": body, "labels": [LABEL]})["number"]

    def label(number: int, labels: list[str]) -> None:
        github("POST", f"repos/{run.repo}/issues/{number}/labels", {"labels": labels})

    if run.classify_for:
        # The second run only labels the first red; it never closes the issue.
        verdict = "flaky" if green else "regression"
        again = "passed" if green else "failed"
        target = comment(
            FAILING,
            f"Classification of {run.url(run.classify_for)}: **{verdict}** (the same commit {again} again).\n\n{facts}",
        )
        label(target, [verdict])
        return {"action": "classified", "verdict": verdict}

    if green:
        if slow := slow_steps(evidence):
            # Still needs attention before it becomes a timeout: keep (or open) the issue rather than closing it.
            listed = "\n".join(f"- {s}" for s in slow)
            share = f"{SLOW_SHARE:.0%}"
            comment(SLOWING, f"Green, but steps used more than {share} of their caps:\n\n{listed}\n\n{facts}")
            return {"action": "slow", "slow": slow}
        if issue is None:
            return {"action": "none"}
        github("POST", f"repos/{run.repo}/issues/{issue}/comments", {"body": f"Green again.\n\n{facts}"})
        github("PATCH", f"repos/{run.repo}/issues/{issue}", {"state": "closed"})
        return {"action": "closed"}

    target = comment(FAILING, f"Red.\n\n{facts}")
    label(target, [f"stage:{stage}"])
    # One more run of the same commit decides flaky or regression; the red above stands either way.
    github(
        "POST",
        f"repos/{run.repo}/actions/workflows/{WORKFLOW}/dispatches",
        {"ref": run.dispatch_ref, "inputs": {"classify_for": run.run_id, "source_sha": run.source_sha}},
    )
    return {"action": "reported", "stage": stage}


def read_artifacts(root: Path) -> tuple[list[dict[str, Any]], str, dict[str, str | None]]:
    """The evidence JSONs, the JUnit XML concatenated, and each row's own JUnit under ``root``.

    Each artifact is a directory of ``root``, named for its matrix row; a row without JUnit maps to None. All empty
    when ``root`` doesn't exist.
    """
    files = sorted(path for path in root.rglob("*") if path.is_file()) if root.is_dir() else []
    evidence = [json.loads(path.read_text(encoding="utf-8")) for path in files if EVIDENCE_NAME.search(path.name)]
    junit = "\n".join(path.read_text(encoding="utf-8") for path in files if path.suffix == ".xml")
    rows: dict[str, str | None] = {}
    for artifact in sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []:
        if match := ROW_ARTIFACT.match(artifact.name):
            xml = [
                path.read_text(encoding="utf-8") for path in files if path.suffix == ".xml" and artifact in path.parents
            ]
            rows[match.group("row")] = "\n".join(xml) if xml else None
    return evidence, junit, rows


def main(env: Mapping[str, str] = os.environ, github: GitHub | None = None) -> int:
    github = github or (dry_run_api if env.get("ACT") else gh_api)
    run = Run(
        repo=env["GITHUB_REPOSITORY"],
        server_url=env.get("GITHUB_SERVER_URL", "https://github.com"),
        run_id=env["GITHUB_RUN_ID"],
        source_sha=env["SOURCE_SHA"],
        needs=json.loads(env["NEEDS_JSON"]),
        classify_for=env.get("CLASSIFY_FOR", ""),
        dispatch_ref=env.get("DISPATCH_REF") or "main",
    )
    evidence, junit, rows = read_artifacts(Path(env["ARTIFACTS"])) if env.get("ARTIFACTS") else ([], "", {})
    outcome = report(github, run, evidence, junit, rows)
    print(json.dumps(outcome))
    if outcome["action"] == "reported":
        print(f"::error::nightly taskset runs e2e failed at [{outcome['stage']}]")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
