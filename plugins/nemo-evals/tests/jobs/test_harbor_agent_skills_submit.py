# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submitting a run that gives a built-in Harbor agent skills, through the real job route.

The Agents, Files, Entities and Jobs services run in process, so these cover what the mocked tests in
``test_harbor_agent_skills.py`` can't: a registered Skill read from the entity store, and the skills'
files copied between real FileSets.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from nemo_agents_plugin.service import AgentsService
from nemo_evals.jobs.agent_spec import HarborBuiltinAgentSource, HarborRunnerTarget
from nemo_evals.service import EvaluatorPluginService
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import CreateSkillRequest, FilesetSkillSource
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nhx.core.entities.service import EntitiesService
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client
from nhx_evals_sdk import ExactMatchMetric

_JOBS = "/apis/evals/v2/workspaces/default/agent-evaluate/jobs"
_SKILL_FILES = {
    "code-review/SKILL.md": b"---\nname: code-review\n---\nReview the diff.\n",
    "code-review/scripts/lint.sh": b"#!/bin/sh\nexit 0\n",
    "triage/SKILL.md": b"---\nname: triage\n---\nTriage the issue.\n",
    "README.md": b"Not part of any skill.\n",
}


class _EvalsService(NemoServiceAdapter):
    __test__ = False

    def __init__(self) -> None:
        super().__init__(EvaluatorPluginService())


class _AgentsService(NemoServiceAdapter):
    __test__ = False

    def __init__(self) -> None:
        super().__init__(AgentsService())


@pytest.fixture
def ctx(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ClientContext]:
    """A platform with a `review-skills` FileSet and registered Skills that point into it.

    `reviewer` and `triage` each name a folder that is a skill. `docs` names a folder with no `SKILL.md`, and
    `upcoming` names a FileSet that doesn't exist yet: a Skill may be registered before its files are
    uploaded, so creating one doesn't read its source, and submitting does.
    """
    # A Harbor job runs as a host subprocess. Its staging step is compiled for `cpu/default`, which Jobs
    # runs as a subprocess too where that executor is configured, as it is here.
    monkeypatch.setattr(
        "nhx.core.jobs.api.v2.jobs.endpoints.configured_subprocess_translation_profiles", lambda: {"default"}
    )
    with create_test_client(
        _EvalsService,
        _AgentsService,
        EntitiesService,
        FilesService,
        JobsService,
        client_type=ClientContext,
        tmp_dir=tmp_path,
        workspace="default",
        projects=[],
    ) as ctx:
        files = FilesClient.from_client(ctx.client)
        files.create_fileset(workspace="default", body=CreateFilesetRequest(name="review-skills"))
        for path, content in _SKILL_FILES.items():
            files.upload_file(workspace="default", name="review-skills", path=path, content=content)
        agents = AgentsClient.from_client(ctx.client)
        for name, source in {
            "reviewer": FilesetSkillSource(fileset="review-skills", path="code-review"),
            "triage": FilesetSkillSource(fileset="review-skills", path="triage"),
            "docs": FilesetSkillSource(fileset="review-skills", path="docs"),
            "upcoming": FilesetSkillSource(fileset="upcoming-skills"),
        }.items():
            agents.create_skill(workspace="default", body=CreateSkillRequest(name=name, source=source))
        yield ctx


def _body(skills: list[dict[str, Any]]) -> dict[str, Any]:
    metric = bundle_metric(
        ExactMatchMetric(reference="{{reference.expected}}", candidate="{{sample.output_text}}"),
        InlineMetricBundlePackager(),
    ).model_dump(mode="json")
    task = {"id": "t", "intent": "x", "inputs": {"instruction": "hi"}, "metrics": [metric]}
    target = {"kind": "harbor", "source": {"name": "codex", "skills": skills}}
    return {"spec": {"tasks": [task], "target": target}, "profile": "default"}


def _source(ctx: ClientContext, job_name: str) -> HarborBuiltinAgentSource:
    job = ctx.test_client.get(f"{_JOBS}/{job_name}").raise_for_status().json()
    # The stored spec keeps the target and holds the tasks in a file, so it isn't a whole AgentEvalSpec.
    target = HarborRunnerTarget.model_validate(job["spec"]["target"])
    assert isinstance(target.source, HarborBuiltinAgentSource)
    return target.source


def _fileset_names(ctx: ClientContext) -> set[str]:
    filesets = FilesClient.from_client(ctx.client).list_filesets(workspace="default")
    return {fileset.name for fileset in filesets.page().items}


def _paths(ctx: ClientContext, fileset: str) -> list[str]:
    listing = FilesClient.from_client(ctx.client).list_files(workspace="default", name=fileset).data()
    return sorted(item.path.strip("/") for item in listing.data)


def test_a_submitted_job_carries_a_copy_of_the_skills_it_names(ctx: ClientContext) -> None:
    response = ctx.test_client.post(_JOBS, json=_body([{"skill": "reviewer"}, {"skill": "default/triage"}]))

    assert response.status_code < 300, response.text
    source = _source(ctx, response.json()["name"])
    reviewer, triage = (skill.model_dump(mode="json") for skill in source.skills)
    # Each Skill is recorded with where its files lived; the copy is named after the Skill.
    assert reviewer["skill"] == "default/reviewer"
    assert reviewer["source"] == {"fileset": "default/review-skills", "path": "code-review"}
    assert triage["source"] == {"fileset": "default/review-skills", "path": "triage"}
    assert len(reviewer["digest"]) == 64 and len(triage["digest"]) == 64 and reviewer["digest"] != triage["digest"]
    assert source.files is not None and source.fileset_id is not None
    workspace, _, copy = source.files.root.partition("/")
    assert workspace == "default" and copy.startswith("agent-files-")
    assert _paths(ctx, copy) == ["reviewer/SKILL.md", "reviewer/scripts/lint.sh", "triage/SKILL.md"]
    copied = ctx.test_client.get(f"/apis/files/v2/workspaces/default/filesets/{copy}/-/reviewer/SKILL.md")
    assert copied.raise_for_status().content == _SKILL_FILES["code-review/SKILL.md"]


def test_a_dry_run_checks_the_skills_and_copies_nothing(ctx: ClientContext) -> None:
    before = _fileset_names(ctx)

    passed = ctx.test_client.post(_JOBS, params={"dry_run": "true"}, json=_body([{"skill": "reviewer"}]))
    missing = ctx.test_client.post(_JOBS, params={"dry_run": "true"}, json=_body([{"skill": "absent"}]))
    no_skill_file = ctx.test_client.post(_JOBS, params={"dry_run": "true"}, json=_body([{"skill": "docs"}]))

    # The skills pass. On a machine without Docker the platform has no `cpu/default` executor, and a dry run's
    # own profile check doesn't know Jobs runs the staging step as a subprocess here, so it may report that one.
    failed = (
        []
        if passed.status_code < 300
        else [check["name"] for check in passed.json()["detail"]["checks"] if not check["passed"]]
    )
    assert failed in ([], ["execution profile"])
    assert missing.status_code == 422 and "skill default/absent does not exist" in missing.text
    assert no_skill_file.status_code == 422 and "holds no `docs/SKILL.md`" in no_skill_file.text
    assert _fileset_names(ctx) == before


def test_a_refused_submission_leaves_no_copy_behind(ctx: ClientContext) -> None:
    before = _fileset_names(ctx)

    # The first skill is fine; the second Skill's FileSet doesn't exist yet.
    response = ctx.test_client.post(_JOBS, json=_body([{"skill": "reviewer"}, {"skill": "upcoming"}]))

    assert response.status_code == 422, response.text
    assert "skills FileSet default/upcoming-skills does not exist" in response.text
    assert _fileset_names(ctx) == before


def test_a_job_the_jobs_service_refuses_leaves_no_copy_behind(ctx: ClientContext) -> None:
    body = {**_body([{"skill": "reviewer"}]), "name": "skills-run"}
    ctx.test_client.post(_JOBS, json=body).raise_for_status()
    after_first = _fileset_names(ctx)

    # The name is taken. The copy is taken before Jobs is asked, so the refusal has to delete it again.
    refused = ctx.test_client.post(_JOBS, json=body)

    assert refused.status_code == 409, refused.text
    assert _fileset_names(ctx) == after_first


def test_a_skill_registered_before_its_files_exist_is_usable_once_they_do(ctx: ClientContext) -> None:
    refused = ctx.test_client.post(_JOBS, json=_body([{"skill": "upcoming"}]))
    assert refused.status_code == 422 and "does not exist" in refused.text

    # The files arrive after the Skill that points to them. The Skill isn't touched.
    files = FilesClient.from_client(ctx.client)
    files.create_fileset(workspace="default", body=CreateFilesetRequest(name="upcoming-skills"))
    files.upload_file(workspace="default", name="upcoming-skills", path="SKILL.md", content=b"Now it exists.\n")

    accepted = ctx.test_client.post(_JOBS, json=_body([{"skill": "upcoming"}]))

    assert accepted.status_code == 201, accepted.text
    source = _source(ctx, accepted.json()["name"])
    assert source.files is not None
    assert _paths(ctx, source.files.root.partition("/")[2]) == ["upcoming/SKILL.md"]
