# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_evals.result_refs import ref_refusal
from nemo_helix_plugin.jobs.providers import ContainerSpec, CPUExecutionProvider
from nemo_helix_plugin.jobs.spec import HelixJobSpec, HelixJobStepSpec
from nemo_helix_plugin.jobs.types import HelixJobResponse, HelixJobStatus

NAME = "agent-eval-results"


def job(*, output_location: str | None = None, attempt_id: str | None = "att-2") -> HelixJobResponse:
    return HelixJobResponse(
        id="job-id",
        attempt_id=attempt_id,
        name="eval-7",
        workspace="ws",
        source="nemo-evals.agent-evaluate",
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="run", executor=CPUExecutionProvider(container=ContainerSpec(image="img")))]
        ),
        fileset=output_location or "job-fileset-eval-7",
        output_location=output_location,
        status=HelixJobStatus.ACTIVE,
    )


@pytest.mark.parametrize(
    "ref",
    [
        "ws/job-fileset-eval-7#results/att-2/agent-eval-results",
        "ws/job-fileset-eval-7#results/att-2/agent-eval-results/",
        "fileset://ws/job-fileset-eval-7#results/att-2/agent-eval-results",
    ],
)
def test_the_jobs_own_result_from_its_current_attempt_is_accepted(ref):
    assert ref_refusal(job(), ref, NAME, "ws") is None


@pytest.mark.parametrize(
    ("ref", "refusal"),
    [
        ("other/job-fileset-eval-7#results/att-2/agent-eval-results", "foreign_result"),
        ("ws/another-fileset#results/att-2/agent-eval-results", "foreign_result"),
        ("ws/job-fileset-eval-7#results/att-1/agent-eval-results", "foreign_result"),
        ("ws/job-fileset-eval-7#results/att-2/evaluation-results", "foreign_result"),
        ("ws/job-fileset-eval-7#prefix/results/att-2/agent-eval-results", "foreign_result"),
        ("ws/job-fileset-eval-7#results/att-2/agent-eval-results/nested", "foreign_result"),
        ("job-fileset-eval-7#results/att-2/agent-eval-results", "invalid_result"),
        ("", "invalid_result"),
    ],
    ids=[
        "another workspace",
        "another fileset",
        "earlier attempt",
        "another result name",
        "path prefix",
        "path suffix",
        "no workspace",
        "empty",
    ],
)
def test_anything_else_is_refused(ref, refusal):
    assert ref_refusal(job(), ref, NAME, "ws") == refusal


def test_a_job_without_an_attempt_has_no_own_result():
    assert ref_refusal(job(attempt_id=None), "ws/job-fileset-eval-7#results/None/agent-eval-results", NAME, "ws")


def test_with_an_output_location_the_result_nests_under_the_jobs_folder():
    chosen = job(output_location="chosen")
    assert ref_refusal(chosen, "ws/chosen#jobs/eval-7/results/att-2/agent-eval-results", NAME, "ws") is None
    assert ref_refusal(chosen, "ws/chosen#results/att-2/agent-eval-results", NAME, "ws") == "foreign_result"
    assert ref_refusal(chosen, "ws/chosen#jobs/eval-8/results/att-2/agent-eval-results", NAME, "ws") == (
        "foreign_result"
    )
