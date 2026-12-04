# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The GKE remote build client, against a fake metadata server, Cloud Storage and Cloud Build API."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from nemo_builder_plugin.entities import ContainerImage, ImageRuntimeConfig
from nemo_builder_plugin.run import gke, remote
from nemo_builder_plugin.run.gke import GkeBuildService, Settings, SettingsError, build_service, build_tag
from nemo_builder_plugin.run.gke_api import METADATA_TOKEN, CloudBuild, MetadataToken, Storage
from nemo_builder_plugin.run.main import main as nhx_build
from nemo_builder_plugin.run.remote import (
    Failed,
    PermanentError,
    RemoteBuild,
    RemoteBuildDriver,
    RetryableError,
    Running,
    Succeeded,
    idempotency_key,
)
from nemo_builder_plugin.steps import ContextSource, RemoteBuildImage, RemoteBuildStepConfig
from nemo_helix_plugin.files.client import FilesClient

TOKEN = "made-up-token-5f2c9a71"
DESTINATION = "us-central1-docker.pkg.dev/my-project/my-repo/team/eval-env"
TARGET = f"{DESTINATION}:t1"
DIGEST = "sha256:" + "7c" * 32
SETTINGS = Settings(project="my-project", bucket="my-bucket", prefix="ctx")
REGISTRY, _, REPOSITORY = DESTINATION.partition("/")
BUILDS = re.compile(r"/v1/projects/my-project(/locations/[a-z0-9-]+)?/builds(/(?P<id>[^/:]+)(?P<cancel>:cancel)?)?")


class FakeGoogle:
    """Answers the calls the client makes. ``finish`` ends a build; builds list newest first, as Cloud Build's do."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.fail: list[httpx.Response | Exception] = []
        self.objects: dict[str, bytes] = {}
        self.builds: dict[str, dict[str, Any]] = {}

    def sent(self, method: str, part: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and part in r.url.path]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        path = request.url.path
        if path.startswith("/storage/v1/b/my-bucket/o/"):
            name = path.removeprefix("/storage/v1/b/my-bucket/o/")
            return httpx.Response(200, json={"name": name}) if name in self.objects else httpx.Response(404, json={})
        if path.startswith("/upload/storage/v1/b/"):
            name = request.url.params["name"]
            if name in self.objects:
                return httpx.Response(412, json={})
            self.objects[name] = request.read()
            return httpx.Response(200, json={"name": name})
        match = BUILDS.fullmatch(path)
        if match is None:
            return httpx.Response(404, json={})
        if match["id"] is None and request.method == "POST":
            found = json.loads(request.content) | {"id": f"build-{len(self.builds)}", "status": "QUEUED"}
            self.builds[found["id"]] = found
            return httpx.Response(200, json={"name": "operations/build/x", "metadata": {"build": found}})
        if match["id"] is None:
            tag = request.url.params["filter"].removeprefix('tags="').removesuffix('"')
            return httpx.Response(200, json={"builds": [b for b in reversed(self.builds.values()) if tag in b["tags"]]})
        found = self.builds.get(match["id"])
        if found is None:
            return httpx.Response(404, json={})
        if match["cancel"]:
            if found["status"] not in ("PENDING", "QUEUED", "WORKING"):
                return httpx.Response(400, json={"error": {"status": "FAILED_PRECONDITION"}})
            found["status"] = "CANCELLED"
        return httpx.Response(200, json=found)

    def finish(self, build_id: str, status: str, detail: str = "") -> None:
        found = self.builds[build_id]
        found["status"], found["statusDetail"] = status, detail
        if status == "SUCCESS":
            found["results"] = {"images": [{"name": found["images"][0], "digest": DIGEST}]}


def make_service(
    fake: FakeGoogle,
    handle: Callable[[httpx.Request], httpx.Response] | None = None,
    clock: Callable[[], float] = lambda: 0.0,
    settings: Settings = SETTINGS,
) -> GkeBuildService:
    transport = httpx.MockTransport(handle or fake.handle)
    cloud_build = CloudBuild(settings.project, settings.region, lambda: TOKEN, transport)
    return GkeBuildService(settings, Storage(lambda: TOKEN, transport), cloud_build, clock)


def tar_of(path: Path) -> Path:
    # A fixed gzip mtime: the same files always pack to the same bytes, so to the same hash.
    with (
        path.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        data = b"FROM python:3.12-slim\n"
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


def build(
    tmp_path: Path, labels: dict[str, str] | None = None, target: str = TARGET, platform: str = "linux/amd64"
) -> RemoteBuild:
    return RemoteBuild(
        key="k" * 64,
        context=tar_of(tmp_path / "context.tar.gz"),
        platform=platform,
        target=target,
        timeout_seconds=600,
        labels=labels or {},
    )


def started(tmp_path: Path, fake: FakeGoogle, labels: dict[str, str] | None = None) -> tuple[RemoteBuild, str]:
    service, one = make_service(fake), build(tmp_path, labels)
    return one, service.start(one, service.upload_context(one))


def test_the_context_is_stored_once_under_its_own_hash(tmp_path: Path) -> None:
    fake, one = FakeGoogle(), build(tmp_path)
    service = make_service(fake)
    handle = service.upload_context(one)
    assert service.upload_context(one) == handle
    sha = hashlib.sha256(one.context.read_bytes()).hexdigest()
    assert handle == f"gs://my-bucket/ctx/{sha}.tar.gz"
    assert fake.objects == {f"ctx/{sha}.tar.gz": one.context.read_bytes()}
    # The second finds it by a lookup and uploads nothing.
    lookups = fake.sent("GET", f"/storage/v1/b/my-bucket/o/ctx/{sha}")
    assert [r.url.params["fields"] for r in lookups] == ["name"] * 2
    # The object name is one path segment: its "/" is encoded.
    assert all(r.url.raw_path.startswith(f"/storage/v1/b/my-bucket/o/ctx%2F{sha}.tar.gz?".encode()) for r in lookups)
    [first] = fake.sent("POST", "/upload/storage/v1/b/my-bucket/o")
    assert first.url.params["ifGenerationMatch"] == "0" and first.url.params["uploadType"] == "media"
    assert first.headers["Content-Length"] == str(one.context.stat().st_size)
    assert "Transfer-Encoding" not in first.headers
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in fake.requests)


def test_an_upload_that_another_stored_after_the_lookup_counts_as_done(tmp_path: Path) -> None:
    fake, one = FakeGoogle(), build(tmp_path)
    fake.fail = [httpx.Response(404, json={}), httpx.Response(412, json={})]
    assert make_service(fake).upload_context(one).startswith("gs://my-bucket/ctx/")


def test_an_upload_stops_at_the_builds_deadline(tmp_path: Path) -> None:
    fake, one = FakeGoogle(), build(tmp_path)
    now = iter([0.0, 0.0, 600.0])
    with pytest.raises(PermanentError, match="not done by the build's deadline"):
        make_service(fake, clock=lambda: next(now)).upload_context(one)
    assert fake.objects == {}


def test_an_upload_retry_gets_only_the_time_left(tmp_path: Path) -> None:
    fake, one, now = FakeGoogle(), build(tmp_path), [0.0]
    service = make_service(fake, clock=lambda: now[0])
    fake.fail = [httpx.Response(503)]
    with pytest.raises(RetryableError):
        service.upload_context(one)
    now[0] = 600.0
    sent = len(fake.requests)
    with pytest.raises(PermanentError, match="not done within 600s"):
        service.upload_context(one)
    assert len(fake.requests) == sent and fake.objects == {}


def test_a_platform_other_than_amd64_is_refused_before_any_upload(tmp_path: Path) -> None:
    fake = FakeGoogle()
    with pytest.raises(PermanentError, match="only linux/amd64 is built, not linux/arm64"):
        make_service(fake).upload_context(build(tmp_path, platform="linux/arm64"))
    assert fake.requests == []


def test_start_creates_one_build_and_a_repeat_rejoins_it(tmp_path: Path) -> None:
    fake = FakeGoogle()
    service, one = make_service(fake), build(tmp_path)
    context = service.upload_context(one)
    build_id = service.start(one, context)
    assert service.start(one, context) == build_id == "build-0"
    [create] = fake.sent("POST", "/v1/projects/my-project/builds")
    tag = build_tag(one.key)
    assert json.loads(create.content) == {
        "source": {"storageSource": {"bucket": "my-bucket", "object": context.removeprefix("gs://my-bucket/")}},
        "steps": [
            {
                "name": "gcr.io/cloud-builders/docker:24.0.9",
                "args": ["build", "--platform", "linux/amd64", "-t", TARGET, "."],
            }
        ],
        "images": [TARGET],
        "timeout": "600s",
        "tags": [tag],
        "options": {"logging": "CLOUD_LOGGING_ONLY"},
    }
    lists = fake.sent("GET", "/v1/projects/my-project/builds")
    assert [r.url.params["filter"] for r in lists] == [f'tags="{tag}"'] * 2


def test_the_tag_is_a_valid_cloud_build_tag_and_one_per_key() -> None:
    for key in ("k" * 64, "Job/UID with spaces and CAPS" * 10):
        assert re.fullmatch(r"[a-z0-9_.-]{1,128}", build_tag(key))
    assert build_tag("a") == build_tag("a") != build_tag("b")
    assert build_tag("a") == "nhx-" + hashlib.sha256(b"a").hexdigest()[:40]


def test_optional_settings_shape_the_build_and_its_endpoint(tmp_path: Path) -> None:
    fake = FakeGoogle()
    settings = Settings(
        project="my-project",
        bucket="my-bucket",
        prefix="ctx",
        service_account="builds@my-project.iam.gserviceaccount.com",
        region="us-central1",
        machine_type="E2_HIGHCPU_8",
        disk_size_gb=200,
    )
    service, one = make_service(fake, settings=settings), build(tmp_path)
    build_id = service.start(one, service.upload_context(one))
    service.status(build_id)
    service.cancel(build_id)
    builds = [r for r in fake.requests if "/builds" in r.url.path]
    assert {r.url.path.partition("/builds")[0] for r in builds} == {"/v1/projects/my-project/locations/us-central1"}
    body = json.loads(fake.sent("POST", "/builds")[0].content)
    assert body["serviceAccount"] == "projects/my-project/serviceAccounts/builds@my-project.iam.gserviceaccount.com"
    assert body["options"] == {"logging": "CLOUD_LOGGING_ONLY", "machineType": "E2_HIGHCPU_8", "diskSizeGb": "200"}


@pytest.mark.parametrize(
    ("account", "owner"),
    [
        ("builds@my-project.iam.gserviceaccount.com", "my-project"),
        ("builds@other-project.iam.gserviceaccount.com", "other-project"),
        ("123456789-compute@developer.gserviceaccount.com", "my-project"),
    ],
)
def test_the_build_account_is_named_under_the_project_its_email_names(tmp_path: Path, account: str, owner: str) -> None:
    fake = FakeGoogle()
    settings = Settings.from_settings({"project": "my-project", "bucket": "my-bucket", "service_account": account})
    service, one = make_service(fake, settings=settings), build(tmp_path)
    service.start(one, service.upload_context(one))
    body = json.loads(fake.sent("POST", "/builds")[0].content)
    assert body["serviceAccount"] == f"projects/{owner}/serviceAccounts/{account}"


def test_labels_are_ignored(tmp_path: Path) -> None:
    plain, helper = FakeGoogle(), FakeGoogle()
    started(tmp_path, plain)
    started(tmp_path, helper, labels={"role": "helper"})
    assert plain.sent("POST", "/builds")[0].content == helper.sent("POST", "/builds")[0].content


@pytest.mark.parametrize("ended", ["FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"])
def test_a_rerun_after_a_build_that_did_not_succeed_builds_again(tmp_path: Path, ended: str) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, ended)
    context = service.upload_context(one)
    second = service.start(one, context)
    assert second != first and len(fake.builds) == 2
    fake.finish(second, "SUCCESS")
    # Succeeded: rejoined, not rebuilt.
    assert service.start(one, context) == second and len(fake.builds) == 2


def test_a_tagged_build_of_another_target_is_not_rejoined(tmp_path: Path) -> None:
    fake = FakeGoogle()
    _, first = started(tmp_path, fake)
    service, other = make_service(fake), build(tmp_path, target=f"{DESTINATION}:other")
    assert service.start(other, service.upload_context(other)) != first


@pytest.mark.parametrize(
    "results",
    [
        None,
        {},
        {"images": []},
        {"images": [{"name": f"{DESTINATION}:other", "digest": DIGEST}]},
        {"images": [{"name": TARGET, "digest": "sha256:abc"}]},
        {"images": [{"name": TARGET, "digest": DIGEST}, {"name": TARGET, "digest": "sha256:" + "1" * 64}]},
        {"images": "x"},
    ],
)
def test_a_success_without_the_targets_digest_fails_and_is_built_again(tmp_path: Path, results: object) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, "SUCCESS")
    fake.builds[first]["results"] = results
    assert service.status(first) == Failed(f"the build succeeded without reporting a digest for {TARGET}")
    assert service.start(one, service.upload_context(one)) != first


def test_status_follows_the_build_to_its_digest(tmp_path: Path) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    _, build_id = started(tmp_path, fake)
    assert service.status(build_id) == Running("QUEUED")
    fake.builds[build_id]["status"] = "WORKING"
    assert service.status(build_id) == Running("WORKING")
    fake.finish(build_id, "SUCCESS")
    assert service.status(build_id) == Succeeded(f"{DESTINATION}@{DIGEST}", attributes={"build": build_id})


@pytest.mark.parametrize("state", ["STATUS_UNKNOWN", None])
def test_an_unknown_status_is_still_running_and_rejoined(tmp_path: Path, state: str | None) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    one, build_id = started(tmp_path, fake)
    fake.builds[build_id]["status"] = state
    assert service.status(build_id) == Running("STATUS_UNKNOWN")
    assert service.start(one, service.upload_context(one)) == build_id and len(fake.builds) == 1


def test_status_reports_why_a_build_failed(tmp_path: Path) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    _, build_id = started(tmp_path, fake)
    fake.finish(build_id, "FAILURE", 'Build step 0 "gcr.io/cloud-builders/docker" failed: exit status 1')
    assert service.status(build_id) == Failed(
        'FAILURE: Build step 0 "gcr.io/cloud-builders/docker" failed: exit status 1'
    )
    # As Cloud Build reports a failed step: in failureInfo, with no statusDetail.
    fake.finish(build_id, "FAILURE")
    fake.builds[build_id]["failureInfo"] = {"type": "USER_BUILD_STEP", "detail": "build step 0 failed"}
    assert service.status(build_id) == Failed("FAILURE: build step 0 failed")
    fake.builds[build_id].pop("failureInfo")
    fake.finish(build_id, "TIMEOUT")
    assert service.status(build_id) == Failed("TIMEOUT")
    fake.finish(build_id, "SUCCESS")
    fake.builds[build_id]["images"] = []
    assert service.status(build_id) == Failed("the build names no single image")


def test_an_unknown_build_fails_and_cancel_is_safe_to_repeat(tmp_path: Path) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    _, build_id = started(tmp_path, fake)
    service.cancel(build_id)
    service.cancel(build_id)
    assert [r.url.path for r in fake.sent("POST", ":cancel")] == [
        f"/v1/projects/my-project/builds/{build_id}:cancel"
    ] * 2
    assert service.status(build_id) == Failed("CANCELLED")
    assert service.status("build-9") == Failed("build build-9 is not found")


@pytest.mark.parametrize(
    ("refusal", "found"),
    [
        (httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}}), None),
        (httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}}), httpx.Response(404, json={})),
    ],
)
def test_a_refused_cancel_of_a_build_not_found_ended_fails(
    tmp_path: Path, refusal: httpx.Response, found: httpx.Response | None
) -> None:
    fake = FakeGoogle()
    service = make_service(fake)
    _, build_id = started(tmp_path, fake)
    fake.fail = [refusal] + ([found] if found else [])
    with pytest.raises(PermanentError, match="HTTP"):
        service.cancel(build_id)
    assert fake.builds[build_id]["status"] == "QUEUED"


def test_start_refuses_a_context_outside_the_configured_bucket(tmp_path: Path) -> None:
    fake = FakeGoogle()
    with pytest.raises(PermanentError, match="bucket and prefix"):
        make_service(fake).start(build(tmp_path), "gs://elsewhere/ctx/x.tar.gz")
    assert fake.requests == []


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (httpx.Response(503), RetryableError),
        (httpx.Response(429), RetryableError),
        (httpx.ConnectError("down"), RetryableError),
        (httpx.Response(403), PermanentError),
        (httpx.Response(401), PermanentError),
    ],
)
@pytest.mark.parametrize("call", ["upload", "start", "status", "cancel"])
def test_failures_map_to_the_drivers_errors_without_the_token(
    tmp_path: Path, failure: httpx.Response | Exception, error: type[Exception], call: str
) -> None:
    fake = FakeGoogle()
    service, one = make_service(fake), build(tmp_path)
    fake.fail = [failure]
    calls: dict[str, Callable[[], object]] = {
        "upload": lambda: service.upload_context(one),
        "start": lambda: service.start(one, f"gs://my-bucket/ctx/{'0' * 64}.tar.gz"),
        "status": lambda: service.status("build-0"),
        "cancel": lambda: service.cancel("build-0"),
    }
    with pytest.raises(error) as raised:
        calls[call]()
    assert error is not PermanentError or not isinstance(raised.value, RetryableError)
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (httpx.Response(503), RetryableError),
        (httpx.Response(429), RetryableError),
        (httpx.ReadTimeout("slow"), RetryableError),
        (httpx.Response(403), PermanentError),
        (httpx.Response(401), PermanentError),
    ],
)
def test_a_failed_create_maps_to_the_drivers_errors_without_the_token(
    tmp_path: Path, failure: httpx.Response | Exception, error: type[Exception]
) -> None:
    fake = FakeGoogle()
    fake.fail = [httpx.Response(200, json={}), failure]
    with pytest.raises(error) as raised:
        make_service(fake).start(build(tmp_path), f"gs://my-bucket/ctx/{'0' * 64}.tar.gz")
    assert error is not PermanentError or not isinstance(raised.value, RetryableError)
    assert TOKEN not in str(raised.value)
    assert [r.method for r in fake.requests] == ["GET", "POST"]


@pytest.mark.parametrize(
    "answers",
    [
        [httpx.Response(200, text="<html>a proxy</html>")],
        [httpx.Response(200, json={"builds": "x"})],
        [httpx.Response(200, json={"builds": ["x"]})],
        [httpx.Response(200, json={}), httpx.Response(200, json={"name": "operations/build/x"})],
        [httpx.Response(200, json={}), httpx.Response(200, json={"metadata": {"build": {"id": 7}}})],
        [httpx.Response(200, json={}), httpx.Response(200, json={"metadata": []})],
    ],
)
def test_a_start_answered_with_a_body_that_is_not_the_apis_fails_for_good(
    tmp_path: Path, answers: list[httpx.Response]
) -> None:
    fake = FakeGoogle()
    fake.fail = list(answers)
    with pytest.raises(PermanentError, match="unexpected response"):
        make_service(fake).start(build(tmp_path), f"gs://my-bucket/ctx/{'0' * 64}.tar.gz")


@pytest.mark.parametrize("body", [[], "text", 1, None])
def test_a_build_that_is_not_an_object_fails_for_good(body: object) -> None:
    fake = FakeGoogle()
    fake.fail = [httpx.Response(200, json=body)]
    with pytest.raises(PermanentError, match="reading the build: unexpected response"):
        make_service(fake).status("build-0")


@pytest.mark.parametrize("body", [{}, {"builds": None}])
def test_a_list_without_builds_is_empty(body: dict[str, Any]) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    assert CloudBuild("my-project", None, lambda: TOKEN, transport).list_tagged("nhx-x") == []


def test_every_page_of_the_list_is_read_even_after_an_empty_one() -> None:
    pages = {
        None: {"nextPageToken": "p2"},
        "p2": {"builds": [{"id": "b-1"}], "nextPageToken": "p3"},
        "p3": {"builds": [{"id": "b-2"}]},
    }
    seen: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("pageToken"))
        assert request.url.params["filter"] == 'tags="nhx-x"'
        return httpx.Response(200, json=pages[seen[-1]])

    builds = CloudBuild("my-project", None, lambda: TOKEN, httpx.MockTransport(handle)).list_tagged("nhx-x")
    assert [build["id"] for build in builds] == ["b-1", "b-2"]
    assert seen == [None, "p2", "p3"]


def test_a_list_that_never_ends_fails_for_good() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"nextPageToken": "again"}))
    with pytest.raises(PermanentError, match="more than 10 pages"):
        CloudBuild("my-project", None, lambda: TOKEN, transport).list_tagged("nhx-x")


def test_settings_are_read_and_checked() -> None:
    base = {"project": "my-project", "bucket": "my-bucket"}
    assert Settings.from_settings(base) == Settings(project="my-project", bucket="my-bucket")
    full = Settings.from_settings(
        {
            **base,
            "prefix": "/a/b/",
            "service_account": " builds@my-project.iam.gserviceaccount.com ",
            "region": "europe-west4",
            "machine_type": "E2_HIGHCPU_32",
            "disk_size_gb": "500",
        }
    )
    assert full == Settings(
        "my-project",
        "my-bucket",
        "a/b",
        "builds@my-project.iam.gserviceaccount.com",
        "europe-west4",
        "E2_HIGHCPU_32",
        500,
    )
    for bad, match in [
        ({"bucket": "my-bucket"}, "settings.project is not set"),
        ({"project": "my-project", "bucket": " "}, "settings.bucket is not set"),
        ({**base, "project": "My Project"}, "settings.project must be"),
        ({**base, "bucket": "Bad Bucket"}, "settings.bucket must be"),
        ({**base, "prefix": "a/./b"}, "settings.prefix"),
        ({**base, "prefix": "a/../b"}, "settings.prefix"),
        ({**base, "service_account": "builds@example.com"}, "settings.service_account must be"),
        ({**base, "service_account": "builds@x.iam.gserviceaccount.com.evil"}, "settings.service_account must be"),
        ({**base, "service_account": "builds@evil.gserviceaccount.com"}, "settings.service_account must be"),
        ({**base, "service_account": "123456789@cloudbuild.gserviceaccount.com"}, "legacy Cloud Build account"),
        ({**base, "region": "global/x"}, "settings.region must be"),
        ({**base, "machine_type": "e2-highcpu-8"}, "settings.machine_type must be"),
        ({**base, "disk_size_gb": "0"}, "settings.disk_size_gb"),
        ({**base, "disk_size_gb": "4001"}, "settings.disk_size_gb"),
        ({**base, "disk_size_gb": "100GB"}, "settings.disk_size_gb"),
        ({**base, "namespace": "builds"}, "unknown builder.remote.settings: namespace"),
    ]:
        with pytest.raises(SettingsError, match=match):
            Settings.from_settings(bad)


class TestMetadataToken:
    def test_the_token_is_cached_until_shortly_before_it_expires(self) -> None:
        now, fake = [0.0], FakeGoogle()
        fake.fail = [
            httpx.Response(200, json={"access_token": "google-1", "expires_in": 3599, "token_type": "Bearer"}),
            httpx.Response(200, json={"access_token": "google-2", "expires_in": 3599, "token_type": "Bearer"}),
        ]
        token = MetadataToken(httpx.MockTransport(fake.handle), clock=lambda: now[0])
        assert token() == token() == "google-1"
        now[0] = 3400.0
        assert token() == "google-2"
        assert [str(r.url) for r in fake.requests] == [METADATA_TOKEN, METADATA_TOKEN]
        assert all(r.headers["Metadata-Flavor"] == "Google" for r in fake.requests)
        # Never through a proxy from the environment: the response holds the token.
        assert token._client._trust_env is False

    def test_a_short_lived_token_is_still_cached(self) -> None:
        now, fake = [0.0], FakeGoogle()
        fake.fail = [
            httpx.Response(200, json={"access_token": "google-1", "expires_in": 60}),
            httpx.Response(200, json={"access_token": "google-2", "expires_in": 60}),
        ]
        token = MetadataToken(httpx.MockTransport(fake.handle), clock=lambda: now[0])
        assert token() == "google-1"
        now[0] = 29.0
        assert token() == "google-1"
        now[0] = 31.0
        assert token() == "google-2"
        assert len(fake.requests) == 2

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (httpx.ConnectError("down"), RetryableError),
            (httpx.Response(503), RetryableError),
            (httpx.Response(429), RetryableError),
            (httpx.Response(404), PermanentError),
            (httpx.Response(200, json={"expires_in": 3599}), PermanentError),
            (httpx.Response(200, text="not json"), PermanentError),
        ],
    )
    def test_failures_map_to_the_drivers_errors(self, answer: httpx.Response | Exception, error: type[Exception]):
        fake = FakeGoogle()
        fake.fail = [answer]
        with pytest.raises(error) as raised:
            MetadataToken(httpx.MockTransport(fake.handle))()
        assert error is not PermanentError or not isinstance(raised.value, RetryableError)


def step_config(uses_credential: bool = False, **settings: str) -> RemoteBuildStepConfig:
    image = RemoteBuildImage(
        name="demo-1",
        source=ContextSource(fileset="default/fs-a"),
        platform="linux/amd64",
        registry=REGISTRY,
        repository=REPOSITORY,
        tag="default--demo--demo-1",
    )
    return RemoteBuildStepConfig(
        images=[image],
        build_timeout_seconds=600,
        settings={"project": "my-project", "bucket": "my-bucket", "prefix": "ctx"} | settings,
        uses_credential=uses_credential,
    )


def test_the_step_refuses_a_credential_secret() -> None:
    with pytest.raises(SettingsError, match="credential_secret to null"):
        build_service(step_config(uses_credential=True), "a-key", token=lambda: TOKEN)


def test_the_step_refuses_a_timeout_cloud_build_does_not_allow() -> None:
    config = step_config()
    build_service(config.model_copy(update={"build_timeout_seconds": 86400}), None, token=lambda: TOKEN)
    with pytest.raises(SettingsError, match="Cloud Build allows at most 86400"):
        build_service(config.model_copy(update={"build_timeout_seconds": 86401}), None, token=lambda: TOKEN)


def test_the_step_calls_google_with_the_pods_token(tmp_path: Path) -> None:
    fake = FakeGoogle()
    service = build_service(
        step_config(region="us-central1"),
        None,
        token=lambda: "google-token",
        transport=httpx.MockTransport(fake.handle),
    )
    one = build(tmp_path)
    service.start(one, service.upload_context(one))
    assert {r.url.host for r in fake.requests} == {"storage.googleapis.com", "cloudbuild.googleapis.com"}
    assert fake.sent("POST", "/v1/projects/my-project/locations/us-central1/builds")
    assert {r.headers["Authorization"] for r in fake.requests} == {"Bearer google-token"}


class FakeRows:
    def __init__(self) -> None:
        self.completed: list[tuple[str, str, ImageRuntimeConfig | None]] = []

    def row(self, image: str) -> ContainerImage:
        return ContainerImage.model_construct(name=image, status="pending")

    def complete(self, image: str, digest: str, runtime_config: ImageRuntimeConfig | None) -> ContainerImage:
        self.completed.append((image, digest, runtime_config))
        return ContainerImage.model_construct(name=image, status="ready", digest=digest)


class Polls(threading.Event):
    """The driver's stop event: its waits between polls return at once, after a hook that moves the fake on."""

    def __init__(self, on_wait: Callable[[], None]) -> None:
        super().__init__()
        self.on_wait = on_wait

    def wait(self, timeout: float | None = None) -> bool:
        self.on_wait()
        return self.is_set()


def drive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeGoogle,
    stop: threading.Event,
    handle: Callable[[httpx.Request], httpx.Response] | None = None,
    monotonic: Callable[[], float] = lambda: 0.0,
) -> tuple[int, FakeRows]:
    rows = FakeRows()

    def pack_context(files: FilesClient, source: ContextSource, *, workspace: str, scratch: Path) -> Path:
        return tar_of(scratch / "context.tar.gz")

    monkeypatch.setattr(remote, "pack_context", pack_context)
    driver = RemoteBuildDriver(
        make_service(fake, handle),
        rows,
        cast(FilesClient, None),
        step_config(),
        workspace="default",
        job_uid="job-1",
        credential=None,
        stop=stop,
        sleep=lambda seconds: None,
        monotonic=monotonic,
    )
    (tmp_path / "scratch").mkdir()
    return driver.run(tmp_path / "scratch"), rows


def finish_only_build(fake: FakeGoogle, status: str) -> Callable[[], None]:
    def finish() -> None:
        [build_id] = fake.builds
        fake.finish(build_id, status)

    return finish


@pytest.mark.parametrize(("outcome", "result"), [("SUCCESS", 0), ("FAILURE", 1)])
def test_a_build_runs_through_the_public_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, result: int
) -> None:
    fake = FakeGoogle()
    code, rows = drive(tmp_path, monkeypatch, fake, Polls(finish_only_build(fake, outcome)))
    assert code == result
    assert rows.completed == ([("demo-1", DIGEST, None)] if result == 0 else [])
    assert len(fake.objects) == 1 and len(fake.sent("POST", "/builds")) == 1
    [only] = fake.builds.values()
    assert only["tags"] == [build_tag(idempotency_key("job-1", "demo-1"))]
    assert only["images"] == [f"{DESTINATION}:default--demo--demo-1"]


def test_the_driver_rejoins_a_build_whose_create_answer_was_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGoogle()

    def handle(request: httpx.Request) -> httpx.Response:
        first = request.method == "POST" and request.url.path.endswith("/builds") and not fake.builds
        response = fake.handle(request)
        if first:
            raise httpx.ReadError("connection reset")
        return response

    code, rows = drive(tmp_path, monkeypatch, fake, Polls(finish_only_build(fake, "SUCCESS")), handle)
    assert code == 0 and rows.completed == [("demo-1", DIGEST, None)]
    assert list(fake.builds) == ["build-0"]


@pytest.mark.parametrize("why", ["SIGTERM", "the deadline"])
def test_the_driver_cancels_the_build_it_gives_up_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    fake, now = FakeGoogle(), [0.0]

    def on_wait() -> None:
        if why == "SIGTERM":
            stop.set()
        else:
            now[0] = 10_000.0

    stop = Polls(on_wait)
    code, rows = drive(tmp_path, monkeypatch, fake, stop, monotonic=lambda: now[0])
    assert code == 1 and rows.completed == []
    assert len(fake.sent("POST", ":cancel")) == 1 and fake.builds["build-0"]["status"] == "CANCELLED"


def test_nhx_build_remote_gke_runs_the_step_with_the_gke_client(monkeypatch: pytest.MonkeyPatch) -> None:
    factories: list[object] = []
    monkeypatch.setattr(gke, "step_main", lambda make_service: factories.append(make_service) or 0)
    assert nhx_build(["remote-gke"]) == 0
    assert factories == [build_service]
