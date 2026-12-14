# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Manual, test-branch-only delivery of the real taskset report to the Slack testing webhook."""

import json
import os
from pathlib import Path

import nightly_taskset_runs_report as report


def main() -> None:
    env = os.environ
    if (
        env["GITHUB_EVENT_NAME"] != "workflow_dispatch"
        or env["GITHUB_REF_NAME"] != "taskset-alert-smoke/ngoncharenko"
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["SOURCE_SHA"] != env["GITHUB_SHA"]
    ):
        raise RuntimeError("This preview requires a first manual attempt on the isolated test branch")

    run = report.Run(
        repo=env["GITHUB_REPOSITORY"],
        server_url=env["GITHUB_SERVER_URL"],
        run_id=env["GITHUB_RUN_ID"],
        source_sha=env["SOURCE_SHA"],
        needs=json.loads(env["NEEDS_JSON"]),
    )
    rows = report.matrix(report.gh_api, run, report.read_artifacts(Path(env["ARTIFACTS"])))
    summary = report.summarize(run, rows, scheduled=False)
    note = "[TEST] Injected failure — no action required"
    Path(env["GITHUB_STEP_SUMMARY"]).write_text(f"**{note}**\n\n{summary.markdown}\n", encoding="utf-8")

    target = "auth-on-exchange-true-1"
    if set(rows) != {"auth-off-exchange-false-1", "auth-on-exchange-false-1", target}:
        raise RuntimeError("Unexpected test matrix")
    for key, row in rows.items():
        expected = dict.fromkeys(report.SCENARIOS, "Passed")
        if key == target:
            expected["hold"] = "Failed"
        if report.scenario_results(row, False) != expected:
            raise RuntimeError(f"Unexpected scenario results for {key}")
    if (
        "intentional taskset alert smoke test" not in rows[target].junit
        or summary.stage != "cancel"
        or len(summary.failures) != 1
        or "#step:" not in summary.failures[0][1]
    ):
        raise RuntimeError("Missing the isolated cancellation failure or its step link")
    # The test run owns its matrix. Never create a tracking issue or dispatch a production classifier.
    message = report.slack_message(run, summary, f"{run.url(run.run_id)}#artifacts")
    message = message.replace("|View run>", "|View run and test matrix>").replace(
        "|Test matrix and rerun verdict>", "|Artifacts>"
    )
    report.post_slack(env["SLACK_TESTING_WEBHOOK"], f"*{note}*\n{message}")
    print("Verified 11 passed scenarios and the injected cancellation failure. Testing webhook accepted one alert.")


if __name__ == "__main__":
    main()
