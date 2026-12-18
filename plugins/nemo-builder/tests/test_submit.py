# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The submit ordering, against fakes. The tests that take a ``case`` show a rule every backend's submit keeps,
for each backend; the rest are shown for a build in this cluster."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial

import httpx
import pytest
from nemo_builder_plugin.backend import Backend, BackendRejectedError
from nemo_builder_plugin.config import BuilderConfig
from nemo_builder_plugin.entities import ContainerImage, Provenance
from nemo_builder_plugin.execution import ExecutionBackend
from nemo_builder_plugin.identity import ImageReference, compose_system_tag
from nemo_builder_plugin.remote import RemoteBackend
from nemo_builder_plugin.schema import BuildMount, BuildOutput, BuildSet, BuildSpec, FileSetSource, ImageSource
from nemo_builder_plugin.steps import FetchStepConfig, PushStepConfig, SuperviseStepConfig
from nemo_builder_plugin.submit import (
    JOB_SOURCE,
    BuildConflict,
    ExistingJob,
    InvalidBuildRequest,
    JobsRefused,
    MissingSecrets,
    SubmitResult,
    UnreadableFilesets,
    UnreadableImages,
    UpstreamUnavailable,
    request_digest,
    submit_build_set,
)
from nemo_builder_plugin.upstream import UpstreamError, UpstreamNotFound
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.entities import EntityConflictError, EntityNotFoundError
from nemo_helix_plugin.jobs.execution_profiles import KubernetesJobExecutionProfile
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest

#: The build's Jobs execution profiles, as the quickstart has them.
PROFILES = [
    KubernetesJobExecutionProfile.model_validate(
        {"profile": name, "config": {"namespace": "nhx-builds", "storage": {"pvc_name": "nhx-build-work"}}}
    )
    for name in ("build-fetch", "build-control", "build-push")
]

#: The one profile the step of a remote build service runs on.
REMOTE_PROFILES = [
    KubernetesJobExecutionProfile.model_validate({"profile": "build-remote", "config": {"namespace": "nhx-remote"}})
]


class FakeEntityClient:
    def __init__(self) -> None:
        self.rows: dict[str, ContainerImage] = {}
        self.events: list[str] = []
        #: Rows whose next update is refused, as a row changed since it was read would be.
        self.changed: set[str] = set()
        #: Who the store records as creating the rows this client writes: the submitter, as the store has it.
        self.user: str | None = "alice"

    async def create(self, entity: ContainerImage) -> ContainerImage:
        if entity.name in self.rows:
            self.events.append(f"conflict:{entity.name}")
            raise EntityConflictError(f"{entity.name} exists")
        self.events.append(f"create:{entity.name}")
        entity._created_by = self.user
        self.rows[entity.name] = entity
        return entity

    async def get(self, entity_type: type[ContainerImage], *, name: str, workspace: str) -> ContainerImage:
        self.events.append(f"get:{name}")
        if name not in self.rows:
            raise EntityNotFoundError(f"{name} not found")
        return self.rows[name]

    async def update(self, entity: ContainerImage) -> ContainerImage:
        if entity.name in self.changed:
            self.events.append(f"update_conflict:{entity.name}")
            raise EntityConflictError(f"{entity.name} changed")
        self.events.append(f"update:{entity.name}:{entity.status}")
        self.rows[entity.name] = entity
        return entity


class FakeJobs:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.jobs: dict[str, CreateHelixJobRequest] = {}
        #: Who Jobs records as creating each job: the submitter, as it has it.
        self.creators: dict[str, str | None] = {}
        self.user: str | None = "alice"
        #: The detail of a 409 Jobs gives the next create for a reason other than a taken name.
        self.refusal: str | None = None

    async def create_job(self, request: CreateHelixJobRequest) -> CreateHelixJobRequest:
        assert request.name is not None
        if self.refusal is not None:
            self.events.append("job_refused")
            raise ConflictError(
                httpx.Response(409, json={"detail": self.refusal}, request=httpx.Request("POST", "http://j"))
            )
        if request.name in self.jobs:
            self.events.append("job_conflict")
            raise ConflictError(
                httpx.Response(409, json={"detail": "exists"}, request=httpx.Request("POST", "http://j"))
            )
        self.events.append("create_job")
        self.jobs[request.name] = request
        self.creators[request.name] = self.user
        return request

    async def get_job(self, name: str) -> ExistingJob:
        self.events.append(f"get_job:{name}")
        if name not in self.jobs:
            raise NotFoundError(
                httpx.Response(404, json={"detail": "no job"}, request=httpx.Request("GET", "http://j"))
            )
        fields = self.jobs[name].custom_fields or {}
        return ExistingJob(request_digest=fields.get("request_digest"), created_by=self.creators.get(name))


def _config(**overrides: object) -> BuilderConfig:
    settings: dict[str, object] = {
        "registry": "reg.example.com",
        "sandbox": {"image": "kaniko.example.com/executor:debug"},
    }
    return BuilderConfig.model_validate(settings | overrides)


def _remote_config() -> BuilderConfig:
    """A deployment whose images a remote build service builds."""
    return BuilderConfig.model_validate(
        {
            "backend": "remote",
            "remote": {
                "registry": "registry.example.com",
                "repository": "team/images",
                "profile": "build-remote",
                "image": "steps.example.com/remote-build:1",
                "command": ["remote-build"],
                "credential_secret": None,
            },
        }
    )


def _set(n: int = 2, *, tag: str | None = "v1", fileset: str = "fs-a", names: list[str] | None = None) -> BuildSet:
    """With no ``tag``, no spec names an output: the remote backend picks each image's repository and tag
    itself, and refuses a spec that names an output at all."""
    return BuildSet(
        name="demo",
        revision=1,
        build_specs=[
            BuildSpec(
                name=name,
                source=FileSetSource(fileset=fileset),
                output=BuildOutput(repository=f"team/{name}", tag=tag) if tag is not None else None,
            )
            for name in names or [f"img{i}" for i in range(n)]
        ],
    )


@dataclass(frozen=True)
class Case:
    """One backend, as the tests of what every backend's submit keeps need it: requests it takes, and the
    digest their rows record."""

    backend: Backend
    #: Writes a request the backend takes, as ``_set`` writes one: for ``img0`` and ``img1``, unless told otherwise.
    request: Callable[..., BuildSet]
    #: The digest each row of ``request()`` records, written out for the reason `TestTheRequestDigest` gives.
    digest: str


def _in_cluster() -> Case:
    return Case(
        backend=ExecutionBackend(_config(), PROFILES),
        request=_set,
        digest="sha256:0729abcf822c9dac673ecc025c2f005fb112236d7be250a08497899c7b17eb01",
    )


def _remote() -> Case:
    return Case(
        backend=RemoteBackend(_remote_config(), REMOTE_PROFILES),
        request=partial(_set, tag=None),
        digest="sha256:c1e3cd1514b28dfc7938bbb608c4becf0b7c2e9a422fe0ea5dede29036b1eb65",
    )


@pytest.fixture(params=[_in_cluster, _remote], ids=["execution", "remote"])
def case(request: pytest.FixtureRequest) -> Case:
    """Each backend in turn. A test that takes it shows a rule of the generic submit path, for both."""
    return request.param()


async def _submit(
    entity_client: FakeEntityClient,
    jobs: FakeJobs | None = None,
    build_set: BuildSet | None = None,
    config: BuilderConfig | None = None,
    unreadable: frozenset[str] = frozenset(),
    unreadable_filesets: frozenset[str] = frozenset(),
    filesets_checked: list[str] | None = None,
    as_user: str | None = "alice",
    upstream: Mapping[str, str | Exception] | None = None,
    backend: Backend | None = None,
    images_readable: bool = True,
    images_checked: list[str] | None = None,
) -> SubmitResult:
    """Submit to ``backend``: unless a test names one, a deployment that builds in this cluster, as ``config``
    has it. The default platform is ``config``'s either way, so a named backend's own configuration has to agree
    with it."""
    jobs = jobs or FakeJobs(entity_client.events)
    # With platform auth off there's no submitter, and the store records no one.
    entity_client.user = jobs.user = as_user

    async def secret_readable(workspace: str, name: str) -> bool:
        return f"{workspace}/{name}" not in unreadable

    async def fileset_readable(workspace: str, name: str) -> bool:
        if filesets_checked is not None:
            filesets_checked.append(f"{workspace}/{name}")
        return f"{workspace}/{name}" not in unreadable_filesets

    async def image_readable(name: str) -> bool:
        if images_checked is not None:
            images_checked.append(name)
        return images_readable

    async def resolve_upstream(reference: ImageReference, platform: str) -> str:
        entity_client.events.append(f"resolve:{reference}:{platform}")
        found = (upstream or {})[str(reference)]
        if isinstance(found, Exception):
            raise found
        return found

    return await submit_build_set(
        build_set or _set(),
        backend=backend or ExecutionBackend(config or _config(), PROFILES),
        workspace="default",
        entity_client=entity_client,
        create_job=jobs.create_job,
        get_job=jobs.get_job,
        submitter=as_user,
        secret_readable=secret_readable,
        fileset_readable=fileset_readable,
        image_readable=image_readable,
        resolve_upstream=resolve_upstream,
        default_platform=(config or _config()).default_platform,
    )


class TestOrdering:
    @pytest.mark.asyncio
    async def test_rows_are_created_before_the_job(self, case: Case) -> None:
        client = FakeEntityClient()
        await _submit(client, build_set=case.request(), backend=case.backend)
        assert client.events == [
            "get_job:builder-demo-1",
            "create:demo-1.img0",
            "create:demo-1.img1",
            "create_job",
        ]

    @pytest.mark.asyncio
    async def test_rows_are_created_pending_with_nothing_observed(self, case: Case) -> None:
        client = FakeEntityClient()
        result = await _submit(client, build_set=case.request(), backend=case.backend)
        assert [i.status for i in result.images] == ["pending", "pending"]
        assert all(i.digest is None for i in result.images)

    @pytest.mark.asyncio
    async def test_every_row_records_the_request_that_wrote_it(self, case: Case) -> None:
        client = FakeEntityClient()
        result = await _submit(client, build_set=case.request(), backend=case.backend)
        # What is stored, against a digest that is written out: a change to what a submit digests can't be
        # followed here by computing the same thing, only by changing the literal.
        assert [image.provenance.request_digest for image in result.images] == [case.digest, case.digest]
        # And the literal is the digest of the request as it was sent, with the default platform filled in.
        assert case.digest == request_digest(case.request().with_default_platform("linux/amd64"))

    @pytest.mark.asyncio
    async def test_every_row_names_its_job_and_spec(self, case: Case) -> None:
        client = FakeEntityClient()
        result = await _submit(client, build_set=case.request(), backend=case.backend)
        provenance = result.images[0].provenance
        assert (provenance.job, provenance.spec) == ("default/builder-demo-1", "img0")

    @pytest.mark.asyncio
    async def test_every_row_records_its_specs_labels(self, case: Case) -> None:
        """So a reader can tell an image built as a helper from one built as a main image, the default."""
        client = FakeEntityClient()
        labels = {"side": {"role": "helper", "team": "evals"}, "main": {"role": "main"}, "plain": {}}
        # No output: the remote backend refuses one.
        specs = [
            BuildSpec(name=name, source=FileSetSource(fileset="fs-a"), labels=spec_labels)
            for name, spec_labels in labels.items()
        ]

        result = await _submit(
            client, build_set=BuildSet(name="demo", revision=1, build_specs=specs), backend=case.backend
        )

        assert {image.provenance.spec: image.labels for image in result.images} == {
            "side": {"role": "helper", "team": "evals"},
            "main": {},
            "plain": {},
        }
        assert client.rows["demo-1.side"].labels == {"role": "helper", "team": "evals"}

    def test_a_row_written_before_labels_were_recorded_has_none(self) -> None:
        stored = ContainerImage(
            name="demo-1",
            workspace="default",
            registry="reg.example.com",
            repository="team/demo",
            provenance=Provenance(
                build_set="demo", revision=1, job="default/builder-demo-1", request_digest="sha256:" + "a" * 64
            ),
        ).model_dump(mode="json")
        del stored["labels"]

        assert ContainerImage.model_validate(stored).labels == {}


class TestResubmission:
    """Settled by the unique-name index, not a read-then-write, and by the request digest: a job found under
    the build's name is taken only if it carries this request's digest, and refused otherwise."""

    @pytest.mark.asyncio
    async def test_the_same_request_again_adopts_the_rows_and_the_job(self, case: Case) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs, case.request(), backend=case.backend)
        client.events.clear()

        second = await _submit(client, jobs, case.request(), backend=case.backend)
        # Nothing is created, and nothing written: not even an attempt at the job.
        assert client.events == [
            "get_job:builder-demo-1",
            "conflict:demo-1.img0",
            "get:demo-1.img0",
            "conflict:demo-1.img1",
            "get:demo-1.img1",
        ]
        assert [i.name for i in second.images] == [i.name for i in first.images]
        assert len(client.rows) == 2 and len(jobs.jobs) == 1

    @pytest.mark.asyncio
    async def test_a_different_request_at_the_same_revision_is_refused_and_adopts_nothing(self, case: Case) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, case.request(), backend=case.backend)
        client.events.clear()

        with pytest.raises(BuildConflict, match="new revision"):
            await _submit(client, jobs, case.request(fileset="fs-b"), backend=case.backend)
        assert client.events == ["get_job:builder-demo-1", "conflict:demo-1.img0", "get:demo-1.img0"]

    @pytest.mark.asyncio
    async def test_rows_waiting_at_a_destination_the_builder_no_longer_publishes_to_are_refused(self) -> None:
        """The push step would refuse them, so submit does, before creating a job, while the caller can choose."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, config=_config())
        del jobs.jobs["builder-demo-1"]  # The first job was never created: its rows wait on a retry.
        client.events.clear()

        with pytest.raises(BuildConflict, match=r"now publishes to new\.example\.com/.*new revision"):
            await _submit(client, jobs, config=_config(registry="new.example.com"))
        assert "create_job" not in client.events and not jobs.jobs
        assert all(row.status == "pending" and row.registry == "reg.example.com" for row in client.rows.values())

    @pytest.mark.asyncio
    async def test_rows_waiting_on_their_own_live_job_rejoin_it_wherever_the_builder_now_publishes(self) -> None:
        """That job pushes where it was compiled, which is where its rows are: nothing new is started."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs, config=_config())
        client.events.clear()

        second = await _submit(client, jobs, config=_config(registry="new.example.com"))
        assert second.job == first.job and "create_job" not in client.events
        assert {row.registry for row in second.images} == {"reg.example.com"}
        assert len(jobs.jobs) == 1

    @pytest.mark.asyncio
    async def test_rows_already_settled_are_adopted_wherever_they_are(self) -> None:
        """The push step skips a row that isn't waiting, so where it was published doesn't matter."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, config=_config())
        for row in client.rows.values():
            row.status = "ready"
        del jobs.jobs["builder-demo-1"]

        result = await _submit(client, jobs, config=_config(registry="new.example.com"))
        assert {row.registry for row in result.images} == {"reg.example.com"}

    @pytest.mark.asyncio
    async def test_rows_written_before_a_collision_are_failed(self, case: Case) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, case.request(names=["img0"]), backend=case.backend)
        client.events.clear()

        with pytest.raises(BuildConflict, match="new revision"):
            await _submit(client, jobs, case.request(names=["extra", "img0"]), backend=case.backend)
        assert client.events == [
            "get_job:builder-demo-1",
            "create:demo-1.extra",
            "conflict:demo-1.img0",
            "get:demo-1.img0",
            "update:demo-1.extra:failed",
        ]
        assert client.rows["demo-1.img0"].status == "pending"

    @pytest.mark.asyncio
    async def test_a_job_name_held_by_another_request_is_refused_and_its_rows_failed(self, case: Case) -> None:
        """Left pending, they would wait on a job this request didn't create."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        jobs.jobs["builder-demo-1"] = CreateHelixJobRequest.model_construct(
            name="builder-demo-1", custom_fields={"owner": "someone"}
        )
        with pytest.raises(BuildConflict, match="held by a job this request did not create"):
            await _submit(client, jobs, case.request(), backend=case.backend)
        assert client.events == [
            "get_job:builder-demo-1",
            "create:demo-1.img0",
            "create:demo-1.img1",
            "job_conflict",
            "get_job:builder-demo-1",
            "update:demo-1.img0:failed",
            "update:demo-1.img1:failed",
        ]
        assert all(row.status_detail and "held by a job" in row.status_detail for row in client.rows.values())

    @pytest.mark.asyncio
    async def test_submitting_again_into_the_held_name_writes_nothing_more(self, case: Case) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        jobs.jobs["builder-demo-1"] = CreateHelixJobRequest.model_construct(
            name="builder-demo-1", custom_fields={"owner": "someone"}
        )
        with pytest.raises(BuildConflict):
            await _submit(client, jobs, case.request(), backend=case.backend)
        client.events.clear()

        # Its rows failed with the first refusal, so they are refused as failed now.
        with pytest.raises(BuildConflict, match="already failed. Submit a new revision"):
            await _submit(client, jobs, case.request(), backend=case.backend)
        assert not [event for event in client.events if event.startswith("update")]

    @pytest.mark.asyncio
    async def test_a_row_that_changed_meanwhile_is_left_as_it_is(self, case: Case) -> None:
        client = FakeEntityClient()
        client.changed.add("demo-1.img0")
        jobs = FakeJobs(client.events)
        jobs.jobs["builder-demo-1"] = CreateHelixJobRequest.model_construct(
            name="builder-demo-1", custom_fields={"owner": "someone"}
        )
        with pytest.raises(BuildConflict):
            await _submit(client, jobs, case.request(), backend=case.backend)
        assert client.events[-2:] == ["update_conflict:demo-1.img0", "update:demo-1.img1:failed"]


class TestWhoseRowsAndJobs:
    """A resubmit reuses rows and a job only when the job that builds them can complete them: its push step acts
    for the job's creator, and may complete only rows that person submitted."""

    @pytest.mark.asyncio
    async def test_another_members_build_is_reused_while_its_job_exists(self) -> None:
        """As Evals does, for an image another user already built or is building."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs)
        again = await _submit(client, jobs, as_user="bob")
        assert again.job == first.job
        assert [image.name for image in again.images] == [image.name for image in first.images]
        assert list(jobs.jobs) == [first.job]

    @pytest.mark.asyncio
    async def test_another_members_waiting_rows_are_refused_rather_than_given_a_job_that_cannot_complete_them(
        self,
    ) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]  # Never created: alice's rows wait on her retry.
        with pytest.raises(BuildConflict, match="submitted by alice.*new revision"):
            await _submit(client, jobs, as_user="bob")
        assert not jobs.jobs
        assert all(row.status == "pending" for row in client.rows.values()), "alice's rows are hers to retry"

    @pytest.mark.asyncio
    async def test_failed_rows_are_refused_rather_than_built_for_nothing(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]
        client.rows["demo-1.img0"].status = "failed"
        with pytest.raises(BuildConflict, match="demo-1.img0 already failed.*new revision"):
            await _submit(client, jobs)
        assert not jobs.jobs

    @pytest.mark.asyncio
    async def test_a_job_someone_else_created_under_this_requests_name_and_digest_is_not_adopted(self) -> None:
        """Whoever creates a job sets its digest, so the digest alone can't show the job is this request's."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        jobs.user = "mallory"
        planted = await _submit(FakeEntityClient(), jobs, as_user="mallory")
        assert planted.job == "builder-demo-1"
        with pytest.raises(BuildConflict, match="held by a job this request did not create"):
            await _submit(client, jobs)
        assert jobs.creators["builder-demo-1"] == "mallory"
        assert {row.status for row in client.rows.values()} == {"failed"}

    @pytest.mark.asyncio
    async def test_a_job_taking_the_name_during_a_retry_leaves_the_earlier_attempts_rows_alone(self) -> None:
        """Only rows the refused attempt wrote are failed, as when the lookup finds the job: the earlier attempt's
        stay pending, so their submitter can retry once the name is free again."""

        class TakenMeanwhile(FakeJobs):
            async def create_job(self, request: CreateHelixJobRequest) -> CreateHelixJobRequest:
                assert request.name is not None
                if request.name not in self.jobs:
                    self.jobs[request.name] = request
                    self.creators[request.name] = "mallory"
                return await super().create_job(request)

        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]  # Never created: the rows wait on alice's retry.
        taken = TakenMeanwhile(client.events)

        with pytest.raises(BuildConflict, match="held by a job this request did not create"):
            await _submit(client, taken)

        assert {row.status for row in client.rows.values()} == {"pending"}

    @pytest.mark.asyncio
    async def test_a_retry_of_that_refusal_is_refused_too(self) -> None:
        """The platform client retries a 409. The first refusal failed the rows, and the job still can't be the
        one that built them: its creator didn't submit them."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        jobs.user = "mallory"
        await _submit(FakeEntityClient(), jobs, as_user="mallory")
        with pytest.raises(BuildConflict):
            await _submit(client, jobs)
        with pytest.raises(BuildConflict, match="held by a job this request did not create"):
            await _submit(client, jobs)

    @pytest.mark.asyncio
    async def test_with_platform_auth_off_nobody_owns_anything(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs, as_user=None)
        del jobs.jobs["builder-demo-1"]
        again = await _submit(client, jobs, as_user=None)
        assert again.job == first.job and list(jobs.jobs) == [first.job]

    @pytest.mark.asyncio
    async def test_a_jobs_409_for_another_reason_is_reported_as_itself_and_the_rows_left_to_retry(self) -> None:
        """Not read as a taken name: Jobs also answers 409 for, say, a secret deleted since submit checked it, or
        storage it's still reclaiming. The rows stay pending, so the same request can be retried; left alone, they
        fail when a read finds them with no job."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        jobs.refusal = "secret default/builder-signing-key no longer exists"
        with pytest.raises(JobsRefused, match="Jobs refused the job: secret default/builder-signing-key"):
            await _submit(client, jobs)
        assert {row.status for row in client.rows.values()} == {"pending"}
        jobs.refusal = None
        retried = await _submit(client, jobs)
        assert list(jobs.jobs) == [retried.job]

    @pytest.mark.asyncio
    async def test_a_create_only_callers_retry_leaves_its_live_jobs_rows_alone(self) -> None:
        """It can't read the job that holds the name, so it can't tell whose it is: it says so, and writes nothing."""

        class CreateOnlyJobs(FakeJobs):
            async def get_job(self, name: str) -> ExistingJob:
                raise PermissionDeniedError(
                    httpx.Response(403, json={"detail": "jobs.read"}, request=httpx.Request("GET", "http://j"))
                )

        client = FakeEntityClient()
        jobs = CreateOnlyJobs(client.events)
        await _submit(client, jobs)
        with pytest.raises(JobsRefused, match="Jobs refused the job"):
            await _submit(client, jobs)
        assert {row.status for row in client.rows.values()} == {"pending"}

    @pytest.mark.asyncio
    async def test_another_members_ready_build_is_returned_though_its_job_is_gone(self) -> None:
        """A ready image needs no completing, so whose it is doesn't matter: Evals reuses it rather than rebuild."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]
        for row in client.rows.values():
            row.status = "ready"
        again = await _submit(client, jobs, as_user="bob")
        assert [image.name for image in again.images] == [image.name for image in first.images]
        assert {image.status for image in again.images} == {"ready"}
        assert not jobs.jobs, "a job would rebuild them, and its push step can't complete alice's rows"

    @pytest.mark.asyncio
    async def test_a_build_that_is_all_ready_is_returned_without_a_new_job(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]
        for row in client.rows.values():
            row.status = "ready"
        again = await _submit(client, jobs)
        assert again.job == first.job
        assert {image.status for image in again.images} == {"ready"}
        assert not jobs.jobs

    @pytest.mark.asyncio
    async def test_a_job_finishing_only_its_creators_rows_is_reused_beside_anothers_ready_row(self) -> None:
        """Its push step skips ready rows, so only the waiting ones need be its creator's."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]
        client.rows["demo-1.img0"].status = "ready"
        client.rows["demo-1.img1"]._created_by = "bob"
        await _submit(client, jobs, as_user="bob")  # Creates bob's job, for his waiting row.
        again = await _submit(client, jobs, as_user="bob")
        assert again.job == first.job
        client.rows["demo-1.img1"].status = "ready"
        assert (await _submit(client, jobs, as_user="bob")).job == first.job

    @pytest.mark.asyncio
    async def test_a_build_only_partly_ready_still_gets_a_job(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, _set(n=2))
        del jobs.jobs["builder-demo-1"]
        client.rows["demo-1.img0"].status = "ready"
        await _submit(client, jobs, _set(n=2))
        assert list(jobs.jobs) == ["builder-demo-1"]


class TestReturningAnotherMembersImages:
    """Submit returns rows another member submitted. Reading them needs the image read permission and scope,
    which a caller may lack while still able to submit builds, so submit checks it as the caller."""

    @pytest.mark.asyncio
    async def test_a_caller_who_cannot_read_images_does_not_get_another_members_build(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        with pytest.raises(UnreadableImages, match="submitted by someone else"):
            await _submit(client, jobs, as_user="bob", images_readable=False)
        assert list(jobs.jobs) == ["builder-demo-1"]
        assert all(row.status == "pending" for row in client.rows.values())

    @pytest.mark.asyncio
    async def test_nor_another_members_ready_build(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        del jobs.jobs["builder-demo-1"]
        for row in client.rows.values():
            row.status = "ready"
        with pytest.raises(UnreadableImages):
            await _submit(client, jobs, as_user="bob", images_readable=False)

    @pytest.mark.asyncio
    async def test_a_caller_who_can_read_images_is_checked_once(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs, _set(n=2))
        checked: list[str] = []
        again = await _submit(client, jobs, _set(n=2), as_user="bob", images_checked=checked)
        assert [image.name for image in again.images] == [image.name for image in first.images]
        assert checked == ["demo-1.img0"]

    @pytest.mark.asyncio
    async def test_the_callers_own_rows_are_returned_without_a_check(self) -> None:
        """They were returned to the caller when first submitted."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        checked: list[str] = []
        await _submit(client, jobs, images_readable=False, images_checked=checked)
        assert checked == []

    @pytest.mark.asyncio
    async def test_with_platform_auth_off_nothing_is_checked(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, as_user=None)
        checked: list[str] = []
        await _submit(client, jobs, as_user=None, images_readable=False, images_checked=checked)
        assert checked == []


class TestRefusals:
    @pytest.mark.asyncio
    async def test_a_deployment_that_cannot_build_writes_nothing(self) -> None:
        client = FakeEntityClient()
        with pytest.raises(BackendRejectedError, match="builder.registry"):
            await _submit(client, config=_config(registry=None))
        assert client.events == []

    @pytest.mark.asyncio
    async def test_a_secret_the_push_step_needs_but_the_caller_cannot_read_writes_nothing(self) -> None:
        client = FakeEntityClient()
        with pytest.raises(MissingSecrets, match="default/builder-signing-key$"):
            await _submit(client, unreadable=frozenset({"default/builder-signing-key"}))
        assert client.events == []

    @pytest.mark.asyncio
    async def test_a_workspace_qualified_secret_is_checked_in_its_own_workspace(self) -> None:
        client = FakeEntityClient()
        config = _config(signing_key_secret="system/builder-signing-key")
        with pytest.raises(MissingSecrets, match="system/builder-signing-key$"):
            await _submit(client, config=config, unreadable=frozenset({"system/builder-signing-key"}))
        assert client.events == []

    @pytest.mark.asyncio
    async def test_a_context_fileset_the_caller_cannot_read_writes_nothing(self, case: Case) -> None:
        client = FakeEntityClient()
        with pytest.raises(UnreadableFilesets, match="default/fs-a$"):
            await _submit(
                client, build_set=case.request(), backend=case.backend, unreadable_filesets=frozenset({"default/fs-a"})
            )
        assert client.events == ["get_job:builder-demo-1"]

    @pytest.mark.asyncio
    async def test_a_mount_fileset_the_caller_cannot_read_writes_nothing(self) -> None:
        client = FakeEntityClient()
        build_set = BuildSet(
            name="demo",
            revision=1,
            build_specs=[
                BuildSpec(
                    name="img0",
                    source=FileSetSource(fileset="fs-a"),
                    output=BuildOutput(repository="team/img0", tag="v1"),
                    mounts=[BuildMount(source=FileSetSource(fileset="tools/fs-tools"), target="/mnt/tools")],
                )
            ],
        )
        with pytest.raises(UnreadableFilesets, match="tools/fs-tools$"):
            await _submit(client, build_set=build_set, unreadable_filesets=frozenset({"tools/fs-tools"}))
        assert client.events == ["get_job:builder-demo-1"]

    @pytest.mark.asyncio
    async def test_a_resubmit_whose_job_exists_is_adopted_though_its_fileset_is_gone(self, case: Case) -> None:
        """The first submit checked the filesets and created the job; a resubmit only returns what it made."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        first = await _submit(client, jobs, case.request(), backend=case.backend)
        again = await _submit(
            client, jobs, case.request(), backend=case.backend, unreadable_filesets=frozenset({"default/fs-a"})
        )
        assert again.job == first.job
        assert [image.name for image in again.images] == [image.name for image in first.images]
        assert list(jobs.jobs) == [first.job]

    @pytest.mark.asyncio
    async def test_a_resubmit_whose_job_exists_asks_files_nothing_and_creates_no_job(self) -> None:
        """So Files being down can't fail it, and nothing it does reads a fileset."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs)
        checked: list[str] = []
        client.events.clear()
        await _submit(client, jobs, filesets_checked=checked)
        assert checked == []
        assert "create_job" not in client.events and "job_conflict" not in client.events

    @pytest.mark.asyncio
    async def test_a_job_deleted_after_the_lookup_is_not_created_again_unchecked(self) -> None:
        """The job was there when the fileset check was skipped; if it's gone by now, nothing recreates it."""

        class VanishingJobs(FakeJobs):
            async def get_job(self, name: str) -> ExistingJob:
                job = await super().get_job(name)
                del self.jobs[name]
                return job

        client = FakeEntityClient()
        first = FakeJobs(client.events)
        await _submit(client, first)
        jobs = VanishingJobs(client.events)
        jobs.jobs, jobs.creators = dict(first.jobs), dict(first.creators)
        await _submit(client, jobs, unreadable_filesets=frozenset({"default/fs-a"}))
        assert jobs.jobs == {}

    @pytest.mark.asyncio
    async def test_a_caller_who_may_create_jobs_but_not_read_them_can_still_submit(self) -> None:
        """The lookup for a job to reuse is refused; a refusal means there's none to reuse, so the filesets are
        checked and the job created, as on any first submit."""

        class CreateOnlyJobs(FakeJobs):
            async def get_job(self, name: str) -> ExistingJob:
                raise PermissionDeniedError(
                    httpx.Response(403, json={"detail": "jobs.read"}, request=httpx.Request("GET", "http://j"))
                )

        client = FakeEntityClient()
        jobs = CreateOnlyJobs(client.events)
        checked: list[str] = []
        result = await _submit(client, jobs, filesets_checked=checked)
        assert checked == ["default/fs-a"]
        assert list(jobs.jobs) == [result.job]

    @pytest.mark.asyncio
    async def test_a_job_another_request_holds_does_not_excuse_an_unreadable_fileset(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, _set())
        with pytest.raises(UnreadableFilesets):
            await _submit(client, jobs, _set(tag="v2"), unreadable_filesets=frozenset({"default/fs-a"}))

    @pytest.mark.asyncio
    async def test_each_fileset_is_checked_once_in_its_own_workspace(self) -> None:
        client = FakeEntityClient()
        checked: list[str] = []
        await _submit(client, build_set=_set(3, fileset="shared/fs-a"), filesets_checked=checked)
        assert checked == ["shared/fs-a"]

    @pytest.mark.asyncio
    async def test_a_secret_the_deployment_turned_off_is_not_required(self) -> None:
        client = FakeEntityClient()
        unreadable = frozenset({"default/builder-signing-key"})
        await _submit(client, config=_config(signing_key_secret=None), unreadable=unreadable)
        assert client.events[-1] == "create_job"

    @pytest.mark.asyncio
    async def test_a_request_the_plan_refuses_writes_nothing(self) -> None:
        client = FakeEntityClient()
        build_set = BuildSet(
            name="demo",
            revision=1,
            build_specs=[
                BuildSpec(
                    name=f"img{i}",
                    source=FileSetSource(fileset="fs-a"),
                    output=BuildOutput(repository="team/same", tag="v1"),
                )
                for i in range(2)
            ],
        )
        with pytest.raises(InvalidBuildRequest, match="both publish"):
            await _submit(client, build_set=build_set)
        assert client.events == []


class TestTheJobRequest:
    @pytest.mark.asyncio
    async def test_the_job_names_this_service(self, case: Case) -> None:
        """And carries the request's digest, which a resubmit that finds the job compares with its own."""
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        await _submit(client, jobs, case.request(), backend=case.backend)
        request = jobs.jobs["builder-demo-1"]
        assert request.source == JOB_SOURCE
        assert request.custom_fields == {"images": ["demo-1.img0", "demo-1.img1"], "request_digest": case.digest}

    @pytest.mark.asyncio
    async def test_each_row_resolves_the_tag_its_own_image_pushes_and_no_other(self) -> None:
        client = FakeEntityClient()
        jobs = FakeJobs(client.events)
        result = await _submit(client, jobs, _set(3))
        push = PushStepConfig.model_validate(jobs.jobs["builder-demo-1"].platform_spec.steps[2].config)
        pushed = [image.refs for image in push.images]

        for index, row in enumerate(result.images):
            tag = compose_system_tag(row.workspace, row.name)
            owners = [i for i, tags in enumerate(pushed) if any(t.endswith(f":{tag}") for t in tags)]
            assert owners == [index], f"row {row.name} tag {tag!r} is pushed by images {owners}"


UBUNTU = "docker.io/library/ubuntu:24.04"
UBUNTU_AMD64 = "sha256:" + "c" * 64


def _copy_set(*images: str, build: bool = False) -> BuildSet:
    specs = [BuildSpec(name=f"copy{i}", source=ImageSource(image=image)) for i, image in enumerate(images)]
    if build:
        specs.append(BuildSpec(name="built", source=FileSetSource(fileset="fs-a")))
    return BuildSet(name="demo", revision=1, build_specs=specs)


class TestCopies:
    @pytest.mark.asyncio
    async def test_a_copy_records_the_manifest_its_tag_named_at_submit(self) -> None:
        entities = FakeEntityClient()
        result = await _submit(entities, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UBUNTU_AMD64})

        upstream = result.images[0].provenance.upstream
        assert upstream is not None
        assert (upstream.image, upstream.manifest_digest) == (UBUNTU, UBUNTU_AMD64)
        assert entities.events[:2] == ["get:demo-1.copy0", f"resolve:{UBUNTU}:linux/amd64"]

    @pytest.mark.asyncio
    async def test_a_resubmitted_copy_reuses_its_pinned_digest_without_asking_the_registry(self) -> None:
        """Evals resubmits a copy every time a task needs it, so a rate limit there mustn't fail an image we have."""
        entities = FakeEntityClient()
        jobs = FakeJobs(entities.events)
        await _submit(entities, jobs, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UBUNTU_AMD64})
        resolved_once = entities.events.count(f"resolve:{UBUNTU}:linux/amd64")

        result = await _submit(
            entities, jobs, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UpstreamError("429 rate limited")}
        )

        assert entities.events.count(f"resolve:{UBUNTU}:linux/amd64") == resolved_once == 1
        upstream = result.images[0].provenance.upstream
        assert upstream is not None and upstream.manifest_digest == UBUNTU_AMD64

    @pytest.mark.asyncio
    async def test_a_retry_after_a_failed_job_creation_pins_the_digest_its_rows_hold(self) -> None:
        """A tag that moved between the two submits doesn't split the rows and the job across two digests."""
        entities = FakeEntityClient()

        class _Unavailable(FakeJobs):
            async def create_job(self, request: CreateHelixJobRequest) -> CreateHelixJobRequest:
                raise RuntimeError("jobs unavailable")

        with pytest.raises(RuntimeError):
            await _submit(
                entities,
                _Unavailable(entities.events),
                build_set=_copy_set("ubuntu:24.04"),
                upstream={UBUNTU: UBUNTU_AMD64},
            )
        jobs = FakeJobs(entities.events)
        await _submit(entities, jobs, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: "sha256:" + "e" * 64})

        fetch = FetchStepConfig.model_validate(next(iter(jobs.jobs.values())).platform_spec.steps[0].config)
        assert [i.ref for i in fetch.imports] == [f"docker.io/library/ubuntu@{UBUNTU_AMD64}"]

    @pytest.mark.asyncio
    async def test_a_copy_whose_name_another_request_holds_conflicts_without_asking_the_registry(self) -> None:
        """The request is a conflict whatever the registry says, so a registry failure mustn't hide it."""
        built_first = BuildSet(
            name="demo", revision=1, build_specs=[BuildSpec(name="copy0", source=FileSetSource(fileset="fs-a"))]
        )
        entities = FakeEntityClient()
        await _submit(entities, build_set=built_first)
        events_before = list(entities.events)

        with pytest.raises(BuildConflict, match="different request"):
            await _submit(
                entities, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UpstreamError("429 rate limited")}
            )

        assert entities.events[len(events_before) :] == ["get:demo-1.copy0"]

    @pytest.mark.asyncio
    async def test_a_new_revision_resolves_its_copies_again(self) -> None:
        entities = FakeEntityClient()
        await _submit(entities, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UBUNTU_AMD64})
        next_revision = _copy_set("ubuntu:24.04")
        next_revision.revision = 2

        result = await _submit(entities, build_set=next_revision, upstream={UBUNTU: "sha256:" + "e" * 64})

        upstream = result.images[0].provenance.upstream
        assert upstream is not None and upstream.manifest_digest == "sha256:" + "e" * 64

    @pytest.mark.asyncio
    async def test_a_set_of_copies_pulls_and_pushes_without_a_build_step(self) -> None:
        entities = FakeEntityClient()
        jobs = FakeJobs(entities.events)
        await _submit(entities, jobs, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: UBUNTU_AMD64})

        steps = next(iter(jobs.jobs.values())).platform_spec.steps
        assert [step.name for step in steps] == ["fetch", "push"]
        fetch = FetchStepConfig.model_validate(steps[0].config)
        assert fetch.sources == []
        assert [(i.image, i.ref, i.platform) for i in fetch.imports] == [
            ("demo-1.copy0", f"docker.io/library/ubuntu@{UBUNTU_AMD64}", "linux/amd64")
        ]
        assert PushStepConfig.model_validate(steps[1].config).images[0].expected_digest == UBUNTU_AMD64

    @pytest.mark.asyncio
    async def test_a_set_mixing_copies_and_builds_builds_only_the_builds(self) -> None:
        entities = FakeEntityClient()
        jobs = FakeJobs(entities.events)
        await _submit(entities, jobs, build_set=_copy_set("ubuntu:24.04", build=True), upstream={UBUNTU: UBUNTU_AMD64})

        steps = next(iter(jobs.jobs.values())).platform_spec.steps
        assert [step.name for step in steps] == ["fetch", "build", "push"]
        groups = SuperviseStepConfig.model_validate(steps[1].config).groups
        assert [image.image for group in groups for image in group.images] == ["demo-1.built"]
        pushed = PushStepConfig.model_validate(steps[2].config).images
        assert [(image.image, image.expected_digest) for image in pushed] == [
            ("demo-1.copy0", UBUNTU_AMD64),
            ("demo-1.built", None),
        ]

    @pytest.mark.asyncio
    async def test_a_copy_from_a_registry_the_deployment_does_not_allow_writes_nothing(self) -> None:
        entities = FakeEntityClient()
        with pytest.raises(BackendRejectedError, match="registry.example.org"):
            await _submit(entities, build_set=_copy_set("registry.example.org/app:1"))
        assert entities.events == []

    @pytest.mark.asyncio
    async def test_an_empty_allowlist_refuses_every_copy(self) -> None:
        with pytest.raises(BackendRejectedError, match="allowed: none"):
            await _submit(FakeEntityClient(), build_set=_copy_set("ubuntu:24.04"), config=_config(import_registries=[]))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure", "error"),
        [
            (UpstreamNotFound("no linux/amd64 image"), InvalidBuildRequest),
            (UpstreamError("timed out"), UpstreamUnavailable),
        ],
    )
    async def test_an_image_that_does_not_resolve_writes_nothing(
        self, failure: Exception, error: type[Exception]
    ) -> None:
        entities = FakeEntityClient()
        with pytest.raises(error, match="demo-1.copy0"):
            await _submit(entities, build_set=_copy_set("ubuntu:24.04"), upstream={UBUNTU: failure})
        assert entities.events == ["get:demo-1.copy0", f"resolve:{UBUNTU}:linux/amd64"]


class TestPlatforms:
    """A spec that names no platform is built for the deployment's `default_platform`."""

    @staticmethod
    def _supervise_platforms(jobs: FakeJobs) -> list[str]:
        steps = next(iter(jobs.jobs.values())).platform_spec.steps
        supervise = next(step for step in steps if step.name == "build")
        return [i.platform for g in SuperviseStepConfig.model_validate(supervise.config).groups for i in g.images]

    @pytest.mark.asyncio
    async def test_the_default_platform_builds_a_spec_that_names_none(self) -> None:
        entities = FakeEntityClient()
        jobs = FakeJobs(entities.events)
        await _submit(entities, jobs, build_set=_set(1), config=_config(default_platform="linux/arm64"))

        assert self._supervise_platforms(jobs) == ["linux/arm64"]
        assert next(iter(jobs.jobs.values())).spec["build_specs"][0]["platform"] == "linux/arm64"

    @pytest.mark.asyncio
    async def test_a_spec_that_names_a_platform_keeps_it(self) -> None:
        entities = FakeEntityClient()
        jobs = FakeJobs(entities.events)
        build_set = _set(1)
        build_set.build_specs[0].platform = "linux/amd64"
        await _submit(entities, jobs, build_set=build_set, config=_config(default_platform="linux/arm64"))

        assert self._supervise_platforms(jobs) == ["linux/amd64"]

    @pytest.mark.asyncio
    async def test_a_copy_resolves_the_default_platform(self) -> None:
        entities = FakeEntityClient()
        await _submit(
            entities,
            build_set=_copy_set("ubuntu:24.04"),
            config=_config(default_platform="linux/arm64"),
            upstream={UBUNTU: UBUNTU_AMD64},
        )

        assert entities.events[:2] == ["get:demo-1.copy0", f"resolve:{UBUNTU}:linux/arm64"]

    @pytest.mark.asyncio
    async def test_naming_the_default_is_the_same_request_as_naming_nothing(self) -> None:
        """Requests from before the default was configurable, which left it out, keep their digest."""
        explicit = _set(1)
        explicit.build_specs[0].platform = "linux/amd64"
        result = await _submit(FakeEntityClient(), build_set=_set(1))

        assert result.images[0].provenance.request_digest == request_digest(explicit)


class TestTheRequestDigest:
    """What a row records of the request that wrote it, and what a submit of its revision is compared with."""

    @pytest.mark.parametrize(
        ("minimal", "with_defaults", "digest"),
        [
            pytest.param(
                BuildSet(
                    name="demo",
                    revision=1,
                    build_specs=[
                        BuildSpec(
                            name="img0",
                            source=FileSetSource(fileset="fs-a"),
                            output=BuildOutput(repository="team/img0", tag="v1"),
                            mounts=[BuildMount(source=FileSetSource(fileset="fs-tools"), target="/mnt/tools")],
                        )
                    ],
                ),
                BuildSet(
                    name="demo",
                    revision=1,
                    build_specs=[
                        BuildSpec(
                            name="img0",
                            source=FileSetSource(fileset="fs-a", archive=None, context_path=None),
                            output=BuildOutput(repository="team/img0", tag="v1"),
                            dockerfile="Dockerfile",
                            mounts=[
                                BuildMount(
                                    source=FileSetSource(fileset="fs-tools", archive=None, context_path=None),
                                    target="/mnt/tools",
                                )
                            ],
                            platform="linux/amd64",
                            # The default role: dropped, as empty labels are, so the digest is unchanged.
                            labels={"role": "main"},
                        )
                    ],
                ),
                "sha256:290ca8914aa9b5fda58ba891643c8060fbeb2c4f2e7dd391914db321b65546fb",
                id="a-build-from-a-fileset",
            ),
            pytest.param(
                BuildSet(
                    name="demo",
                    revision=1,
                    build_specs=[
                        BuildSpec(
                            name="img0",
                            source=FileSetSource(fileset="fs-a"),
                            labels={"role": "helper", "team": "evals"},
                        )
                    ],
                ),
                BuildSet(
                    name="demo",
                    revision=1,
                    build_specs=[
                        BuildSpec(
                            name="img0",
                            source=FileSetSource(fileset="fs-a", archive=None, context_path=None),
                            output=None,
                            dockerfile="Dockerfile",
                            mounts=[],
                            platform="linux/amd64",
                            labels={"role": "helper", "team": "evals"},
                        )
                    ],
                ),
                "sha256:16071722343a49dc16a85d75cfa0f072521b328cb7bb267160e784f78907d1f4",
                id="a-build-with-labels",
            ),
            pytest.param(
                BuildSet(name="demo", revision=1, build_specs=[BuildSpec(source=ImageSource(image="ubuntu:24.04"))]),
                BuildSet(
                    name="demo",
                    revision=1,
                    build_specs=[
                        # All but `dockerfile`, which a copy may not name: its digest covers the default all the same.
                        BuildSpec(
                            name=None,
                            source=ImageSource(type="image", image="ubuntu:24.04"),
                            output=None,
                            mounts=[],
                            platform="linux/amd64",
                        )
                    ],
                ),
                "sha256:2e300f4aed45e158f0951621e148c03b8e7a15fd6c663204fc91bcd273267fbf",
                id="a-copy",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_request_keeps_the_digest_its_rows_record(
        self, minimal: BuildSet, with_defaults: BuildSet, digest: str
    ) -> None:
        """Pins the request digest: the hash a row records of the request that built it.

        A resubmitted revision only matches its row while that digest is unchanged, so if the
        digest moves, every revision already submitted gets refused. Tests that compute the
        expected digest with ``request_digest`` can't catch that, so the values here are hardcoded.

        Each case gives a request as a caller would send it (``minimal``), the same request with
        every default written out (``with_defaults``), and the expected digest. Both must hash
        to it, and submitting ``minimal`` must record it on the row.
        """
        assert request_digest(with_defaults) == digest
        # As a submit computes it: over the request with the deployment's default platform filled in.
        assert request_digest(minimal.with_default_platform("linux/amd64")) == digest
        # And as a submit stores it, for a build in this cluster: the remote backend takes neither request, and
        # the one it does take is written out on its ``case``. Only the copy asks a registry what its tag names.
        result = await _submit(FakeEntityClient(), build_set=minimal, upstream={UBUNTU: UBUNTU_AMD64})
        assert [image.provenance.request_digest for image in result.images] == [digest]
