# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MCP servers and skills a run gives a built-in Harbor agent, from the request to Harbor's agent config."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_evals._fileset_receipt import FilesetReceipt
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.jobs.agent_compiler import compile_agent_eval_job
from nemo_evals.jobs.agent_evaluate import AgentEvalJob
from nemo_evals.jobs.agent_spec import (
    AgentEvalInputSpec,
    AgentEvalSpec,
    HarborBuiltinAgentSource,
    HarborRunnerTarget,
    agent_files,
    agent_files_receipt,
)
from nemo_evals.jobs.environment_stage import ENVIRONMENT_STORAGE_DIR
from nemo_evals.jobs.harbor_agent_skills import (
    require_tasks_take_run_skills,
    resolve_harbor_agent_skills,
    take_harbor_agent_skills_snapshot,
)
from nemo_evals.jobs.registered_agent_cleanup import discard_snapshot
from nemo_evals.jobs.registered_agent_resolution import has_pending_files_snapshot
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.agents.types import FilesetSkillSource, Skill
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nhx_evals_sdk import ExactMatchMetric
from pydantic import ValidationError
from pytest_mock import MockerFixture

_DOCS_SERVER = {"name": "docs", "transport": "streamable-http", "url": "https://mcp.example.com/mcp"}
#: A canonical task snapshot, in the shape `AgentEvalSpec.tasks` carries after submission.
_RESOLVED_TASK: dict[str, Any] = {"id": "t", "spec": {"kind": "evaluator", "intent": "x", "inputs": {}, "metrics": []}}

#: One skill: the registered Skill `review` of the submission workspace.
_REVIEW = {"skill": "review"}
#: Where the registered Skills' files live, by Skill name. A FileSet named without a workspace is the Skill's own.
_REGISTERED: dict[str, dict[str, Any]] = {
    "review": {"fileset": "review-skills", "path": "review"},
    "triage": {"fileset": "review-skills", "path": "triage"},
}


def _target(**source: Any) -> HarborRunnerTarget:
    return HarborRunnerTarget.model_validate({"source": {"name": "codex", **source}})


def _skills(target: Any) -> list[dict[str, Any]]:
    assert isinstance(target, HarborRunnerTarget) and isinstance(target.source, HarborBuiltinAgentSource)
    return [skill.model_dump(mode="json") for skill in target.source.skills]


def _async_platform() -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url="http://platform.test", workspace="default", http_client=AsyncMock(spec=httpx.AsyncClient)
    )


def _http_error(error: type[Exception], status: int) -> Exception:
    return error(httpx.Response(status, request=httpx.Request("GET", "http://platform.test/x")))


def _platform(
    mocker: MockerFixture,
    paths: list[str],
    registered: dict[str, dict[str, Any]] | None = None,
    *,
    paths_at_copy: list[str] | None = None,
) -> Any:
    """The client ``client_from_platform`` hands out: the Skills in ``registered``, and FileSets with ``paths``.

    One mock stands in for both the Agents and the Files client. Every FileSet lists the files at ``paths``,
    and holds the files at ``paths_at_copy`` (``paths``, unless it changed) by the time the copy reads it.
    """
    registered = _REGISTERED if registered is None else registered
    paths_at_copy = paths if paths_at_copy is None else paths_at_copy
    platform = mocker.Mock()

    async def get_skill(*, workspace: str, name: str) -> Any:
        if name not in registered:
            raise _http_error(NotFoundError, 404)
        response = mocker.Mock()
        source = FilesetSkillSource(**registered[name])
        response.data.return_value = Skill(name=name, workspace=workspace, source=source)
        return response

    platform.get_skill = AsyncMock(side_effect=get_skill)
    listing = mocker.Mock()
    listing.data.return_value.data = [mocker.Mock(path=path) for path in paths]
    platform.list_files = AsyncMock(return_value=listing)
    allocated = mocker.Mock()
    allocated.data.return_value.id = "snapshot-id"
    platform.create_fileset = AsyncMock(return_value=allocated)
    platform.upload_file = AsyncMock()
    platform.delete_fileset_by_id = AsyncMock()

    async def fake_find(ref: str) -> list[str]:
        # As a storage backend that takes the folder as a prefix of a name: a sibling folder is listed too.
        fileset, _, folder = ref.partition("#")
        return [f"{fileset}#{path}" for path in paths_at_copy if path.startswith(folder)]

    async def fake_cat_file(ref: str) -> bytes:
        return ref.partition("#")[2].encode()

    filesystem = mocker.patch("nemo_evals.jobs.harbor_agent_skills.AsyncFilesetFileSystem").return_value
    platform.find = filesystem._find = AsyncMock(side_effect=fake_find)
    filesystem._cat_file = AsyncMock(side_effect=fake_cat_file)
    mocker.patch("nemo_evals.jobs.harbor_agent_skills.client_from_platform", return_value=platform)
    return platform


def _job_context(tmp_path: Path) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "ephemeral", persistent=tmp_path / "persistent")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(workspace="dev", storage=storage, results=LocalJobResults(root=storage.persistent / "results"))


# --- The request -------------------------------------------------------------------------------------


def test_a_built_in_agent_takes_mcp_servers_and_skills_for_the_run() -> None:
    target = _target(mcp_servers=[_DOCS_SERVER], skills=[_REVIEW, {"skill": "shared/code-review"}])

    assert [server.name for server in target.mcp_servers] == ["docs"]
    assert isinstance(target.source, HarborBuiltinAgentSource)
    # A skill keeps its Skill's name, whichever workspace the Skill is in.
    assert [skill.name for skill in target.source.skills] == ["review", "code-review"]
    # An imported agent takes the MCP servers, but no skills.
    assert HarborRunnerTarget.model_validate({"source": {"import_path": "x:Y"}}).mcp_servers == []
    imported = HarborRunnerTarget.model_validate({"source": {"import_path": "x:Y", "mcp_servers": [_DOCS_SERVER]}})
    assert [server.name for server in imported.mcp_servers] == ["docs"]
    with pytest.raises(ValidationError):
        HarborRunnerTarget.model_validate({"source": {"import_path": "x:Y", "skills": [_REVIEW]}})


@pytest.mark.parametrize(
    ("source", "message"),
    [
        # Harbor would fail every trial of these, after building its environment.
        ({"name": "oracle", "mcp_servers": [_DOCS_SERVER]}, "'oracle' doesn't support MCP servers"),
        ({"name": "oracle", "skills": [_REVIEW]}, "'oracle' doesn't support skills"),
        ({"name": "aider", "skills": [_REVIEW]}, "'aider' doesn't support skills"),
        ({"name": "codex", "mcp_servers": [_DOCS_SERVER, _DOCS_SERVER]}, "repeated: docs"),
        # Two Skills with one name, in different workspaces, would land in one folder.
        (
            {"name": "codex", "skills": [_REVIEW, {"skill": "shared/review"}]},
            "skill names must be unique; repeated: review",
        ),
        ({"name": "codex", "skills": [{"skill": "dev/team/review"}]}, "should match pattern"),
        # Harbor skips a folder whose name starts with a dot.
        ({"name": "codex", "skills": [{"skill": "shared/.hidden"}]}, "can't start with a dot"),
        # A run names Skills only: where a skill's files live is the Skill's to say.
        ({"name": "codex", "skills": [{"fileset": "review-skills", "path": "review"}]}, "skill"),
        ({"name": "codex", "skills": [{"skill": "review", "fileset": "review-skills"}]}, "Extra inputs"),
        ({"name": "codex", "skills": ["review"]}, "valid dictionary"),
        ({"name": "codex", "skills": "review"}, "valid list"),
    ],
)
def test_a_request_the_agent_cannot_take_is_refused_at_submit(source: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        HarborRunnerTarget.model_validate({"source": source})


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ({"skills": [_REVIEW], "files": "dev/agent-files-0123abcd4567"}, "`source.files` is set at submit"),
        ({"skills": [{**_REVIEW, "digest": "0" * 64}]}, "`digest` is set at submit"),
        ({"skills": [{**_REVIEW, "source": {"fileset": "dev/other"}}]}, "`source` is set at submit"),
    ],
)
def test_the_skills_copy_is_set_at_submit_never_by_the_submitter(source: dict[str, Any], message: str) -> None:
    task = {"id": "t", "intent": "x", "inputs": {"instruction": "hi"}, "metrics": []}
    target = {"kind": "harbor", "source": {"name": "codex", **source}}
    with pytest.raises(ValidationError, match=message):
        AgentEvalInputSpec.model_validate({"tasks": [task], "target": target})


# --- Reading the Skills and copying their files -------------------------------------------------------


def test_harbor_finds_the_copied_skills_in_the_staged_fileset(tmp_path: Path) -> None:
    """The copy's layout and Harbor's own discovery, which runs in the job, must agree on what a skill is."""
    from harbor.skills import SKILL_FILE_NAME as HARBOR_SKILL_FILE_NAME
    from harbor.skills import resolve_skills
    from nemo_evals.jobs.harbor_agent_skills import SKILL_FILE_NAME

    # The copy puts each skill in a folder named after it.
    for path in ["review/SKILL.md", "review/scripts/lint.sh", "triage/SKILL.md"]:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(path)

    assert SKILL_FILE_NAME == HARBOR_SKILL_FILE_NAME
    assert sorted(skill.name for skill in resolve_skills([tmp_path])) == ["review", "triage"]


async def test_submit_reads_each_skill_and_copies_its_files_into_the_submission_workspace(
    mocker: MockerFixture,
) -> None:
    """The run stages its own copy, so a later change to a Skill or its files can't reach a queued run."""
    # `skills/review-old` is no part of `skills/review`, though its name starts the same.
    paths = [
        "skills/review/SKILL.md",
        "skills/review/scripts/lint.sh",
        "skills/review-old/SKILL.md",
        "skills/triage/SKILL.md",
        "README.md",
    ]
    # The Skills name their FileSet without a workspace: their own workspace's.
    registered = {
        "code-review": {"fileset": "review-skills", "path": "skills/review"},
        "triage": {"fileset": "review-skills", "path": "skills/triage"},
    }
    platform = _platform(mocker, paths, registered)
    authorized: list[tuple[str, str]] = []

    async def authorize(method: str, path: str) -> None:
        authorized.append((method, path))

    resolved = await resolve_harbor_agent_skills(
        _target(skills=[{"skill": "shared/code-review"}, {"skill": "shared/triage"}]),
        workspace="dev",
        async_sdk=_async_platform(),
        authorize=authorize,
    )

    copy = agent_files(resolved)
    assert copy is not None and copy.root.startswith("dev/agent-files-")
    assert agent_files_receipt(resolved) == FilesetReceipt(ref=copy.root, fileset_id="snapshot-id")
    created = platform.create_fileset.await_args.kwargs
    assert (created["workspace"], f"dev/{created['body'].name}") == ("dev", copy.root)
    # Only the skills' own folders are copied, each named after its Skill, not after the folder its files
    # live in. The FileSet the two Skills share is read once.
    assert sorted(call.kwargs["path"] for call in platform.upload_file.await_args_list) == [
        "code-review/SKILL.md",
        "code-review/scripts/lint.sh",
        "triage/SKILL.md",
    ]
    assert [call.kwargs for call in platform.get_skill.await_args_list] == [
        {"workspace": "shared", "name": "code-review"},
        {"workspace": "shared", "name": "triage"},
    ]
    platform.list_files.assert_awaited_once_with(workspace="shared", name="review-skills")
    # The copy lists only each skill's own folder, not the whole FileSet again.
    assert [call.args[0] for call in platform.find.await_args_list] == [
        "shared/review-skills#skills/review",
        "shared/review-skills#skills/triage",
    ]
    # The run records each reference, what it named at submit, and what was copied.
    review, triage = _skills(resolved)
    assert review["skill"] == "shared/code-review"
    assert review["source"] == {"fileset": "shared/review-skills", "path": "skills/review"}
    assert len(review["digest"]) == 64 and review["digest"] != triage["digest"]
    # Checked as the caller before anything is written: each Skill, then their FileSet, then the copy's writes.
    snapshot = copy.root.removeprefix("dev/")
    assert authorized == [
        ("GET", "/apis/agents/v2/workspaces/shared/skills/code-review"),
        ("GET", "/apis/agents/v2/workspaces/shared/skills/triage"),
        ("GET", "/apis/files/v2/workspaces/shared/filesets/review-skills/files"),
        ("POST", "/apis/files/v2/workspaces/dev/filesets"),
        ("PUT", f"/apis/files/v2/workspaces/dev/filesets/{snapshot}/-/file"),
    ]
    # Resolving again copies nothing more.
    assert await resolve_harbor_agent_skills(resolved, workspace="dev", async_sdk=_async_platform()) is resolved
    platform.create_fileset.assert_awaited_once()


async def test_a_skill_whose_source_has_no_path_is_its_whole_fileset(mocker: MockerFixture) -> None:
    platform = _platform(mocker, ["SKILL.md", "scripts/lint.sh"], {"triage": {"fileset": "dev/triage-files"}})

    resolved = await resolve_harbor_agent_skills(
        _target(skills=[{"skill": "triage"}]), workspace="dev", async_sdk=_async_platform()
    )

    assert _skills(resolved)[0]["source"] == {"fileset": "dev/triage-files", "path": None}
    assert sorted(call.kwargs["path"] for call in platform.upload_file.await_args_list) == [
        "triage/SKILL.md",
        "triage/scripts/lint.sh",
    ]


async def test_the_same_files_give_a_skill_the_same_digest(mocker: MockerFixture) -> None:
    async def digest(paths: list[str]) -> str:
        _platform(mocker, paths)
        resolved = await resolve_harbor_agent_skills(
            _target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform()
        )
        return _skills(resolved)[0]["digest"]

    same = await digest(["review/SKILL.md", "other/SKILL.md"])
    assert await digest(["review/SKILL.md"]) == same
    assert await digest(["review/SKILL.md", "review/scripts/lint.sh"]) != same


@pytest.mark.parametrize(
    ("denied", "message"),
    [("get_skill", "access denied to skill dev/review"), ("list_files", "access denied to skills FileSet")],
)
async def test_a_skill_or_fileset_the_caller_may_not_read_stops_the_submission_before_any_write(
    mocker: MockerFixture, denied: str, message: str
) -> None:
    """A Skill or FileSet that doesn't exist is covered against the real services, in ``jobs/``."""
    platform = _platform(mocker, ["review/SKILL.md"])
    setattr(platform, denied, AsyncMock(side_effect=_http_error(PermissionDeniedError, 403)))

    with pytest.raises(PermissionError, match=message):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    platform.create_fileset.assert_not_awaited()


async def test_a_skill_whose_workspace_a_reference_cannot_name_stops_the_submission_before_any_write(
    mocker: MockerFixture,
) -> None:
    """A workspace's name may hold `+`, which a reference can't: the saved run would not be read back."""
    platform = _platform(mocker, ["review/SKILL.md"], {"review": {"fileset": "shared/skills", "path": "review"}})

    with pytest.raises(ValueError, match=r"skill 'review' can't be named in workspace 'team\+qa'"):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="team+qa", async_sdk=_async_platform())

    platform.create_fileset.assert_not_awaited()


@pytest.mark.parametrize(
    ("skills", "skills_dir", "refusal"),
    [
        ([_REVIEW], ".agents/skills", "task swe-1 sets `environment.skills_dir` to '.agents/skills'"),
        ([_REVIEW], "/skills", None),
        ([_REVIEW], None, None),
        ([], ".agents/skills", None),
    ],
)
def test_a_task_harbor_cannot_add_a_runs_skills_to_is_refused(
    skills: list[dict[str, Any]], skills_dir: str | None, refusal: str | None
) -> None:
    """Harbor fails the trial before the agent starts when a run gives skills and the task's path is relative."""
    environment = {} if skills_dir is None else {"skills_dir": skills_dir}
    definition = ResolvedHarborTaskDefinition.model_construct(config={"environment": environment})
    tasks: Any = [SimpleNamespace(id="swe-1", spec=definition)]

    if refusal is None:
        require_tasks_take_run_skills(_target(skills=skills), tasks)
    else:
        with pytest.raises(ValueError, match=refusal):
            require_tasks_take_run_skills(_target(skills=skills), tasks)


async def test_a_whole_fileset_without_a_skill_file_stops_the_submission_before_any_write(
    mocker: MockerFixture,
) -> None:
    platform = _platform(mocker, ["review/SKILL.md"], {"review": {"fileset": "review-skills"}})

    with pytest.raises(ValueError, match="skill 'review': FileSet dev/review-skills holds no `SKILL.md`"):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    platform.create_fileset.assert_not_awaited()


async def test_a_skill_that_lost_its_skill_file_before_the_copy_is_refused_and_the_copy_deleted(
    mocker: MockerFixture,
) -> None:
    """The folder is checked from a listing, then read; the read is checked too, in case it changed between."""
    platform = _platform(mocker, ["review/SKILL.md"], paths_at_copy=["review/README.md"])

    with pytest.raises(ValueError, match="skill 'review': FileSet dev/review-skills holds no `review/SKILL.md`"):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    platform.upload_file.assert_not_awaited()
    assert platform.delete_fileset_by_id.await_args.kwargs == {"workspace": "dev", "fileset_id": "snapshot-id"}


async def test_a_deferred_copy_is_named_at_resolution_and_taken_only_by_its_write(mocker: MockerFixture) -> None:
    """The job route defers the copy, so a dry run, which never runs its writes, leaves no FileSet."""
    platform = _platform(mocker, ["review/SKILL.md"])

    named = await resolve_harbor_agent_skills(
        _target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform(), snapshot_files=False
    )

    copy = agent_files(named)
    assert copy is not None and copy.root.startswith("dev/agent-files-")
    assert has_pending_files_snapshot(named)
    assert agent_files_receipt(named) is None  # nothing to delete if the submission stops here
    # A deferred copy leaves the digest for the write; the source is already recorded.
    [pending] = _skills(named)
    assert (pending["source"], pending["digest"]) == ({"fileset": "dev/review-skills", "path": "review"}, None)
    platform.create_fileset.assert_not_awaited()

    taken = await take_harbor_agent_skills_snapshot(named, async_sdk=_async_platform())

    created = platform.create_fileset.await_args.kwargs
    assert f"dev/{created['body'].name}" == copy.root
    assert not has_pending_files_snapshot(taken)
    assert agent_files_receipt(taken) == FilesetReceipt(ref=copy.root, fileset_id="snapshot-id")
    assert len(_skills(taken)[0]["digest"]) == 64
    # Taking it again, or for a target without skills, does nothing.
    assert await take_harbor_agent_skills_snapshot(taken, async_sdk=_async_platform()) is taken
    assert await take_harbor_agent_skills_snapshot(_target(), async_sdk=None) == _target()
    platform.create_fileset.assert_awaited_once()


async def test_a_copy_that_fails_part_way_is_deleted(mocker: MockerFixture) -> None:
    platform = _platform(mocker, ["review/SKILL.md"])
    platform.upload_file = AsyncMock(side_effect=RuntimeError("upload failed"))

    with pytest.raises(RuntimeError, match="upload failed"):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    assert platform.delete_fileset_by_id.await_args.kwargs == {"workspace": "dev", "fileset_id": "snapshot-id"}


def _input_spec(source: dict[str, Any]) -> AgentEvalInputSpec:
    """A submission of one task that passes every check, so the skills copy is all that is left to do."""
    metric = bundle_metric(
        ExactMatchMetric(reference="{{reference.expected}}", candidate="{{sample.output_text}}"),
        InlineMetricBundlePackager(),
    ).model_dump(mode="json")
    task = {"id": "t", "intent": "x", "inputs": {"instruction": "hi"}, "metrics": [metric]}
    return AgentEvalInputSpec.model_validate({"tasks": [task], "target": {"kind": "harbor", "source": source}})


async def test_a_submission_that_fails_after_the_skills_copy_deletes_it(mocker: MockerFixture) -> None:
    """No job exists to clean up after a rejected submission, so `to_spec` deletes the copy it just took."""
    platform = _platform(mocker, ["review/SKILL.md"])
    mocker.patch("nemo_evals.jobs.agent_evaluate.client_from_platform", return_value=platform)
    mocker.patch("nemo_evals.jobs.agent_evaluate.validate_scoring", side_effect=ValueError("no scorer"))

    with pytest.raises(ValueError, match="no scorer"):
        await AgentEvalJob.to_spec(
            _input_spec({"name": "codex", "skills": [_REVIEW]}),
            workspace="dev",
            entity_client=None,
            async_sdk=_async_platform(),
            is_local=False,
        )

    platform.create_fileset.assert_awaited_once()
    assert platform.delete_fileset_by_id.await_args.kwargs == {"workspace": "dev", "fileset_id": "snapshot-id"}


async def test_a_target_without_skills_resolves_to_itself_without_a_platform_client() -> None:
    for target in (None, _target(), _target(mcp_servers=[_DOCS_SERVER])):
        assert await resolve_harbor_agent_skills(target, workspace="dev", async_sdk=None) is target


# --- The job -----------------------------------------------------------------------------------------


def _resolved(**source: Any) -> HarborRunnerTarget:
    copy = {
        "skills": [{"skill": "dev/review", "source": {"fileset": "dev/review-skills", "path": "review"}}],
        "files": "dev/agent-files-0123abcd4567",
        "fileset_id": "snapshot-id",
    }
    return _target(**copy, **source)


def test_the_job_stages_the_skills_copy_before_it_evaluates() -> None:
    target = _resolved()
    spec = AgentEvalSpec.model_validate(
        {"tasks": [_RESOLVED_TASK], "target": {"kind": "harbor", **target.model_dump(mode="json", exclude={"kind"})}}
    )

    staging, evaluation = compile_agent_eval_job(spec, use_subprocess=True).steps

    assert (staging.name, staging.config) == ("stage-environment", {"environment": "dev/agent-files-0123abcd4567"})
    assert evaluation.name == "agent-evaluate"


def test_a_spec_that_names_skills_without_their_copy_cannot_run() -> None:
    """The agent would otherwise run without the skills it was given, and say nothing."""
    target = {"kind": "harbor", "source": {"name": "codex", "skills": [{"skill": "dev/review"}]}}
    with pytest.raises(ValidationError, match="carries no copy of them"):
        AgentEvalSpec.model_validate({"tasks": [_RESOLVED_TASK], "target": target})


def test_harbor_is_handed_the_staged_skills_and_the_runs_mcp_servers(tmp_path: Path) -> None:
    ctx = _job_context(tmp_path)
    target = _resolved(mcp_servers=[_DOCS_SERVER])
    with pytest.raises(ValueError, match="were not staged"):
        AgentEvalJob._resolve_target(target, ctx)
    staged = ctx.storage.persistent / ENVIRONMENT_STORAGE_DIR
    staged.mkdir()

    runtime, _, _ = AgentEvalJob._resolve_target(target, ctx)

    config = getattr(runtime, "_config")
    assert config.skills == [staged]
    assert [server.model_dump(exclude_none=True) for server in config.mcp_servers] == [{**_DOCS_SERVER, "args": []}]
    # The staged directory is the agent's skills, not a registered agent's Fabric config bundle.
    assert "fabric_config_bundle" not in config.agent_kwargs


async def test_the_skills_copy_is_deleted_with_the_run_that_owned_it(mocker: MockerFixture) -> None:
    files = mocker.Mock()
    files.delete_fileset_by_id = AsyncMock()

    await discard_snapshot(_resolved(), files)

    files.delete_fileset_by_id.assert_awaited_once_with(workspace="dev", fileset_id="snapshot-id")
