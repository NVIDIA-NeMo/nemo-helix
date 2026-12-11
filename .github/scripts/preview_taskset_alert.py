# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Temporary branch review. One isolated issue, one Slack send and no workflow dispatch."""

import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import nightly_taskset_runs_report as reporter


def main() -> None:
    if (
        os.environ["GITHUB_REF"] != "refs/heads/aalgo-1541-e2e-alerts/ngoncharenko"
        or os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch"
        or os.environ["GITHUB_RUN_ATTEMPT"] != "1"
        or not os.environ.get("SLACK_ALERTS_WEBHOOK")
    ):
        raise RuntimeError("Preview requires the review branch, first manual attempt and configured webhook")
    run = reporter.Run(
        repo=os.environ["GITHUB_REPOSITORY"],
        server_url=os.environ["GITHUB_SERVER_URL"],
        run_id=os.environ["GITHUB_RUN_ID"],
        source_sha=os.environ["GITHUB_SHA"],
        needs={"build-images": {"result": "success"}, "kind-taskset-runs-e2e": {"result": "failure"}},
    )
    rows = reporter.matrix(reporter.gh_api, run, {})
    if len(rows) != 3 or rows["auth-on-exchange-true-1"].stage != "setup":
        raise RuntimeError("Expected the three preview jobs and simulated setup failure")
    for key, row in rows.items():
        if key == "auth-on-exchange-true-1":
            continue
        if row.job["conclusion"] != "success":
            raise RuntimeError("The passing fixture job did not finish successfully")
        row.junit = (
            '<testsuite skipped="0"><testcase name="test_taskset_run_on_kubernetes"/>'
            '<testcase name="test_taskset_run_cancel_paths"/></testsuite>'
        )
        row.evidence = {
            step: {"run_id": f"run-demo-{key.split('-')[1]}-{i}"} for i, step in enumerate(reporter.SCENARIOS, 1)
        }

    summary = reporter.summarize(run, rows, scheduled=True)
    note = "**[TEST] Simulated setup failure and classification for design review. No action required.**"
    markdown = f"{note}\n\n{summary.markdown}"
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(markdown + "\n", encoding="utf-8")
    base = f"repos/{run.repo}/issues"
    issue = reporter.gh_api(
        "POST",
        base,
        {"title": f"[TEST] Taskset E2E alert preview — {run.run_id}", "body": markdown},
    )
    print(issue["html_url"])
    message = reporter.slack_message(run, summary, issue["html_url"])
    reporter.post_slack(os.environ["SLACK_ALERTS_WEBHOOK"], f"*[TEST] Simulation — no action required*\n{message}")

    # The test run stands in for the classification rerun. Only the new test issue may be edited.
    issue_path = f"{base}/{issue['number']}"

    def preview_api(method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        if method == "GET" and path == f"repos/{run.repo}/actions/runs/{run.run_id}":
            return {"event": "schedule", "head_sha": run.source_sha, "path": f".github/workflows/{reporter.WORKFLOW}"}
        if method == "PATCH" and path == issue_path:
            return reporter.gh_api(method, path, body)
        if method == "POST" and path == f"{issue_path}/labels":
            return None
        raise RuntimeError("Unexpected preview operation")

    target = (issue["number"], issue_path, markdown)
    result = reporter.classify(preview_api, replace(run, classify_for=run.run_id), summary, target)
    if result != "classified":
        raise RuntimeError("The mock classification did not update the test issue")
    print("Simulated classification updated the same issue.")


if __name__ == "__main__":
    main()
