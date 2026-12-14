# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Building a manifest's victim image with the builder plugin and recording it on the manifest."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, Literal, TypeVar, cast

import httpx
import pytest
from _doubles import make_job_context
from nemo_agent_hardener_plugin.jobs import victim_build, victim_context
from nemo_agent_hardener_plugin.jobs.errors import (
    CATEGORY_MANIFEST,
    CATEGORY_PROVISIONING,
    CATEGORY_VICTIM_UNAVAILABLE,
    AgentHardenerRunError,
)
from nemo_builder_plugin.client import AsyncBuilderClient
from nemo_builder_plugin.entities import ContainerImage, Provenance
from nemo_builder_plugin.schema import BuildSet, BuildSpec, FileSetSource, ImageSource, SubmitBuildResponse
from nemo_helix_plugin.agent_hardener.client import AsyncAgentHardenerClient
from nemo_helix_plugin.agent_hardener.types import AgentHardenerManifest, ManifestUpdate
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nemo_helix_plugin.job_results import ResultRef

_CONTEXT_REF = "default/job-fileset-victim-context-abc#results/attempt-1/victim-context"
_DIGEST = "sha256:" + "d" * 64


def _image(name: str, status: Literal["pending", "ready", "failed"], detail: str | None = None) -> ContainerImage:
    return ContainerImage(
        name=name,
        workspace="default",
        status=status,
        status_detail=detail,
        registry="registry.test",
        repository=f"nhx/default/{name.rsplit('-', 1)[0]}",
        digest=_DIGEST if status == "ready" else None,
        provenance=Provenance(
            build_set=name.rsplit("-", 1)[0], revision=1, job=f"default/builder-{name}", request_digest=_DIGEST
        ),
    )


T = TypeVar("T")


@dataclass
class _Response(Generic[T]):
    body: T

    def data(self) -> T:
        return self.body


class _Builder:
    """Builder client whose submits settle as *outcome* on the next read; or refuse with *refusal* (a 409)."""

    def __init__(self, outcome: Literal["ready", "failed"] = "ready", *, refusal: str | None = None) -> None:
        self.outcome = outcome
        self.refusal = refusal
        self.rows: dict[str, ContainerImage] = {}
        self.sources: list[FileSetSource | ImageSource] = []

    async def get_container_image(self, *, workspace: str, name: str) -> _Response[ContainerImage]:
        row = self.rows.get(name)
        if row is None:
            raise NotFoundError(httpx.Response(404, json={"detail": f"{name} not found"}))
        if row.status == "pending":
            detail = "kaniko: COPY failed: no such file" if self.outcome == "failed" else None
            row = self.rows[name] = _image(name, self.outcome, detail)
        return _Response(row)

    async def submit_build(self, *, workspace: str, body: BuildSet) -> _Response[SubmitBuildResponse]:
        if self.refusal is not None:
            raise ConflictError(httpx.Response(409, json={"detail": self.refusal}))
        self.sources.append(body.build_specs[0].source)
        row = _image(f"{body.name}-{body.revision}", "pending")
        self.rows[row.name] = row
        return _Response(SubmitBuildResponse(job=f"builder-{body.name}-{body.revision}", images=[row]))


_PROJECT = "default/finance-project"


class _Manifests:
    def __init__(self) -> None:
        self.manifest = AgentHardenerManifest(name="finance", workspace="default", project_fileset=_PROJECT)
        self.updates: list[str] = []

    async def get_manifest(self, *, workspace: str, name: str) -> _Response[AgentHardenerManifest]:
        return _Response(self.manifest.model_copy())

    async def update_manifest(
        self, *, workspace: str, name: str, body: ManifestUpdate
    ) -> _Response[AgentHardenerManifest]:
        # What the service does: refuse a write whose project upload is no longer the manifest's.
        if body.expected_project_fileset not in (None, self.manifest.project_fileset):
            raise ConflictError(httpx.Response(409, json={"detail": "project fileset changed"}))
        self.updates.append(body.victim_image or "")
        self.manifest = self.manifest.model_copy(update={"victim_image": body.victim_image})
        return _Response(self.manifest)


class _ChurningManifests(_Manifests):
    """A manifest someone else edits between every read and write."""

    async def update_manifest(
        self, *, workspace: str, name: str, body: ManifestUpdate
    ) -> _Response[AgentHardenerManifest]:
        raise ConflictError(httpx.Response(409, json={"detail": "modified concurrently"}))


async def _build(builder: _Builder, manifests: _Manifests, context_ref: str = _CONTEXT_REF) -> str:
    return await victim_build.build_victim_image(
        cast(AsyncBuilderClient, builder),
        cast(AsyncAgentHardenerClient, manifests),
        workspace="default",
        manifest_id="finance",
        context_ref=context_ref,
        project_fileset=_PROJECT,
        poll_interval=0,
    )


async def test_a_ready_build_is_recorded_as_the_manifests_digest_pinned_victim_image() -> None:
    builder, manifests = _Builder(), _Manifests()

    image_ref = await _build(builder, manifests)

    assert image_ref == f"registry.test/nhx/default/ah-victim-finance@{_DIGEST}"
    assert manifests.updates == [image_ref]
    # The staged archive is the whole context: the builder unpacks it and builds its root.
    assert builder.sources == [
        FileSetSource(fileset="default/job-fileset-victim-context-abc", archive="results/attempt-1/victim-context")
    ]


async def test_a_failed_build_reports_the_builders_cause_and_leaves_the_manifest_alone() -> None:
    manifests = _Manifests()

    with pytest.raises(AgentHardenerRunError) as raised:
        await _build(_Builder("failed"), manifests)

    assert raised.value.category == CATEGORY_VICTIM_UNAVAILABLE
    assert "kaniko: COPY failed: no such file" in str(raised.value)
    assert "builder-ah-victim-finance-1" in str(raised.value)
    assert manifests.updates == []


async def test_a_failed_earlier_build_is_retried_at_the_next_revision() -> None:
    builder = _Builder()
    builder.rows["ah-victim-finance-1"] = _image("ah-victim-finance-1", "failed", "out of disk")

    image_ref = await _build(builder, _Manifests())

    assert image_ref.endswith(_DIGEST)
    assert set(builder.rows) == {"ah-victim-finance-1", "ah-victim-finance-2"}


async def test_a_manifest_that_keeps_changing_says_how_to_record_the_built_image() -> None:
    with pytest.raises(AgentHardenerRunError) as raised:
        await _build(_Builder(), _ChurningManifests())

    image_ref = f"registry.test/nhx/default/ah-victim-finance@{_DIGEST}"
    assert raised.value.category == CATEGORY_MANIFEST
    assert raised.value.remediation.endswith(
        f"`nemo agent-hardener manifest set finance --workspace default --victim-image {image_ref}`."
    )


class _ChurningThenReuploadedManifests(_ChurningManifests):
    """Both writes conflict, and the second conflicting edit was a re-upload of the project."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def get_manifest(self, *, workspace: str, name: str) -> _Response[AgentHardenerManifest]:
        self.reads += 1
        if self.reads > 2:
            return _Response(self.manifest.model_copy(update={"project_fileset": "default/finance-project-v2"}))
        return _Response(self.manifest.model_copy())


async def test_a_reupload_during_the_last_conflict_says_to_build_again_not_to_set_the_stale_image() -> None:
    with pytest.raises(AgentHardenerRunError, match="re-uploaded during the build") as raised:
        await _build(_Builder(), _ChurningThenReuploadedManifests())

    assert "stage --manifest-id finance --build" in raised.value.remediation
    assert "--victim-image" not in raised.value.remediation


async def test_a_builder_that_cannot_build_says_how_to_enable_it() -> None:
    manifests = _Manifests()

    with pytest.raises(AgentHardenerRunError) as raised:
        await _build(_Builder(refusal="registry is not configured"), manifests)

    assert raised.value.category == CATEGORY_PROVISIONING
    assert "registry is not configured" in str(raised.value)
    assert raised.value.remediation == victim_build.BUILDER_REMEDIATION
    assert manifests.updates == []


async def test_a_locally_staged_context_is_not_sent_to_the_builder() -> None:
    builder = _Builder()

    with pytest.raises(AgentHardenerRunError):
        await _build(builder, _Manifests(), context_ref="file:///tmp/results/victim-context")

    assert builder.sources == []


@pytest.mark.parametrize(
    "manifest_id",
    ["finance", "Finance_Bot.v2", "a" * 63, "x--y", "@@@", "finance-bot-with-a-rather-long-descriptive-name"],
)
def test_a_victim_build_name_is_one_the_builder_accepts(manifest_id: str) -> None:
    name = victim_build.victim_build_name(manifest_id)

    # The builder validates the name, and every name composed from it, at its largest revision we allow.
    BuildSet(name=name, revision=9999, build_specs=[BuildSpec(source=FileSetSource(fileset="context"))])
    assert re.fullmatch(r"ah-victim-[a-z0-9-]+", name)


def test_victim_build_names_keep_manifests_apart() -> None:
    assert victim_build.victim_build_name("finance") == "ah-victim-finance"
    assert victim_build.victim_build_name("Finance") != victim_build.victim_build_name("finance")
    long = "finance-bot-with-a-rather-long-descriptive-name"
    assert victim_build.victim_build_name(long + "-1") != victim_build.victim_build_name(long + "-2")


def test_the_job_builds_from_the_saved_archive_only_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "finance-victim-context.tar.gz"
    archive.touch()
    monkeypatch.setattr(victim_context.AgentHardenerConfig, "get", lambda: None)
    monkeypatch.setattr(victim_context._common, "require_provisioned", lambda _config: None)
    monkeypatch.setattr(victim_context, "_materialize_manifest", lambda *_a: "m.yaml")
    monkeypatch.setattr(victim_context, "_project_fileset", lambda *_a: _PROJECT)
    monkeypatch.setattr(victim_context, "_stage", lambda *_a: tmp_path)
    monkeypatch.setattr(victim_context, "_archive_context", lambda _dir, _archive: None)
    builds: list[dict[str, str]] = []

    async def _build_in_cluster(**kwargs: str) -> str:
        builds.append(kwargs)
        return "registry.test/victim@" + _DIGEST

    monkeypatch.setattr(victim_context, "build_in_cluster", _build_in_cluster)
    ctx = make_job_context(tmp_path, on_save=lambda name, _path: ResultRef(name=name, artifact_url=_CONTEXT_REF))
    job = victim_context.AgentHardenerVictimContextJob()

    staged = job.run({"manifest_id": "finance"}, ctx=ctx)
    built = job.run({"manifest_id": "finance", "build": True}, ctx=ctx)

    assert "victim_image" not in staged
    assert built["victim_image"] == "registry.test/victim@" + _DIGEST
    assert builds == [
        {"workspace": "default", "manifest_id": "finance", "context_ref": _CONTEXT_REF, "project_fileset": _PROJECT}
    ]


class _ReuploadedManifests(_Manifests):
    """The project is re-uploaded while the build runs, which clears the image the build is about to set."""

    async def get_manifest(self, *, workspace: str, name: str) -> _Response[AgentHardenerManifest]:
        return _Response(
            self.manifest.model_copy(update={"project_fileset": "default/finance-project-v2", "victim_image": ""})
        )


async def test_a_build_of_a_replaced_upload_is_not_recorded() -> None:
    manifests = _ReuploadedManifests()

    with pytest.raises(AgentHardenerRunError, match="re-uploaded during the build") as exc:
        await _build(_Builder(), manifests)

    assert manifests.updates == []
    assert "stage --manifest-id finance --build" in exc.value.remediation


class _ManifestsReuploadedAfterTheCheck(_Manifests):
    """Re-uploaded after the Job's check, so only the service-side guard can stop the write."""

    async def get_manifest(self, *, workspace: str, name: str) -> _Response[AgentHardenerManifest]:
        seen = self.manifest.model_copy()
        self.manifest = self.manifest.model_copy(update={"project_fileset": "default/finance-project-v2"})
        return _Response(seen)


async def test_the_image_is_recorded_only_while_the_manifest_still_points_at_the_built_upload() -> None:
    manifests = _ManifestsReuploadedAfterTheCheck()

    with pytest.raises(AgentHardenerRunError, match="re-uploaded during the build"):
        await _build(_Builder(), manifests)

    assert manifests.updates == []
