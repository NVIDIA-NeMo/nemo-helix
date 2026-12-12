# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One-shot review on a disposable branch. Use real job results, never the nightly tracking issue."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import nightly_taskset_runs_report as report

BRANCH = "taskset-cancel-preview/ngoncharenko"
TITLE = "[TEST] Taskset cancellation fault — "
NOTE = "**[TEST] Intentional wrong answer on Auth ON · Token exchange ON. No action required.**"


def main() -> None:
    env = os.environ
    if (
        env["GITHUB_REF_NAME"] != BRANCH
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["GITHUB_EVENT_NAME"] != "workflow_dispatch"
        or env["SOURCE_SHA"] != env["GITHUB_SHA"]
    ):
        raise RuntimeError("Not the isolated manual preview")
    run = report.Run(
        repo=env["GITHUB_REPOSITORY"],
        server_url=env["GITHUB_SERVER_URL"],
        run_id=env["GITHUB_RUN_ID"],
        source_sha=env["SOURCE_SHA"],
        needs=json.loads(env["NEEDS_JSON"]),
        classify_for=env["CLASSIFY_FOR"],
    )
    rows = report.matrix(report.gh_api, run, report.read_artifacts(Path(env["ARTIFACTS"])))
    summary = report.summarize(run, rows, scheduled=not run.classify_for)
    markdown = f"{NOTE}\n\n{summary.markdown}"
    Path(env["GITHUB_STEP_SUMMARY"]).write_text(markdown + "\n", encoding="utf-8")
    # Do not notify the channel about an unrelated failure or incomplete evidence.
    if set(rows) != {"auth-off-exchange-false-1", "auth-on-exchange-false-1", "auth-on-exchange-true-1"}:
        raise RuntimeError("Unexpected matrix")
    for key, row in rows.items():
        expected = dict.fromkeys(report.SCENARIOS, "Passed")
        if key == "auth-on-exchange-true-1":
            expected["hold"] = "Failed"
        if report.scenario_results(row, False) != expected:
            raise RuntimeError(f"Unexpected result for {key}, see the Actions summary")
    if summary.stage != "cancel" or len(summary.failures) != 1 or "reward 0" not in markdown:
        raise RuntimeError("Missing the intended cancellation assertion")
    base = f"repos/{run.repo}/issues"
    if not run.classify_for:
        if env["TEST_ISSUE"] or not env["SLACK_ALERTS_WEBHOOK"]:
            raise RuntimeError("Invalid first-run configuration")
        issue = report.gh_api("POST", base, {"title": TITLE + run.run_id, "body": markdown})
        print(issue["html_url"])
        message = report.slack_message(run, summary, issue["html_url"])
        report.post_slack(env["SLACK_ALERTS_WEBHOOK"], f"*[TEST] Injected failure — no action required*\n{message}")
        return

    if not run.classify_for.isdecimal() or not env["TEST_ISSUE"].isdecimal():
        raise ValueError("Expected numeric preview IDs")
    number = int(env["TEST_ISSUE"])
    issue_path = f"{base}/{number}"
    issue = report.gh_api("GET", issue_path)
    if (
        issue["title"] != TITLE + run.classify_for
        or issue["user"]["login"] != "github-actions[bot]"
        or issue["labels"]
        or not issue["body"].startswith(NOTE)
        or run.url(run.classify_for) not in issue["body"]
    ):
        raise RuntimeError("Not the isolated test issue")

    def preview_api(method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        if method == "GET" and path == f"repos/{run.repo}/actions/runs/{run.classify_for}":
            original = report.gh_api(method, path)
            if (
                original["head_branch"] != BRANCH
                or original["event"] != "workflow_dispatch"
                or original["conclusion"] != "failure"
                or original["head_sha"] != run.source_sha
            ):
                raise RuntimeError("Not a failed preview of the same revision")
            # Only the trigger differs from a nightly. Keep the actual SHA, workflow and links.
            return {**original, "event": "schedule"}
        if method == "PATCH" and path == issue_path:
            return report.gh_api(method, path, body)
        if method == "POST" and path == f"{issue_path}/labels":
            return None  # never add production labels
        raise RuntimeError("Unexpected test write")

    if report.classify(preview_api, run, summary, (number, issue_path, issue["body"])) != "classified":
        raise RuntimeError("Classification did not update the preview")
    print(issue["html_url"])


if __name__ == "__main__":
    main()
