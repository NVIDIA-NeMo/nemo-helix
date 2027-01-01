# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The builder's routes, over HTTP, with the entity store faked."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from nemo_builder_plugin import service
from nemo_builder_plugin.completion import Caller, current_caller, submit_refusal
from nemo_builder_plugin.config import BuilderConfig
from nemo_builder_plugin.entities import ContainerImage, Provenance, UpstreamImage
from nemo_builder_plugin.service import BuilderService, get_settle
from nemo_builder_plugin.settle import settle
from nemo_builder_plugin.submit import ExistingJob, JobsRefused, SubmitResult, UnreadableFilesets, UnreadableImages
from nemo_helix_plugin.authz import CallerKind, get_path_rules
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.dependencies import get_nemo_client, get_request_authorizer
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError, get_entity_client
from nemo_helix_plugin.jobs.schemas import HelixJobStatus


def _app(
    entities: AsyncMock,
    caller: Caller = Caller(auth=False),
    job_status: AsyncMock | None = None,
    builder: AsyncMock | None = None,
) -> FastAPI:
    """``entities`` is the caller's entity store; ``builder`` the builder's, which settling writes through."""
    app = FastAPI()
    for spec in BuilderService().get_routers():
        app.include_router(spec.router, prefix=spec.prefix)
    app.dependency_overrides[get_entity_client] = lambda: entities
    app.dependency_overrides[current_caller] = lambda: caller
    app.dependency_overrides[get_request_authorizer] = lambda: AsyncMock()
    # Every build job still running, unless a test says otherwise.
    jobs = job_status or AsyncMock(return_value=HelixJobStatus.ACTIVE)
    rows = builder or AsyncMock(update=AsyncMock(side_effect=lambda updated: updated))

    async def settle_as_builder(image: ContainerImage) -> ContainerImage:
        return (await settle(rows, [image], jobs))[0]

    app.dependency_overrides[get_settle] = lambda: settle_as_builder
    return app


def _empty_page() -> MagicMock:
    page = MagicMock()
    page.data = []
    return page


class TestListingOneJobsImages:
    def test_a_job_and_a_status_filter_on_the_stored_fields(self) -> None:
        entities = AsyncMock()
        entities.list.return_value = _empty_page()
        response = TestClient(_app(entities)).get(
            "/v2/workspaces/team-a/container-images", params={"job": "demo-1", "status": "pending"}
        )
        assert response.status_code == 200
        assert entities.list.await_args.kwargs["filter_obj"] == {
            "provenance.job": "team-a/demo-1",
            "status": "pending",
        }

    def test_a_build_set_and_a_revision_filter_on_the_stored_provenance(self) -> None:
        entities = AsyncMock()
        entities.list.return_value = _empty_page()
        response = TestClient(_app(entities)).get(
            "/v2/workspaces/team-a/container-images", params={"build_set": "demo", "revision": "1"}
        )
        assert response.status_code == 200
        assert entities.list.await_args.kwargs["filter_obj"] == {
            "provenance.build_set": "demo",
            "provenance.revision": 1,
        }

    @pytest.mark.parametrize("revision", ["0", "one"])
    def test_a_revision_that_no_set_can_have_is_refused(self, revision: str) -> None:
        entities = AsyncMock()
        response = TestClient(_app(entities)).get(
            "/v2/workspaces/team-a/container-images", params={"revision": revision}
        )
        assert response.status_code == 422
        entities.list.assert_not_awaited()

    def test_the_job_is_always_in_the_path_workspace(self) -> None:
        entities = AsyncMock()
        response = TestClient(_app(entities)).get(
            "/v2/workspaces/team-a/container-images", params={"job": "team-b/demo-1"}
        )
        assert response.status_code == 422
        entities.list.assert_not_awaited()

    @pytest.mark.parametrize("parameter", ["job", "build_set"])
    def test_a_filter_containing_nul_is_refused(self, parameter: str) -> None:
        entities = AsyncMock()
        entities.list.return_value = _empty_page()
        response = TestClient(_app(entities)).get(
            "/v2/workspaces/team-a/container-images", params={parameter: "demo\x00suffix"}
        )
        assert response.status_code == 422
        entities.list.assert_not_awaited()

    def test_no_filter_lists_the_workspace(self) -> None:
        entities = AsyncMock()
        entities.list.return_value = _empty_page()
        TestClient(_app(entities)).get("/v2/workspaces/team-a/container-images")
        assert entities.list.await_args.kwargs["filter_obj"] is None

    def test_an_unknown_status_is_refused(self) -> None:
        entities = AsyncMock()
        response = TestClient(_app(entities)).get("/v2/workspaces/team-a/container-images", params={"status": "done"})
        assert response.status_code == 422
        entities.list.assert_not_awaited()

    def test_the_deprecated_queued_status_still_filters(self) -> None:
        """0.10's builder wrote it, and a 0.10 client may still ask for it."""
        entities = AsyncMock()
        page = MagicMock()
        page.data = [_row().model_copy(update={"status": "queued"})]
        entities.list.return_value = page
        response = TestClient(_app(entities)).get("/v2/workspaces/team-a/container-images", params={"status": "queued"})
        assert response.status_code == 200
        assert entities.list.await_args.kwargs["filter_obj"] == {"status": "queued"}
        assert [image["status"] for image in response.json()] == ["queued"]

    def test_listing_returns_the_stored_status_and_asks_jobs_nothing(self) -> None:
        """Settling as it lists would move rows out of a `status` filter between pages: builder-settle does it."""
        entities = _entities(_row())
        page = MagicMock()
        page.data = [_row()]
        entities.list.return_value = page
        job_status = AsyncMock(return_value=HelixJobStatus.ERROR)
        response = TestClient(_app(entities, job_status=job_status)).get(
            "/v2/workspaces/ws-a/container-images", params={"status": "pending"}
        )
        assert response.status_code == 200
        assert [image["status"] for image in response.json()] == ["pending"]
        job_status.assert_not_awaited()
        entities.update.assert_not_awaited()


DIGEST = "sha256:" + "d" * 64
IMAGE = "/v2/workspaces/ws-a/container-images/build-1-0"
STEP = Caller(auth=True, actor="job-step", submitter="alice")
#: The push step without workload token exchange: the builder's own service principal, acting for the submitter.
SERVICE_STEP = Caller(auth=True, actor="service:builder", submitter="alice")


def _row(status: Literal["pending", "ready", "failed"] = "pending", digest: str | None = None) -> ContainerImage:
    row = ContainerImage(
        name="build-1-0",
        workspace="ws-a",
        registry="reg.example.com",
        repository="ws-a/app",
        provenance=Provenance(
            build_set="build",
            revision=1,
            job="ws-a/build-1",
            request_digest="sha256:" + "a" * 64,
        ),
    )
    row.status, row.digest = status, digest
    # What the entity store records for whoever created the row: the submit's effective principal.
    row._created_by = "alice"
    return row


def _entities(row: ContainerImage) -> AsyncMock:
    entities = AsyncMock()
    entities.get.return_value = row
    entities.update.side_effect = lambda updated: updated
    return entities


class TestComplete:
    def _post(self, row: ContainerImage, *, caller: Caller = Caller(auth=False), body: dict | None = None):
        entities = _entities(row)
        body = {"digest": DIGEST} if body is None else body
        response = TestClient(_app(entities, caller)).post(f"{IMAGE}/complete", json=body)
        return response, entities

    def test_the_pushed_digest_makes_the_image_ready(self) -> None:
        response, entities = self._post(_row())
        assert response.status_code == 200
        assert (response.json()["status"], response.json()["digest"]) == ("ready", DIGEST)
        assert response.json()["image_ref"] == f"reg.example.com/ws-a/app@{DIGEST}"
        entities.update.assert_awaited_once()

    def test_how_the_image_starts_is_recorded_with_it(self) -> None:
        runtime_config = {
            "entrypoint": ["/bin/bash", "-l", "-c"],
            "cmd": ["/app/run.sh"],
            "working_dir": "/app",
            "user": "agent",
        }
        response, _ = self._post(_row(), body={"digest": DIGEST, "runtime_config": runtime_config})
        assert response.status_code == 200
        assert response.json()["runtime_config"] == runtime_config

    def test_an_image_already_ready_at_that_digest_is_returned_as_it_is(self) -> None:
        response, entities = self._post(_row("ready", DIGEST))
        assert response.status_code == 200
        entities.update.assert_not_awaited()

    @staticmethod
    def _copy(monkeypatch: pytest.MonkeyPatch, backend: Literal["in-cluster", "remote"]) -> ContainerImage:
        """A pending copy of an image whose manifest isn't ``DIGEST``, on a deployment using ``backend``."""
        config = BuilderConfig.model_validate({"registry": "reg.example.com", "backend": backend})
        monkeypatch.setattr(service.BuilderConfig, "get", lambda: config)
        row = _row()
        row.provenance = row.provenance.model_copy(
            update={"upstream": UpstreamImage(image="docker.io/library/alpine", manifest_digest="sha256:" + "e" * 64)}
        )
        return row

    def test_an_in_cluster_copy_must_complete_at_the_digest_it_copies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response, entities = self._post(self._copy(monkeypatch, "in-cluster"))
        assert response.status_code == 409
        entities.update.assert_not_awaited()

    def test_a_remote_copy_completes_at_the_digest_its_service_published(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A remote build service builds a copy as `FROM` the manifest, so the digest it publishes is its own."""
        response, entities = self._post(self._copy(monkeypatch, "remote"))
        assert response.status_code == 200
        assert (response.json()["status"], response.json()["digest"]) == ("ready", DIGEST)
        entities.update.assert_awaited_once()

    @pytest.mark.parametrize("row", [_row("ready", "sha256:" + "e" * 64), _row("failed")])
    def test_an_image_that_settled_otherwise_is_a_409(self, row: ContainerImage) -> None:
        response, entities = self._post(row)
        assert response.status_code == 409
        entities.update.assert_not_awaited()

    @pytest.mark.parametrize("caller", [STEP, SERVICE_STEP], ids=["with-token-exchange", "without"])
    def test_a_job_step_acting_for_the_images_submitter_may_complete_it(self, caller: Caller) -> None:
        assert self._post(_row(), caller=caller)[0].status_code == 200

    @pytest.mark.parametrize(
        "caller",
        [
            Caller(auth=True, actor="alice"),
            Caller(auth=True, actor="job-step", submitter="bob"),
            Caller(auth=True, actor="service:builder"),
            Caller(auth=True, actor="service:builder", submitter="bob"),
        ],
        ids=["a-users-own-token", "a-step-acting-for-someone-else", "a-service-alone", "a-service-for-someone-else"],
    )
    def test_any_other_caller_is_a_403_and_nothing_is_written(self, caller: Caller) -> None:
        response, entities = self._post(_row(), caller=caller)
        assert response.status_code == 403
        entities.update.assert_not_awaited()

    def test_an_image_that_does_not_exist_is_a_404(self) -> None:
        entities = AsyncMock()
        entities.get.side_effect = NemoEntityNotFoundError("no")
        response = TestClient(_app(entities)).post(f"{IMAGE}/complete", json={"digest": DIGEST})
        assert response.status_code == 404

    @pytest.mark.parametrize(
        "body",
        [
            {"digest": "sha256:abc"},
            {"digest": DIGEST, "signature": "x"},
            {},
            {"digest": DIGEST, "runtime_config": {"entrypoint": "/start"}},
        ],
    )
    def test_anything_but_a_digest_and_how_the_image_starts_is_refused(self, body: dict) -> None:
        response, entities = self._post(_row(), body=body)
        assert response.status_code == 422
        entities.update.assert_not_awaited()


class TestReadingOneImage:
    def _get(self, caller: Caller):
        return TestClient(_app(_entities(_row()), caller)).get(IMAGE)

    @pytest.mark.parametrize(
        "caller",
        [
            Caller(auth=False),
            Caller(auth=True, actor="carol"),
            STEP,
            SERVICE_STEP,
            Caller(auth=True, actor="service:evals", submitter="bob"),
        ],
        ids=[
            "auth-off",
            "a-person",
            "a-step-with-token-exchange",
            "the-push-step-without",
            "a-service-for-another-person",
        ],
    )
    def test_whom_the_policy_admits_reads_it(self, caller: Caller) -> None:
        """A service acting for someone other than the submitter reads it too, so a build can be reused."""
        response = self._get(caller)
        assert response.status_code == 200
        assert response.json()["name"] == "build-1-0"

    @pytest.mark.parametrize(
        "caller",
        [Caller(auth=True, actor="service:evals"), Caller(auth=True, actor="service:evals", submitter="service:other")],
        ids=["acting-for-no-one", "acting-for-a-service"],
    )
    def test_a_service_not_acting_for_a_person_is_a_403(self, caller: Caller) -> None:
        """The policy admits any service on its own permissions, so the handler holds it to acting for a person."""
        response = self._get(caller)
        assert response.status_code == 403
        assert "acting for a person" in response.json()["detail"]

    def test_an_image_that_does_not_exist_is_a_404(self) -> None:
        entities = AsyncMock()
        entities.get.side_effect = NemoEntityNotFoundError("no")
        assert TestClient(_app(entities, SERVICE_STEP)).get(IMAGE).status_code == 404

    def test_a_pending_image_whose_job_ended_fails_as_it_is_read(self) -> None:
        entities = _entities(_row())
        builder = _entities(_row())
        job_status = AsyncMock(return_value=HelixJobStatus.COMPLETED)
        response = TestClient(_app(entities, job_status=job_status, builder=builder)).get(IMAGE)
        assert response.status_code == 200
        assert response.json()["status"] == "failed"
        assert "ended (completed) without publishing it" in response.json()["status_detail"]
        # As the builder: a reader who may not write the image must not be refused, nor be its writer.
        builder.update.assert_awaited_once()
        entities.update.assert_not_awaited()

    def test_a_pending_image_whose_job_runs_is_read_as_it_is(self) -> None:
        entities = _entities(_row())
        response = TestClient(_app(entities)).get(IMAGE)
        assert response.json()["status"] == "pending"
        entities.update.assert_not_awaited()

    def test_a_refused_reader_settles_nothing(self) -> None:
        entities = _entities(_row())
        job_status = AsyncMock(return_value=HelixJobStatus.ERROR)
        builder = _entities(_row())
        app = _app(entities, Caller(auth=True, actor="service:evals"), job_status=job_status, builder=builder)
        assert TestClient(app).get(IMAGE).status_code == 403
        job_status.assert_not_awaited()
        builder.update.assert_not_awaited()

    @pytest.mark.parametrize("fails", ["constructing", "entering"])
    def test_a_builder_client_that_cant_be_had_returns_the_image_as_stored(
        self, fails: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Settling is best effort: the next read, or builder-settle, settles it."""

        @asynccontextmanager
        async def unenterable(**_kwargs: object) -> AsyncGenerator[AsyncNemoClient]:
            raise RuntimeError("no service token")
            yield

        def unconstructible(**_kwargs: object) -> object:
            raise RuntimeError("no service token")

        monkeypatch.setattr(
            service, "get_async_nemo_client", unconstructible if fails == "constructing" else unenterable
        )
        app = _app(_entities(_row()))
        del app.dependency_overrides[get_settle]
        response = TestClient(app).get(IMAGE)
        assert response.status_code == 200
        assert response.json()["status"] == "pending"
        assert "could not settle image ws-a/" in caplog.text


class TestSubmitting:
    BUILDS = "/v2/workspaces/ws-a/builds"
    BODY = {"name": "demo", "revision": 1, "build_specs": [{"source": {"fileset": "fs-a"}}]}

    @pytest.mark.parametrize(
        "caller",
        [Caller(auth=True, actor="service:evals"), Caller(auth=True, actor="service:evals", submitter="service:other")],
        ids=["acting-for-no-one", "acting-for-a-service"],
    )
    def test_a_service_not_acting_for_a_person_is_a_403_and_nothing_is_written(self, caller: Caller) -> None:
        entities, client = AsyncMock(), MagicMock()
        app = _app(entities, caller)
        app.dependency_overrides[get_nemo_client] = lambda: client
        response = TestClient(app).post(self.BUILDS, json=self.BODY)
        assert response.status_code == 403
        assert "acting for a person" in response.json()["detail"]
        assert entities.mock_calls == client.mock_calls == []

    @pytest.mark.parametrize(
        "caller",
        [
            Caller(auth=False),
            Caller(auth=True, actor="alice"),
            Caller(auth=True, actor="service:evals", submitter="alice"),
        ],
        ids=["auth-off", "a-person", "a-service-acting-for-a-person"],
    )
    def test_anyone_else_may(self, caller: Caller) -> None:
        assert submit_refusal(caller) is None


class TestWhoTheRoutesAdmit:
    """Submitting and the push step's two routes admit a service; listing, people only."""

    @staticmethod
    def _callers() -> dict[tuple[str, str], set[CallerKind]]:
        router = BuilderService().get_routers()[0].router
        return {
            (method, route.path): {kind for rule in get_path_rules(route.endpoint) for kind in rule.callers}
            for route in router.routes
            if isinstance(route, APIRoute)
            for method in route.methods or ()
        }

    def test_submitting_and_the_push_steps_routes_admit_a_service(self) -> None:
        callers = self._callers()
        both = {CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL}
        assert callers[("POST", "/builds")] == both
        assert callers[("GET", "/container-images/{name}")] == both
        assert callers[("POST", "/container-images/{name}/complete")] == both

    def test_listing_admits_people_only(self) -> None:
        """A service could see every row at once; one row at a time, it must act for a person."""
        assert self._callers()[("GET", "/container-images")] == {CallerKind.PRINCIPAL}


class TestAResubmitFindsItsJob:
    """When the build set's job already exists, the route reads its request digest and creator from Jobs."""

    def test_the_route_reads_the_named_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        digest = "sha256:" + "a" * 64
        fields = {"images": ["build-1-0"], "request_digest": digest}
        requests: list[httpx.Request] = []

        def jobs(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/execution-profiles"):
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "attempt_id": "attempt-1",
                    "name": "builder-build-1",
                    "workspace": "ws-a",
                    "source": "builder",
                    "platform_spec": {
                        "steps": [{"name": "fetch", "executor": {"provider": "cpu", "container": {"image": "busybox"}}}]
                    },
                    "fileset": "job-fileset-builder-build-1",
                    "status": "active",
                    "custom_fields": fields,
                    "created_by": "alice",
                },
            )

        # The submit sequence has its own tests; here it only asks for the job a resubmit found.
        async def submit(*_args, get_job, **_kwargs) -> SubmitResult:
            assert await get_job("builder-build-1") == ExistingJob(request_digest=digest, created_by="alice")
            return SubmitResult(job="builder-build-1", images=[])

        monkeypatch.setattr(service, "load_backend", lambda *_args: None)
        monkeypatch.setattr(service, "submit_build_set", submit)
        client = AsyncNemoClient(
            base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(jobs))
        )
        app = _app(AsyncMock())
        app.dependency_overrides[get_nemo_client] = lambda: client
        body = {"name": "build", "revision": 1, "build_specs": [{"source": {"fileset": "ws-a/ctx"}}]}

        response = TestClient(app).post("/v2/workspaces/ws-a/builds", json=body)

        assert response.status_code == 201, response.text
        assert ("GET", "/apis/jobs/v2/workspaces/ws-a/jobs/builder-build-1") in [
            (r.method, r.url.path) for r in requests
        ]


class TestFilesetsAreCheckedAsTheCaller:
    """The route asks Files for each fileset with the caller's client, in the fileset's own workspace."""

    STATUS = {"ws-a/ctx": 200, "tools/fs-tools": 403, "ws-a/gone": 404}

    def _post(
        self, monkeypatch: pytest.MonkeyPatch, submit: Callable[..., Awaitable[SubmitResult]]
    ) -> tuple[int, str, list[httpx.Request]]:
        """The route's status and body, and the requests it sent the platform."""
        requests: list[httpx.Request] = []

        def platform(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            path = request.url.path
            if path.endswith("/execution-profiles"):
                return httpx.Response(200, json=[])
            prefix = "/apis/files/v2/workspaces/"
            workspace, _, name = path.removeprefix(prefix).partition("/filesets/")
            status = self.STATUS[f"{workspace}/{name}"]
            if status != 200:
                return httpx.Response(status, json={"detail": "no"})
            return httpx.Response(
                200,
                json={
                    "id": "fs-1",
                    "name": name,
                    "workspace": workspace,
                    "description": "",
                    "purpose": "generic",
                    "storage": {"type": "local", "path": "/x"},
                    "metadata": {},
                    "custom_fields": {},
                    "project": "",
                    "created_at": "2026-12-16T00:00:00Z",
                    "updated_at": "2026-12-16T00:00:00Z",
                },
            )

        monkeypatch.setattr(service, "load_backend", lambda *_args: None)
        monkeypatch.setattr(service, "submit_build_set", submit)
        client = AsyncNemoClient(
            base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(platform))
        )
        app = _app(AsyncMock())
        app.dependency_overrides[get_nemo_client] = lambda: client
        body = {"name": "build", "revision": 1, "build_specs": [{"source": {"fileset": "ctx"}}]}
        response = TestClient(app).post("/v2/workspaces/ws-a/builds", json=body)
        return response.status_code, response.text, requests

    def test_a_fileset_is_readable_only_when_files_returns_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, bool] = {}

        async def submit(*_args, fileset_readable, **_kwargs) -> SubmitResult:
            for ref in self.STATUS:
                workspace, _, name = ref.partition("/")
                seen[ref] = await fileset_readable(workspace, name)
            return SubmitResult(job="builder-build-1", images=[])

        status, text, requests = self._post(monkeypatch, submit)

        assert status == 201, text
        assert seen == {"ws-a/ctx": True, "tools/fs-tools": False, "ws-a/gone": False}
        assert [r.url.path for r in requests if "/filesets/" in r.url.path] == [
            "/apis/files/v2/workspaces/ws-a/filesets/ctx",
            "/apis/files/v2/workspaces/tools/filesets/fs-tools",
            "/apis/files/v2/workspaces/ws-a/filesets/gone",
        ]

    def test_an_unreadable_fileset_is_a_409(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def submit(*_args, **_kwargs) -> SubmitResult:
            raise UnreadableFilesets(
                "the build reads filesets that don't exist, or that you can't read: tools/fs-tools"
            )

        status, text, _ = self._post(monkeypatch, submit)

        assert status == 409
        assert "tools/fs-tools" in text

    def test_a_jobs_refusal_is_a_502_with_its_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Not a 409: a client such as Evals reads a 409 as a race lost to another submit, and moves on."""

        async def submit(*_args, **_kwargs) -> SubmitResult:
            raise JobsRefused("Jobs refused the job: secret default/builder-signing-key")

        status, text, _ = self._post(monkeypatch, submit)

        assert status == 502
        assert "Jobs refused the job: secret default/builder-signing-key" in text


class TestImagesAreCheckedAsTheCaller:
    """Submit asks the platform's policy whether the caller may read an image, as Builder's own read route would,
    with the scopes the caller's request carried: submitting needs neither the read permission nor that scope."""

    def _post(self, monkeypatch: pytest.MonkeyPatch, submit) -> tuple[int, str, list[tuple[str, str]]]:
        asked: list[tuple[str, str]] = []

        async def authorize(method: str, path: str) -> None:
            asked.append((method, path))
            if not path.endswith("/container-images/build-1-0"):
                raise HTTPException(status_code=403, detail="no")

        monkeypatch.setattr(service, "load_backend", lambda *_args: None)
        monkeypatch.setattr(service, "submit_build_set", submit)
        app = _app(AsyncMock())
        app.dependency_overrides[get_nemo_client] = lambda: AsyncNemoClient(
            base_url="http://platform.test",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[]))),
        )
        app.dependency_overrides[get_request_authorizer] = lambda: authorize
        body = {"name": "build", "revision": 1, "build_specs": [{"source": {"fileset": "ctx"}}]}
        response = TestClient(app).post("/v2/workspaces/ws-a/builds", json=body)
        return response.status_code, response.text, asked

    def test_an_image_is_readable_only_when_the_policy_lets_the_caller_read_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, bool] = {}

        async def submit(*_args, image_readable, **_kwargs) -> SubmitResult:
            for name in ("build-1-0", "build-1-1"):
                seen[name] = await image_readable(name)
            return SubmitResult(job="builder-build-1", images=[])

        status, text, asked = self._post(monkeypatch, submit)

        assert status == 201, text
        assert seen == {"build-1-0": True, "build-1-1": False}
        assert asked == [
            ("GET", "/apis/builder/v2/workspaces/ws-a/container-images/build-1-0"),
            ("GET", "/apis/builder/v2/workspaces/ws-a/container-images/build-1-1"),
        ]

    def test_unreadable_images_are_a_403(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def submit(*_args, **_kwargs) -> SubmitResult:
            raise UnreadableImages("this request's images were submitted by someone else")

        status, text, _ = self._post(monkeypatch, submit)

        assert status == 403
        assert "submitted by someone else" in text


class TestTheSubmitterIsWhomTheStoreRecords:
    """Submit compares rows' and jobs' creators with it, so it must be whom the store and Jobs record."""

    @pytest.mark.parametrize(
        ("caller", "submitter"),
        [
            (Caller(auth=False), None),
            (Caller(auth=True, actor="alice"), "alice"),
            (Caller(auth=True, actor="service:evals", submitter="alice"), "alice"),
        ],
        ids=["auth-off", "a-person", "a-service-acting-for-a-person"],
    )
    def test_the_submitter(self, monkeypatch: pytest.MonkeyPatch, caller: Caller, submitter: str | None) -> None:
        seen: list[str | None] = []

        async def submit(*_args, submitter: str | None, **_kwargs) -> SubmitResult:
            seen.append(submitter)
            return SubmitResult(job="builder-demo-1", images=[])

        def platform(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[])

        monkeypatch.setattr(service, "load_backend", lambda *_args: None)
        monkeypatch.setattr(service, "submit_build_set", submit)
        client = AsyncNemoClient(
            base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(platform))
        )
        app = _app(AsyncMock(), caller)
        app.dependency_overrides[get_nemo_client] = lambda: client
        body = {"name": "demo", "revision": 1, "build_specs": [{"source": {"fileset": "fs-a"}}]}
        response = TestClient(app).post("/v2/workspaces/ws-a/builds", json=body)
        assert response.status_code == 201, response.text
        assert seen == [submitter]
