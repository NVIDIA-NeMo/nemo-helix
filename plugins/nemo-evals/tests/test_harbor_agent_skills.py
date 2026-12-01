# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MCP servers and skills a run gives a built-in Harbor agent, from the request to Harbor's agent config."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_evals._fileset_receipt import FilesetReceipt
from nemo_evals.filesets import FilesetRef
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


#: One skill: the `review` folder of the `review-skills` FileSet in the submission workspace.
_REVIEW = {"fileset": "review-skills", "path": "review"}


def _target(**source: Any) -> HarborRunnerTarget:
    return HarborRunnerTarget.model_validate({"source": {"name": "codex", **source}})


def _skills(target: Any) -> list[dict[str, Any]]:
    assert isinstance(target, HarborRunnerTarget) and isinstance(target.source, HarborBuiltinAgentSource)
    return [skill.model_dump(mode="json") for skill in target.source.skills]


def _async_platform() -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url="http://platform.test", workspace="default", http_client=AsyncMock(spec=httpx.AsyncClient)
    )


def _files(mocker: MockerFixture, paths: list[str]) -> Any:
    """The Files client ``client_from_platform`` hands out, holding a skills FileSet with files at ``paths``."""
    files = mocker.Mock()
    listing = mocker.Mock()
    listing.data.return_value.data = [mocker.Mock(path=path) for path in paths]
    files.list_files = AsyncMock(return_value=listing)
    allocated = mocker.Mock()
    allocated.data.return_value.id = "snapshot-id"
    files.create_fileset = AsyncMock(return_value=allocated)
    files.upload_file = AsyncMock()
    files.delete_fileset_by_id = AsyncMock()

    async def fake_download(ref: FilesetRef, destination: str, **_: Any) -> Path:
        root = Path(destination) / ref.root
        for path in paths:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(path)
        return root

    files.download = mocker.patch(
        "nemo_evals.jobs.harbor_agent_skills._download_fileset_ref", side_effect=fake_download
    )
    mocker.patch("nemo_evals.jobs.harbor_agent_skills.AsyncFilesetFileSystem")
    mocker.patch("nemo_evals.jobs.harbor_agent_skills.client_from_platform", return_value=files)
    return files


def _http_error(error: type[Exception], status: int) -> Exception:
    return error(httpx.Response(status, request=httpx.Request("GET", "http://platform.test/x")))


def _job_context(tmp_path: Path) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "ephemeral", persistent=tmp_path / "persistent")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(workspace="dev", storage=storage, results=LocalJobResults(root=storage.persistent / "results"))


# --- The request -------------------------------------------------------------------------------------


def test_a_built_in_agent_takes_mcp_servers_and_skills_for_the_run() -> None:
    target = _target(mcp_servers=[_DOCS_SERVER], skills=[_REVIEW, {"fileset": "shared/triage"}])

    assert [server.name for server in target.mcp_servers] == ["docs"]
    assert isinstance(target.source, HarborBuiltinAgentSource)
    # A skill is named after its folder, or after its FileSet when it is the whole FileSet.
    assert [skill.name for skill in target.source.skills] == ["review", "triage"]
    # An import-path agent has none to give.
    assert HarborRunnerTarget.model_validate({"source": {"import_path": "x:Y"}}).mcp_servers == []
    with pytest.raises(ValidationError):
        HarborRunnerTarget.model_validate({"source": {"import_path": "x:Y", "mcp_servers": [_DOCS_SERVER]}})


def test_a_skills_path_is_a_folder_of_its_fileset() -> None:
    def path(value: str | None) -> str | None:
        return _skills(_target(skills=[{"fileset": "review-skills", "path": value}]))[0]["path"]

    assert (path("/team/review/"), path(""), path(None)) == ("team/review", None, None)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        # Harbor would fail every trial of these, after building its environment.
        ({"name": "oracle", "mcp_servers": [_DOCS_SERVER]}, "'oracle' doesn't support MCP servers"),
        ({"name": "oracle", "skills": [_REVIEW]}, "'oracle' doesn't support skills"),
        ({"name": "aider", "skills": [_REVIEW]}, "'aider' doesn't support skills"),
        ({"name": "codex", "mcp_servers": [_DOCS_SERVER, _DOCS_SERVER]}, "repeated: docs"),
        # Harbor would keep only the last of two skills with one name.
        (
            {"name": "codex", "skills": [_REVIEW, {"fileset": "shared/other", "path": "team/review"}]},
            "skill names must be unique; repeated: review",
        ),
        ({"name": "codex", "skills": [{"fileset": "dev/review-skills#review"}]}, "must name a whole FileSet"),
        ({"name": "codex", "skills": [{"path": "review"}]}, "a skill takes either `skill` or `fileset`"),
        ({"name": "codex", "skills": [{"skill": "dev/team/review"}]}, "should match pattern"),
        # A registered Skill and a FileSet folder with one name would land in one folder.
        ({"name": "codex", "skills": [_REVIEW, {"skill": "shared/review"}]}, "repeated: review"),
        ({"name": "codex", "skills": [{"skill": "shared/.hidden"}]}, "can't start with a dot"),
        ({"name": "codex", "skills": [{"fileset": "review-skills", "path": "../other"}]}, "must be a folder"),
        # Harbor skips a folder whose name starts with a dot.
        ({"name": "codex", "skills": [{"fileset": "review-skills", "path": ".hidden"}]}, "can't start with a dot"),
        ({"name": "codex", "skills": "review-skills"}, "valid list"),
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
        ({"skills": [{"skill": "review", "digest": "0" * 64}]}, "`digest` is set at submit"),
        ({"skills": [{"skill": "review", "source": {"fileset": "dev/other"}}]}, "`source` is set at submit"),
    ],
)
def test_the_skills_copy_is_set_at_submit_never_by_the_submitter(source: dict[str, Any], message: str) -> None:
    task = {"id": "t", "intent": "x", "inputs": {"instruction": "hi"}, "metrics": []}
    target = {"kind": "harbor", "source": {"name": "codex", **source}}
    with pytest.raises(ValidationError, match=message):
        AgentEvalInputSpec.model_validate({"tasks": [task], "target": target})


# --- The skills' FileSets ----------------------------------------------------------------------------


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


async def test_submit_copies_each_skill_into_the_submission_workspace(mocker: MockerFixture) -> None:
    """The run stages its own copy, so a later change to a caller's FileSet can't reach a queued run."""
    files = _files(mocker, ["review/SKILL.md", "review/scripts/lint.sh", "triage/SKILL.md", "README.md"])
    authorized: list[tuple[str, str]] = []

    async def authorize(method: str, path: str) -> None:
        authorized.append((method, path))

    skills = [
        {"fileset": "shared/review-skills", "path": "review"},
        {"fileset": "shared/review-skills", "path": "triage"},
    ]
    resolved = await resolve_harbor_agent_skills(
        _target(skills=skills), workspace="dev", async_sdk=_async_platform(), authorize=authorize
    )

    copy = agent_files(resolved)
    assert copy is not None and copy.root.startswith("dev/agent-files-")
    assert agent_files_receipt(resolved) == FilesetReceipt(ref=copy.root, fileset_id="snapshot-id")
    created = files.create_fileset.await_args.kwargs
    assert (created["workspace"], f"dev/{created['body'].name}") == ("dev", copy.root)
    # Only the skills' own folders are copied, each under its skill's name; the FileSet is read once.
    assert sorted(call.kwargs["path"] for call in files.upload_file.await_args_list) == [
        "review/SKILL.md",
        "review/scripts/lint.sh",
        "triage/SKILL.md",
    ]
    files.list_files.assert_awaited_once_with(workspace="shared", name="review-skills")
    files.download.assert_awaited_once()
    # Each skill records what was copied for it.
    review, triage = _skills(resolved)
    assert (review["fileset"], review["path"]) == ("shared/review-skills", "review")
    assert len(review["digest"]) == 64 and review["digest"] != triage["digest"]
    # Checked as the caller before anything is written: the read, then the copy's writes.
    snapshot = copy.root.removeprefix("dev/")
    assert authorized == [
        ("GET", "/apis/files/v2/workspaces/shared/filesets/review-skills/files"),
        ("POST", "/apis/files/v2/workspaces/dev/filesets"),
        ("PUT", f"/apis/files/v2/workspaces/dev/filesets/{snapshot}/-/file"),
    ]
    # Resolving again copies nothing more.
    assert await resolve_harbor_agent_skills(resolved, workspace="dev", async_sdk=_async_platform()) is resolved
    files.create_fileset.assert_awaited_once()


async def test_a_skill_that_is_a_whole_fileset_is_copied_under_the_filesets_name(mocker: MockerFixture) -> None:
    files = _files(mocker, ["SKILL.md", "scripts/lint.sh"])

    resolved = await resolve_harbor_agent_skills(
        _target(skills=[{"fileset": "review"}]), workspace="dev", async_sdk=_async_platform()
    )

    # A bare ref is read from the submission workspace, and stays qualified as the run's provenance.
    assert [skill["fileset"] for skill in _skills(resolved)] == ["dev/review"]
    files.list_files.assert_awaited_once_with(workspace="dev", name="review")
    assert sorted(call.kwargs["path"] for call in files.upload_file.await_args_list) == [
        "review/SKILL.md",
        "review/scripts/lint.sh",
    ]


async def test_the_same_files_give_a_skill_the_same_digest(mocker: MockerFixture) -> None:
    async def digest(paths: list[str]) -> str:
        _files(mocker, paths)
        resolved = await resolve_harbor_agent_skills(
            _target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform()
        )
        return _skills(resolved)[0]["digest"]

    same = await digest(["review/SKILL.md", "other/SKILL.md"])
    assert await digest(["review/SKILL.md"]) == same
    assert await digest(["review/SKILL.md", "review/scripts/lint.sh"]) != same


@pytest.mark.parametrize(
    ("failure", "raised", "message"),
    [
        (_http_error(NotFoundError, 404), ValueError, "skills FileSet dev/review-skills does not exist"),
        (_http_error(PermissionDeniedError, 403), PermissionError, "access denied to skills FileSet"),
    ],
)
async def test_a_skills_fileset_the_caller_cannot_read_stops_the_submission_before_any_write(
    mocker: MockerFixture, failure: Exception, raised: type[Exception], message: str
) -> None:
    files = _files(mocker, [])
    files.list_files = AsyncMock(side_effect=failure)

    with pytest.raises(raised, match=message):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    files.create_fileset.assert_not_awaited()


@pytest.mark.parametrize(
    ("skill", "message"),
    [
        (_REVIEW, "skill 'review': FileSet dev/review-skills holds no `review/SKILL.md`"),
        ({"fileset": "review-skills"}, "skill 'review-skills': FileSet dev/review-skills holds no `SKILL.md`"),
    ],
)
async def test_a_folder_without_a_skill_file_stops_the_submission_before_any_write(
    mocker: MockerFixture, skill: dict[str, Any], message: str
) -> None:
    files = _files(mocker, ["review/README.md", "triage/SKILL.md"])

    with pytest.raises(ValueError, match=message):
        await resolve_harbor_agent_skills(_target(skills=[skill]), workspace="dev", async_sdk=_async_platform())

    files.create_fileset.assert_not_awaited()


async def test_a_deferred_copy_is_named_at_resolution_and_taken_only_by_its_write(mocker: MockerFixture) -> None:
    """The job route defers the copy, so a dry run, which never runs its writes, leaves no FileSet."""
    files = _files(mocker, ["review/SKILL.md"])

    named = await resolve_harbor_agent_skills(
        _target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform(), snapshot_files=False
    )

    copy = agent_files(named)
    assert copy is not None and copy.root.startswith("dev/agent-files-")
    assert has_pending_files_snapshot(named)
    assert agent_files_receipt(named) is None  # nothing to delete if the submission stops here
    assert [skill["digest"] for skill in _skills(named)] == [None]
    files.create_fileset.assert_not_awaited()

    taken = await take_harbor_agent_skills_snapshot(named, async_sdk=_async_platform())

    created = files.create_fileset.await_args.kwargs
    assert f"dev/{created['body'].name}" == copy.root
    assert not has_pending_files_snapshot(taken)
    assert agent_files_receipt(taken) == FilesetReceipt(ref=copy.root, fileset_id="snapshot-id")
    assert len(_skills(taken)[0]["digest"]) == 64
    # Taking it again, or for a target without skills, does nothing.
    assert await take_harbor_agent_skills_snapshot(taken, async_sdk=_async_platform()) is taken
    assert await take_harbor_agent_skills_snapshot(_target(), async_sdk=None) == _target()
    files.create_fileset.assert_awaited_once()


async def test_a_copy_that_fails_part_way_is_deleted(mocker: MockerFixture) -> None:
    files = _files(mocker, ["review/SKILL.md"])
    files.upload_file = AsyncMock(side_effect=RuntimeError("upload failed"))

    with pytest.raises(RuntimeError, match="upload failed"):
        await resolve_harbor_agent_skills(_target(skills=[_REVIEW]), workspace="dev", async_sdk=_async_platform())

    assert files.delete_fileset_by_id.await_args.kwargs == {"workspace": "dev", "fileset_id": "snapshot-id"}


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
    files = _files(mocker, ["review/SKILL.md"])
    mocker.patch("nemo_evals.jobs.agent_evaluate.client_from_platform", return_value=files)
    mocker.patch("nemo_evals.jobs.agent_evaluate.validate_scoring", side_effect=ValueError("no scorer"))

    with pytest.raises(ValueError, match="no scorer"):
        await AgentEvalJob.to_spec(
            _input_spec({"name": "codex", "skills": [_REVIEW]}),
            workspace="dev",
            entity_client=None,
            async_sdk=_async_platform(),
            is_local=False,
        )

    files.create_fileset.assert_awaited_once()
    assert files.delete_fileset_by_id.await_args.kwargs == {"workspace": "dev", "fileset_id": "snapshot-id"}


async def test_a_job_submission_defers_the_skills_copy_to_its_write(mocker: MockerFixture) -> None:
    """The job route runs the write only once compilation has passed, and a dry run never does."""
    files = _files(mocker, ["review/SKILL.md"])
    deferred: list[Any] = []

    spec = await AgentEvalJob.to_spec(
        _input_spec({"name": "codex", "skills": [_REVIEW]}),
        workspace="dev",
        entity_client=None,
        async_sdk=_async_platform(),
        is_local=False,
        defer=deferred.append,
    )

    assert isinstance(spec, AgentEvalSpec)
    assert has_pending_files_snapshot(spec.target)
    files.create_fileset.assert_not_awaited()

    [write] = deferred
    stored = await write(spec)

    assert agent_files_receipt(stored.target) == FilesetReceipt(
        ref=getattr(agent_files(spec.target), "root"), fileset_id="snapshot-id"
    )


async def test_a_target_without_skills_resolves_to_itself_without_a_platform_client() -> None:
    for target in (None, _target(), _target(mcp_servers=[_DOCS_SERVER])):
        assert await resolve_harbor_agent_skills(target, workspace="dev", async_sdk=None) is target


# --- The job -----------------------------------------------------------------------------------------


def _resolved(**source: Any) -> HarborRunnerTarget:
    copy = {
        "skills": [{"fileset": "dev/review-skills", "path": "review"}],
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
    target = {"kind": "harbor", "source": {"name": "codex", "skills": [{"fileset": "dev/review-skills"}]}}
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


def test_a_run_without_mcp_servers_or_skills_hands_harbor_neither(tmp_path: Path) -> None:
    runtime, _, _ = AgentEvalJob._resolve_target(_target(), _job_context(tmp_path))

    config = getattr(runtime, "_config")
    assert (config.mcp_servers, config.skills) == ([], [])


async def test_the_skills_copy_is_deleted_with_the_run_that_owned_it(mocker: MockerFixture) -> None:
    files = mocker.Mock()
    files.delete_fileset_by_id = AsyncMock()

    await discard_snapshot(_resolved(), files)

    files.delete_fileset_by_id.assert_awaited_once_with(workspace="dev", fileset_id="snapshot-id")


# --- Registered skills -------------------------------------------------------------------------------


def _registered(files: Any, mocker: MockerFixture, **source: Any) -> None:
    """Make the Agents client return a registered Skill whose files live at ``source``."""

    async def get_skill(*, workspace: str, name: str) -> Any:
        response = mocker.Mock()
        response.data.return_value = Skill(name=name, workspace=workspace, source=FilesetSkillSource(**source))
        return response

    files.get_skill = AsyncMock(side_effect=get_skill)


def test_a_run_names_a_registered_skill_or_gives_a_fileset_folder() -> None:
    source = _target(skills=[{"skill": "shared/code-review"}, {"skill": "triage"}, _REVIEW]).source

    assert isinstance(source, HarborBuiltinAgentSource)
    # A registered Skill keeps its own name; a FileSet folder is named after the folder.
    assert [skill.name for skill in source.skills] == ["code-review", "triage", "review"]


async def test_submit_reads_a_registered_skill_and_copies_what_it_names(mocker: MockerFixture) -> None:
    files = _files(mocker, ["skills/review/SKILL.md", "skills/review/scripts/lint.sh", "skills/triage/SKILL.md"])
    # The Skill names its FileSet without a workspace: its own workspace's.
    _registered(files, mocker, fileset="review-skills", path="skills/review")
    authorized: list[tuple[str, str]] = []

    async def authorize(method: str, path: str) -> None:
        authorized.append((method, path))

    resolved = await resolve_harbor_agent_skills(
        _target(skills=[{"skill": "shared/code-review"}]),
        workspace="dev",
        async_sdk=_async_platform(),
        authorize=authorize,
    )

    files.get_skill.assert_awaited_once_with(workspace="shared", name="code-review")
    files.list_files.assert_awaited_once_with(workspace="shared", name="review-skills")
    [skill] = _skills(resolved)
    # The run records the reference, what it named at submit, and what was copied.
    assert skill["skill"] == "shared/code-review"
    assert skill["source"] == {"fileset": "shared/review-skills", "path": "skills/review"}
    assert len(skill["digest"]) == 64
    # The copy is named after the Skill, not after the folder its files live in.
    assert sorted(call.kwargs["path"] for call in files.upload_file.await_args_list) == [
        "code-review/SKILL.md",
        "code-review/scripts/lint.sh",
    ]
    # Checked as the caller before each read: the Skill, then its FileSet, then the copy's writes.
    snapshot = getattr(agent_files(resolved), "root").removeprefix("dev/")
    assert authorized == [
        ("GET", "/apis/agents/v2/workspaces/shared/skills/code-review"),
        ("GET", "/apis/files/v2/workspaces/shared/filesets/review-skills/files"),
        ("POST", "/apis/files/v2/workspaces/dev/filesets"),
        ("PUT", f"/apis/files/v2/workspaces/dev/filesets/{snapshot}/-/file"),
    ]


async def test_a_bare_skill_reference_is_read_from_the_submission_workspace(mocker: MockerFixture) -> None:
    files = _files(mocker, ["SKILL.md", "review/SKILL.md"])
    _registered(files, mocker, fileset="dev/triage-files")

    resolved = await resolve_harbor_agent_skills(
        _target(skills=[{"skill": "triage"}, _REVIEW]),
        workspace="dev",
        async_sdk=_async_platform(),
        snapshot_files=False,
    )

    files.get_skill.assert_awaited_once_with(workspace="dev", name="triage")
    triage, review = _skills(resolved)
    assert (triage["skill"], triage["source"]) == ("dev/triage", {"fileset": "dev/triage-files", "path": None})
    # A deferred copy leaves the digests for the write; the source is already recorded.
    assert (triage["digest"], review["digest"]) == (None, None)


@pytest.mark.parametrize(
    ("failure", "raised", "message"),
    [
        (_http_error(NotFoundError, 404), ValueError, "skill dev/code-review does not exist"),
        (_http_error(PermissionDeniedError, 403), PermissionError, "access denied to skill dev/code-review"),
    ],
)
async def test_a_registered_skill_the_caller_cannot_read_stops_the_submission_before_any_write(
    mocker: MockerFixture, failure: Exception, raised: type[Exception], message: str
) -> None:
    files = _files(mocker, ["review/SKILL.md"])
    files.get_skill = AsyncMock(side_effect=failure)

    with pytest.raises(raised, match=message):
        await resolve_harbor_agent_skills(
            _target(skills=[{"skill": "code-review"}]), workspace="dev", async_sdk=_async_platform()
        )

    files.list_files.assert_not_awaited()
    files.create_fileset.assert_not_awaited()


async def test_a_registered_skill_whose_folder_has_no_skill_file_is_refused(mocker: MockerFixture) -> None:
    files = _files(mocker, ["review/README.md"])
    _registered(files, mocker, fileset="dev/review-skills", path="review")

    with pytest.raises(ValueError, match="skill 'code-review': FileSet dev/review-skills holds no `review/SKILL.md`"):
        await resolve_harbor_agent_skills(
            _target(skills=[{"skill": "code-review"}]), workspace="dev", async_sdk=_async_platform()
        )

    files.create_fileset.assert_not_awaited()


def test_a_spec_whose_registered_skill_was_never_resolved_cannot_run() -> None:
    source = {"name": "codex", "skills": [{"skill": "dev/code-review"}]}
    with pytest.raises(ValidationError, match="carries no copy of them"):
        AgentEvalSpec.model_validate({"tasks": [_RESOLVED_TASK], "target": {"kind": "harbor", "source": source}})
