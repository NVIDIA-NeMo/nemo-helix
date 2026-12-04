# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Give a built-in Harbor agent the skills its run names, at submission.

A run names each skill as a registered Skill. ``resolve_harbor_agent_skills`` reads each Skill for where its
files live, checks every skill's FileSet, and copies the skills into one job-owned FileSet in the submission
workspace, a folder per skill, so a later change to a Skill or to the files it points to can't change a
queued run.
Asked to, it only names the copy, and ``take_harbor_agent_skills_snapshot`` takes it once the submission's
checks have passed, so a dry run copies nothing. The job stages the copy and hands the staged directory to
Harbor, which copies each skill into every trial's container.
"""

from __future__ import annotations

import glob
import hashlib
import re
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from filesets import AsyncFilesetFileSystem
from nemo_evals._fileset_receipt import FilesetReceipt
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.filesets import FilesetRef, _download_fileset_ref
from nemo_evals.jobs.agent_files_snapshot import discard_registered_agent_files, snapshot_fileset_name
from nemo_evals.jobs.agent_spec import (
    HarborBuiltinAgentSource,
    HarborRunnerTarget,
    HarborSkillRef,
    ResolvedTask,
    Target,
)
from nemo_evals.jobs.utils import require_platform_client
from nemo_evals.source_authorization import SourceReadAuthorizer
from nemo_helix_plugin.agents.client import AsyncAgentsClient
from nemo_helix_plugin.agents.types import FilesetSkillSource
from nemo_helix_plugin.client.adapter import AsyncHelixClient, client_from_platform
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nemo_helix_plugin.refs import ENTITY_REF_PATTERN, parse_entity_ref

#: The file that makes a folder a skill, as Harbor's ``harbor.skills.SKILL_FILE_NAME``.
SKILL_FILE_NAME = "SKILL.md"


def skill_source(skill: HarborSkillRef) -> FilesetSkillSource:
    """Where ``skill``'s files live, as its Skill said when the run was submitted."""
    if skill.source is None:
        raise ValueError(f"skill {skill.skill} has not been resolved to its source")
    return skill.source


def require_skill_file(paths: Iterable[str], skill: HarborSkillRef) -> None:
    """Check that the FileSet whose files are at ``paths`` holds ``skill``'s ``SKILL.md``.

    Harbor takes a folder as a skill when it holds a ``SKILL.md``; the copy gives it one folder per skill.

    Raises:
        ValueError: The skill's folder holds no ``SKILL.md``.
    """
    source = skill_source(skill)
    skill_file = f"{source.path}/{SKILL_FILE_NAME}" if source.path else SKILL_FILE_NAME
    if skill_file not in {path.strip("/") for path in paths}:
        raise ValueError(f"skill {skill.name!r}: FileSet {source.fileset} holds no `{skill_file}`")


async def _resolve_skill(
    skill: HarborSkillRef,
    *,
    workspace: str,
    async_sdk: AsyncHelixClient | None,
    authorize: SourceReadAuthorizer | None,
) -> HarborSkillRef:
    """Qualify ``skill`` with the submission workspace, and read its registered Skill for its source.

    Raises:
        ValueError: The registered Skill doesn't exist, or its workspace can't be named in a reference.
        PermissionError: The caller can't read the registered Skill.
    """
    ref = parse_entity_ref(skill.skill, workspace)
    qualified = f"{ref.workspace}/{ref.name}"
    # The saved run names the skill by this reference, and is read back by it.
    if re.fullmatch(ENTITY_REF_PATTERN, qualified) is None:
        raise ValueError(
            f"skill {skill.skill!r} can't be named in workspace {ref.workspace!r}: a reference holds only letters, "
            "digits, `_`, `-` and `.`"
        )
    if authorize is not None:
        skills = f"/apis/agents/v2/workspaces/{quote(ref.workspace, safe='')}/skills"
        await authorize("GET", f"{skills}/{quote(ref.name, safe='')}")
    agents = client_from_platform(require_platform_client(async_sdk, "reading a registered skill"), AsyncAgentsClient)
    try:
        registered = (await agents.get_skill(workspace=ref.workspace, name=ref.name)).data()
    except NotFoundError as exc:
        raise ValueError(f"skill {qualified} does not exist") from exc
    except PermissionDeniedError as exc:
        raise PermissionError(f"access denied to skill {qualified}") from exc
    # A FileSet a Skill names without a workspace is the Skill's own workspace's.
    return skill.model_copy(update={"skill": qualified, "source": registered.source.in_workspace(ref.workspace)})


async def _authorize_skills_snapshot(
    authorize: SourceReadAuthorizer | None, *, filesets: Iterable[str], workspace: str, snapshot: str
) -> None:
    """Check as the caller what copying the skills does, before any of it.

    The copy is taken with the caller's client, so a caller who may not do this is refused when it's taken.
    Checking first refuses them before anything is written, and gives a dry run, which copies nothing, the
    same answer.
    """
    if authorize is None:
        return
    for fileset in filesets:
        skills_workspace, name = fileset.split("/")
        source = f"/apis/files/v2/workspaces/{quote(skills_workspace, safe='')}/filesets"
        await authorize("GET", f"{source}/{quote(name, safe='')}/files")
    destination = f"/apis/files/v2/workspaces/{quote(workspace, safe='')}/filesets"
    await authorize("POST", destination)
    # One representative file path: the platform authorizes file writes per workspace collection.
    await authorize("PUT", f"{destination}/{quote(snapshot, safe='')}/-/file")


def _skills_source(target: Target | None) -> HarborBuiltinAgentSource | None:
    if isinstance(target, HarborRunnerTarget) and isinstance(target.source, HarborBuiltinAgentSource):
        return target.source if target.source.skills else None
    return None


def require_tasks_take_run_skills(target: Target | None, tasks: Iterable[ResolvedTask]) -> None:
    """Refuse a run that gives skills to a task Harbor can't add them to.

    Harbor puts a run's skills in the task's ``environment.skills_dir``, and fails the trial before the agent
    starts when that path is relative.

    Raises:
        ValueError: The target gives skills and a task's ``environment.skills_dir`` is relative.
    """
    if _skills_source(target) is None:
        return
    for task in tasks:
        if not isinstance(task.spec, ResolvedHarborTaskDefinition):
            continue
        environment = task.spec.config.get("environment")
        skills_dir = environment.get("skills_dir") if isinstance(environment, dict) else None
        if isinstance(skills_dir, str) and skills_dir and not PurePosixPath(skills_dir).is_absolute():
            raise ValueError(
                f"task {task.id} sets `environment.skills_dir` to {skills_dir!r}, and a run can give skills only to "
                "a task whose `environment.skills_dir` is absolute or unset"
            )


async def resolve_harbor_agent_skills(
    target: Target | None,
    *,
    workspace: str,
    async_sdk: AsyncHelixClient | None,
    authorize: SourceReadAuthorizer | None = None,
    snapshot_files: bool = True,
) -> Target | None:
    """Fill a Harbor target whose built-in agent is given skills with the copy the run stages.

    Each skill keeps its reference, workspace-qualified, and gets the ``source`` its Skill named at submit and
    the ``digest`` of its copied files. The agent's source gets the copy as ``files``. ``authorize``, when set,
    checks as the caller each read and what the copy takes, before any of it. With ``snapshot_files`` off, the
    source names the copy without an ID or digests, and nothing is written until
    :func:`take_harbor_agent_skills_snapshot` takes it. A target without skills, or one already resolved, comes
    back as it is.

    Raises:
        ValueError: A registered Skill or a FileSet doesn't exist, or a FileSet doesn't hold its skill's
            ``SKILL.md``.
        PermissionError: The caller can't read a registered Skill or a FileSet.
    """
    source = _skills_source(target)
    if target is None or source is None or source.files is not None:
        return target
    skills = [
        await _resolve_skill(skill, workspace=workspace, async_sdk=async_sdk, authorize=authorize)
        for skill in source.skills
    ]
    filesets = sorted({skill_source(skill).fileset for skill in skills})
    snapshot = snapshot_fileset_name()
    await _authorize_skills_snapshot(authorize, filesets=filesets, workspace=workspace, snapshot=snapshot)
    files = client_from_platform(require_platform_client(async_sdk, "reading a skill's FileSet"), AsyncFilesClient)
    paths: dict[str, list[str]] = {}
    for fileset in filesets:
        skills_workspace, name = fileset.split("/")
        try:
            listing = (await files.list_files(workspace=skills_workspace, name=name)).data()
        except NotFoundError as exc:
            raise ValueError(f"skills FileSet {fileset} does not exist") from exc
        except PermissionDeniedError as exc:
            raise PermissionError(f"access denied to skills FileSet {fileset}") from exc
        paths[fileset] = [item.path for item in listing.data]
    for skill in skills:
        require_skill_file(paths[skill_source(skill).fileset], skill)

    fileset_id: str | None = None
    if snapshot_files:
        receipt, skills = await _copy_skills(files, skills, workspace=workspace, snapshot=snapshot)
        fileset_id = receipt.fileset_id
    resolved = source.model_copy(
        update={"skills": skills, "files": FilesetRef(root=f"{workspace}/{snapshot}"), "fileset_id": fileset_id}
    )
    return target.model_copy(update={"source": resolved})


async def take_harbor_agent_skills_snapshot(
    target: Target | None, *, async_sdk: AsyncHelixClient | None
) -> Target | None:
    """Take the skills copy :func:`resolve_harbor_agent_skills` named and left for later.

    Records the copy's ID and each skill's digest. A target without a pending copy comes back as it is.
    """
    source = _skills_source(target)
    if target is None or source is None or source.files is None or source.fileset_id is not None:
        return target
    workspace, _, snapshot = source.files.root.partition("/")
    files = client_from_platform(require_platform_client(async_sdk, "copying agent skills"), AsyncFilesClient)
    receipt, skills = await _copy_skills(files, source.skills, workspace=workspace, snapshot=snapshot)
    taken = source.model_copy(update={"skills": skills, "fileset_id": receipt.fileset_id})
    return target.model_copy(update={"source": taken})


async def _copy_skills(
    files: AsyncFilesClient, skills: Sequence[HarborSkillRef], *, workspace: str, snapshot: str
) -> tuple[FilesetReceipt, list[HarborSkillRef]]:
    """Copy each skill into ``<skill name>/`` of a fresh job-owned FileSet, and return the skills with digests.

    A failure after the FileSet was created deletes it again, so a failed submission leaves no half-copied
    FileSet behind.

    Raises:
        ValueError: A skill's folder no longer holds a ``SKILL.md``.
    """
    description = f"Agent skills as evaluated: {', '.join(skill.name for skill in skills)}."
    allocated = (
        await files.create_fileset(
            workspace=workspace, body=CreateFilesetRequest(name=snapshot, description=description[:255])
        )
    ).data()
    receipt = FilesetReceipt(ref=f"{workspace}/{snapshot}", fileset_id=allocated.id)
    copied: list[HarborSkillRef] = []
    try:
        with tempfile.TemporaryDirectory(prefix=".agent-skills-snapshot-") as directory:
            fs = AsyncFilesetFileSystem(client=files)
            for index, skill in enumerate(skills):
                source = skill_source(skill)
                # Only the skill's own folder is read: its FileSet may hold far more than the skill.
                ref = f"{source.fileset}#{glob.escape(source.path)}/**" if source.path else source.fileset
                fileset_root = Path(await _download_fileset_ref(FilesetRef(root=ref), f"{directory}/{index}", fs=fs))
                root = fileset_root / source.path if source.path else fileset_root
                skill_files = sorted(p for p in root.rglob("*") if p.is_file())
                # The folder was checked from a listing, before this read; it may have changed since.
                require_skill_file((p.relative_to(fileset_root).as_posix() for p in skill_files), skill)
                digest = hashlib.sha256()
                for path in skill_files:
                    relative = path.relative_to(root).as_posix()
                    content = path.read_bytes()
                    digest.update(f"{relative}\0{hashlib.sha256(content).hexdigest()}\n".encode())
                    await files.upload_file(
                        workspace=workspace, name=snapshot, path=f"{skill.name}/{relative}", content=content
                    )
                copied.append(skill.model_copy(update={"digest": digest.hexdigest()}))
    except Exception:
        await discard_registered_agent_files(files, receipt)
        raise
    return receipt, copied
