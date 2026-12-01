# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Give a built-in Harbor agent the skills its run names, at submission.

``resolve_harbor_agent_skills`` checks each skill's FileSet and copies the skills into one job-owned FileSet
in the submission workspace, a folder per skill, so a later change to a FileSet can't change a queued run.
Asked to, it only names the copy, and ``take_harbor_agent_skills_snapshot`` takes it once the submission's
checks have passed, so a dry run copies nothing. The job stages the copy and hands the staged directory to
Harbor, which copies each skill into every trial's container.
"""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from urllib.parse import quote

from filesets import AsyncFilesetFileSystem, parse_fileset_ref
from nemo_evals._fileset_receipt import FilesetReceipt
from nemo_evals.filesets import FilesetRef, _download_fileset_ref
from nemo_evals.jobs.agent_files_snapshot import discard_registered_agent_files, snapshot_fileset_name
from nemo_evals.jobs.agent_spec import HarborBuiltinAgentSource, HarborFilesetSkill, HarborRunnerTarget, Target
from nemo_evals.jobs.utils import require_platform_client
from nemo_evals.source_authorization import SourceReadAuthorizer
from nemo_helix_plugin.client.adapter import AsyncHelixClient, client_from_platform
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest

#: The file that makes a folder a skill, as Harbor's ``harbor.skills.SKILL_FILE_NAME``.
SKILL_FILE_NAME = "SKILL.md"


def require_skill_file(paths: Iterable[str], skill: HarborFilesetSkill) -> None:
    """Check that the FileSet whose files are at ``paths`` holds ``skill``'s ``SKILL.md``.

    Harbor takes a folder as a skill when it holds a ``SKILL.md``; the copy gives it one folder per skill.

    Raises:
        ValueError: The skill's folder holds no ``SKILL.md``.
    """
    skill_file = f"{skill.path}/{SKILL_FILE_NAME}" if skill.path else SKILL_FILE_NAME
    if skill_file not in {path.strip("/") for path in paths}:
        raise ValueError(f"skill {skill.name!r}: FileSet {skill.fileset.root} holds no `{skill_file}`")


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


async def resolve_harbor_agent_skills(
    target: Target | None,
    *,
    workspace: str,
    async_sdk: AsyncHelixClient | None,
    authorize: SourceReadAuthorizer | None = None,
    snapshot_files: bool = True,
) -> Target | None:
    """Fill a Harbor target whose built-in agent is given skills with the copy the run stages.

    Each skill keeps its ``fileset``, workspace-qualified, and gets the ``digest`` of its copied files; the
    source gets the copy as ``files``. ``authorize``, when set, checks as the caller what the copy takes,
    before taking it. With ``snapshot_files`` off, the source names the copy without an ID or digests, and
    nothing is written until :func:`take_harbor_agent_skills_snapshot` takes it. A target without skills, or
    one already resolved, comes back as it is.

    Raises:
        ValueError: A FileSet doesn't exist or doesn't hold its skill's ``SKILL.md``.
        PermissionError: The caller can't read a FileSet.
    """
    source = _skills_source(target)
    if target is None or source is None or source.files is not None:
        return target
    skills = [_qualified(skill, workspace) for skill in source.skills]
    filesets = sorted({skill.fileset.root for skill in skills})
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
        require_skill_file(paths[skill.fileset.root], skill)

    fileset_id: str | None = None
    if snapshot_files:
        receipt, skills = await _copy_skills(files, skills, workspace=workspace, snapshot=snapshot)
        fileset_id = receipt.fileset_id
    resolved = source.model_copy(
        update={"skills": skills, "files": FilesetRef(root=f"{workspace}/{snapshot}"), "fileset_id": fileset_id}
    )
    return target.model_copy(update={"source": resolved})


def _qualified(skill: HarborFilesetSkill, workspace: str) -> HarborFilesetSkill:
    skills_workspace, name, _ = parse_fileset_ref(skill.fileset.root, workspace_fallback=workspace)
    return skill.model_copy(update={"fileset": FilesetRef(root=f"{skills_workspace}/{name}")})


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
    files: AsyncFilesClient, skills: Sequence[HarborFilesetSkill], *, workspace: str, snapshot: str
) -> tuple[FilesetReceipt, list[HarborFilesetSkill]]:
    """Copy each skill into ``<skill name>/`` of a fresh job-owned FileSet, and return the skills with digests.

    A failure after the FileSet was created deletes it again, so a failed submission leaves no half-copied
    FileSet behind.
    """
    description = f"Agent skills as evaluated: {', '.join(skill.name for skill in skills)}."
    allocated = (
        await files.create_fileset(
            workspace=workspace, body=CreateFilesetRequest(name=snapshot, description=description[:255])
        )
    ).data()
    receipt = FilesetReceipt(ref=f"{workspace}/{snapshot}", fileset_id=allocated.id)
    copied: list[HarborFilesetSkill] = []
    try:
        with tempfile.TemporaryDirectory(prefix=".agent-skills-snapshot-") as directory:
            fs = AsyncFilesetFileSystem(client=files)
            downloaded: dict[str, Path] = {}
            for skill in skills:
                fileset = skill.fileset.root
                if fileset not in downloaded:
                    downloaded[fileset] = Path(await _download_fileset_ref(skill.fileset, directory, fs=fs))
                root = downloaded[fileset] / skill.path if skill.path else downloaded[fileset]
                digest = hashlib.sha256()
                for path in sorted(p for p in root.rglob("*") if p.is_file()):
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
