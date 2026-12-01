# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The GKE remote build client, against a fake metadata server, Cloud Storage and Kubernetes API."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import ssl
import tarfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from nemo_builder_plugin.entities import ContainerImage, ImageRuntimeConfig
from nemo_builder_plugin.run import gke, remote
from nemo_builder_plugin.run.gke import (
    BUILDER_IMAGE,
    KEY_LABEL,
    TARGET_ANNOTATION,
    GkeBuildService,
    Settings,
    SettingsError,
    build_service,
)
from nemo_builder_plugin.run.gke_api import METADATA_TOKEN, Kubernetes, MetadataToken, Storage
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
DIGEST = "sha256:" + "7c" * 32
API = "https://gke-0123456789abcdef.us-central1.gke.goog"
SETTINGS = Settings(bucket="my-bucket", namespace="builds", service_account="builder", prefix="ctx")
REGISTRY, _, REPOSITORY = DESTINATION.partition("/")


class FakeGke:
    """Answers the calls the client makes. Jobs are kept by name, pods by their job's UID, which a deleted job's
    pods keep; ``finish`` sets a job's outcome."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.fail: list[httpx.Response | Exception] = []
        self.objects: dict[str, bytes] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.pods: list[dict[str, Any]] = []
        self.serial = 0

    def sent(self, method: str, part: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and part in r.url.path]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        path, query = request.url.path, request.url.params
        if path.startswith("/storage/v1/b/my-bucket/o/"):
            name = path.removeprefix("/storage/v1/b/my-bucket/o/")
            return httpx.Response(200, json={"name": name}) if name in self.objects else httpx.Response(404, json={})
        if path.startswith("/upload/storage/v1/b/"):
            name = query["name"]
            if name in self.objects:
                return httpx.Response(412, json={})
            self.objects[name] = request.read()
            return httpx.Response(200, json={"name": name})
        if path == "/apis/batch/v1/namespaces/builds/jobs":
            if request.method == "POST":
                job = json.loads(request.content)
                if job["metadata"]["name"] in self.jobs:
                    return httpx.Response(409, json={})
                self.serial += 1
                job["metadata"]["creationTimestamp"] = f"2026-12-01T00:00:{self.serial:02d}Z"
                job["metadata"]["uid"] = f"uid-{self.serial}"
                job["status"] = {}
                self.jobs[job["metadata"]["name"]] = job
                return httpx.Response(201, json=job)
            label, _, value = query["labelSelector"].partition("=")
            items = [j for j in self.jobs.values() if j["metadata"]["labels"].get(label) == value]
            return httpx.Response(200, json={"items": items})
        if path.startswith("/apis/batch/v1/namespaces/builds/jobs/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.jobs:
                return httpx.Response(404, json={})
            if request.method == "DELETE":
                del self.jobs[name]
                return httpx.Response(200, json={})
            return httpx.Response(200, json=self.jobs[name])
        if path == "/api/v1/namespaces/builds/pods":
            label, _, value = query["labelSelector"].partition("=")
            return httpx.Response(
                200, json={"items": [p for p in self.pods if p["metadata"]["labels"][label] == value]}
            )
        return httpx.Response(404, json={})

    def pod(self, name: str, phase: str, state: dict[str, Any]) -> None:
        self.pods.append(
            {
                "metadata": {
                    "creationTimestamp": f"2026-12-01T00:01:{len(self.pods):02d}Z",
                    "labels": {
                        "job-name": name,
                        "batch.kubernetes.io/controller-uid": self.jobs[name]["metadata"]["uid"],
                    },
                },
                "status": {"phase": phase, "containerStatuses": [{"name": "build", "state": state}]},
            }
        )

    def finish(self, name: str, outcome: str, message: str = "") -> None:
        """Mark a job ``Complete`` or ``Failed``, with its pod's termination message."""
        reason = "BackoffLimitExceeded" if outcome == "Failed" else None
        self.jobs[name]["status"] = {
            "conditions": [
                {"type": outcome, "status": "True", "reason": reason, "message": "Job has reached the limit"}
            ]
        }
        terminated = {"exitCode": 0 if outcome == "Complete" else 1, "message": message}
        self.pod(name, "Succeeded" if outcome == "Complete" else "Failed", {"terminated": terminated})


def make_service(
    fake: FakeGke,
    handle: Callable[[httpx.Request], httpx.Response] | None = None,
    clock: Callable[[], float] = lambda: 0.0,
) -> GkeBuildService:
    transport = httpx.MockTransport(handle or fake.handle)
    return GkeBuildService(
        SETTINGS,
        Storage(lambda: TOKEN, transport),
        Kubernetes(API, SETTINGS.namespace, lambda: TOKEN, transport=transport),
        clock,
    )


def tar_of(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        data = b"FROM python:3.12-slim\n"
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


def build(tmp_path: Path, labels: dict[str, str] | None = None, platform: str = "linux/amd64") -> RemoteBuild:
    return RemoteBuild(
        key="k" * 64,
        context=tar_of(tmp_path / "context.tar.gz"),
        platform=platform,
        target=f"{DESTINATION}:t1",
        timeout_seconds=600,
        labels=labels or {},
    )


def started(tmp_path: Path, fake: FakeGke, labels: dict[str, str] | None = None) -> tuple[RemoteBuild, str]:
    service, one = make_service(fake), build(tmp_path, labels)
    return one, service.start(one, service.upload_context(one))


def test_the_context_is_stored_once_under_its_own_hash(tmp_path: Path) -> None:
    fake, one = FakeGke(), build(tmp_path)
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
    fake, one = FakeGke(), build(tmp_path)
    fake.fail = [httpx.Response(404, json={}), httpx.Response(412, json={})]
    assert make_service(fake).upload_context(one).startswith("gs://my-bucket/ctx/")


def test_an_upload_stops_at_the_builds_deadline(tmp_path: Path) -> None:
    fake, one = FakeGke(), build(tmp_path)
    now = iter([0.0, 0.0, 600.0])
    with pytest.raises(PermanentError, match="not done by the build's deadline"):
        make_service(fake, clock=lambda: next(now)).upload_context(one)
    assert fake.objects == {}


def test_an_upload_retry_gets_only_the_time_left(tmp_path: Path) -> None:
    fake, one, now = FakeGke(), build(tmp_path), [0.0]
    service = make_service(fake, clock=lambda: now[0])
    fake.fail = [httpx.Response(503)]
    with pytest.raises(RetryableError):
        service.upload_context(one)
    now[0] = 600.0
    sent = len(fake.requests)
    with pytest.raises(PermanentError, match="not done within 600s"):
        service.upload_context(one)
    assert len(fake.requests) == sent and fake.objects == {}


def test_start_creates_one_kaniko_job_and_a_repeat_rejoins_it(tmp_path: Path) -> None:
    fake = FakeGke()
    service, one = make_service(fake), build(tmp_path)
    context = service.upload_context(one)
    name = service.start(one, context)
    assert service.start(one, context) == name
    assert len(fake.sent("POST", "/jobs")) == 1
    key = hashlib.sha256(one.key.encode()).hexdigest()[:40]
    assert name == f"nhx-build-{key[:32]}-0"
    job = json.loads(fake.sent("POST", "/jobs")[0].content)
    pod = job["spec"]["template"]["spec"]
    assert job["metadata"]["labels"][KEY_LABEL] == key
    assert job["spec"]["backoffLimit"] == 0 and job["spec"]["activeDeadlineSeconds"] == 600
    assert job["spec"]["podFailurePolicy"] == {
        "rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]
    }
    assert pod["serviceAccountName"] == "builder" and pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert pod["nodeSelector"] == {"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"}
    [container] = pod["containers"]
    assert container["image"] == BUILDER_IMAGE
    assert container["args"] == [
        f"--context={context}",
        "--dockerfile=Dockerfile",
        f"--destination={DESTINATION}:t1",
        "--custom-platform=linux/amd64",
        "--digest-file=/dev/termination-log",
    ]
    assert container["resources"]["requests"] == container["resources"]["limits"]
    assert container["resources"]["limits"] == {"cpu": "1", "memory": "2Gi", "ephemeral-storage": "20Gi"}
    assert container["securityContext"] == {
        "runAsUser": 0,
        "allowPrivilegeEscalation": False,
        "seccompProfile": {"type": "RuntimeDefault"},
        "capabilities": {"drop": ["ALL"], "add": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"]},
    }


def test_a_platform_variant_goes_to_kaniko_not_the_node_selector(tmp_path: Path) -> None:
    fake = FakeGke()
    service, one = make_service(fake), build(tmp_path, platform="linux/arm64/v8")
    service.start(one, service.upload_context(one))
    pod = json.loads(fake.sent("POST", "/jobs")[0].content)["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"kubernetes.io/os": "linux", "kubernetes.io/arch": "arm64"}
    assert "--custom-platform=linux/arm64/v8" in pod["containers"][0]["args"]


def test_labels_are_ignored(tmp_path: Path) -> None:
    plain, helper = FakeGke(), FakeGke()
    started(tmp_path, plain)
    started(tmp_path, helper, labels={"role": "helper"})
    assert plain.sent("POST", "/jobs")[0].content == helper.sent("POST", "/jobs")[0].content


def test_a_rerun_after_a_failure_or_cancel_builds_again_under_the_next_name(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, "Failed", "error building image")
    context = service.upload_context(one)
    second = service.start(one, context)
    assert second.endswith("-1") and second != first
    service.cancel(second)
    third = service.start(one, context)
    assert third.endswith("-1") and len(fake.jobs) == 2
    fake.finish(third, "Complete", DIGEST)
    # Succeeded: rejoined, not rebuilt.
    assert service.start(one, context) == third


def test_a_job_being_deleted_is_not_rejoined(tmp_path: Path) -> None:
    fake = FakeGke()
    one, first = started(tmp_path, fake)
    fake.finish(first, "Complete", DIGEST)
    fake.jobs[first]["metadata"]["deletionTimestamp"] = "2026-12-01T01:00:00Z"
    service = make_service(fake)
    assert service.start(one, service.upload_context(one)).endswith("-1")


@pytest.mark.parametrize(
    "change",
    [
        lambda job: job["metadata"]["annotations"].update({TARGET_ANNOTATION: f"{DESTINATION}:other"}),
        lambda job: job["spec"]["template"]["spec"].update(serviceAccountName="someone-else"),
        lambda job: job["spec"]["template"]["spec"]["containers"][0].update(image="other@sha256:" + "0" * 64),
        lambda job: job["spec"]["template"]["spec"]["containers"][0]["args"].append("--insecure"),
        lambda job: job["spec"]["template"]["spec"]["containers"][0].update(command=["/kaniko/executor"]),
        lambda job: job["spec"]["template"]["spec"].update(initContainers=[{"name": "x", "image": "busybox"}]),
    ],
)
def test_a_job_with_the_key_but_not_this_build_is_not_rejoined(
    tmp_path: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    fake = FakeGke()
    one, first = started(tmp_path, fake)
    fake.finish(first, "Complete", DIGEST)
    change(fake.jobs[first])
    service = make_service(fake)
    assert service.start(one, service.upload_context(one)).endswith("-1")


@pytest.mark.parametrize("command", [None, []])
def test_a_job_with_no_command_by_any_spelling_is_rejoined(tmp_path: Path, command: list[str] | None) -> None:
    fake = FakeGke()
    one, first = started(tmp_path, fake)
    fake.finish(first, "Complete", DIGEST)
    fake.jobs[first]["spec"]["template"]["spec"]["containers"][0]["command"] = command
    service = make_service(fake)
    assert service.start(one, service.upload_context(one)) == first


def test_start_does_not_read_a_failed_jobs_pods(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, "Failed", "error building image")
    assert service.start(one, service.upload_context(one)).endswith("-1")
    assert fake.sent("GET", "/pods") == []


def test_a_completed_job_without_a_digest_is_built_again(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, "Complete", "")
    second = service.start(one, service.upload_context(one))
    assert second.endswith("-1") and len(fake.jobs) == 2


def test_a_disrupted_pods_digest_is_not_taken_for_its_replacements(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    # Evicted after Kaniko wrote the digest file but before the push.
    fake.pod(first, "Failed", {"terminated": {"exitCode": 137, "message": "sha256:" + "1" * 64}})
    fake.finish(first, "Complete", DIGEST)
    assert service.status(first) == Succeeded(reference=f"{DESTINATION}@{DIGEST}", attributes={"job": first})


def test_a_deleted_jobs_pod_is_not_read_for_its_successor(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    one, first = started(tmp_path, fake)
    fake.finish(first, "Failed", "error building image")
    context = service.upload_context(one)
    second = service.start(one, context)
    fake.pod(second, "Failed", {"terminated": {"exitCode": 137, "message": "killed mid-build"}})
    service.cancel(second)
    third = service.start(one, context)
    assert third == second
    assert service.status(third) == Running("no pod yet")
    fake.finish(third, "Complete", DIGEST)
    assert service.status(third) == Succeeded(reference=f"{DESTINATION}@{DIGEST}", attributes={"job": third})


def test_a_create_that_races_another_start_is_retried(tmp_path: Path) -> None:
    fake = FakeGke()
    one, _ = started(tmp_path, fake)
    service = make_service(fake)
    context = service.upload_context(one)
    fake.fail = [httpx.Response(200, json={"items": []}), httpx.Response(409, json={})]
    with pytest.raises(RetryableError, match="already exists"):
        service.start(one, context)


def test_start_refuses_a_context_outside_the_configured_bucket(tmp_path: Path) -> None:
    fake = FakeGke()
    with pytest.raises(PermanentError, match="bucket and prefix"):
        make_service(fake).start(build(tmp_path), "gs://elsewhere/ctx/x.tar.gz")
    assert fake.requests == []


def test_status_follows_the_job_to_its_digest(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    _, name = started(tmp_path, fake)
    assert service.status(name) == Running("no pod yet")
    fake.pod(name, "Pending", {"waiting": {"reason": "ContainerCreating"}})
    assert service.status(name) == Running("ContainerCreating")
    fake.pods.clear()
    fake.finish(name, "Complete", f"{DIGEST}\n")
    assert service.status(name) == Succeeded(reference=f"{DESTINATION}@{DIGEST}", attributes={"job": name})


def test_status_reports_why_a_build_failed(tmp_path: Path) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    fake.finish(name, "Failed", "INFO building\nerror building image: RUN exit 1")
    status = make_service(fake).status(name)
    assert isinstance(status, Failed)
    assert status.reason == "BackoffLimitExceeded: Job has reached the limit; error building image: RUN exit 1"


def test_a_failure_is_read_from_the_newest_pod_only(tmp_path: Path) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    # Disrupted after Kaniko wrote the digest; its replacement was then killed for memory, with no message.
    fake.pod(name, "Failed", {"terminated": {"exitCode": 137, "message": DIGEST}})
    fake.finish(name, "Failed")
    fake.pods[-1]["status"]["containerStatuses"][0]["state"]["terminated"] = {"exitCode": 137, "reason": "OOMKilled"}
    status = make_service(fake).status(name)
    assert status == Failed("BackoffLimitExceeded: Job has reached the limit; OOMKilled")
    fake.pods[-1]["status"]["containerStatuses"][0]["state"]["terminated"] = {"exitCode": 2, "message": ""}
    assert make_service(fake).status(name) == Failed("BackoffLimitExceeded: Job has reached the limit; exit code 2")


def test_a_failure_with_nothing_said_reads_plainly(tmp_path: Path) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    fake.jobs[name]["status"] = {"conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}]}
    assert make_service(fake).status(name) == Failed("DeadlineExceeded")
    fake.jobs[name]["status"] = {"conditions": [{"type": "Failed", "status": "True"}]}
    assert make_service(fake).status(name) == Failed("the build job failed")


def test_a_completed_job_without_its_target_annotation_fails(tmp_path: Path) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    fake.finish(name, "Complete", DIGEST)
    del fake.jobs[name]["metadata"]["annotations"]
    assert make_service(fake).status(name) == Failed("the build job is missing its target annotation")


def test_a_push_that_failed_after_the_build_says_so(tmp_path: Path) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    fake.finish(name, "Failed", DIGEST)
    status = make_service(fake).status(name)
    assert isinstance(status, Failed)
    assert status.reason.endswith(f"the push failed after the build ({DIGEST}); see the build pod's log")


@pytest.mark.parametrize("message", ["", "sha256:abc", "not a digest"])
def test_a_completed_job_without_a_digest_fails(tmp_path: Path, message: str) -> None:
    fake = FakeGke()
    _, name = started(tmp_path, fake)
    fake.finish(name, "Complete", message)
    assert make_service(fake).status(name) == Failed("the build job completed without writing a digest")


def test_a_job_that_is_gone_fails_and_cancel_is_safe_to_repeat(tmp_path: Path) -> None:
    fake = FakeGke()
    service = make_service(fake)
    _, name = started(tmp_path, fake)
    service.cancel(name)
    service.cancel(name)
    [first, _] = fake.sent("DELETE", name)
    assert first.url.params["propagationPolicy"] == "Background"
    assert service.status(name) == Failed(f"build job {name} is gone")


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (httpx.Response(503), RetryableError),
        (httpx.Response(429), RetryableError),
        (httpx.ConnectError("down"), RetryableError),
        (httpx.Response(403), PermanentError),
        (httpx.Response(400), PermanentError),
    ],
)
@pytest.mark.parametrize("call", ["upload", "start", "status", "cancel"])
def test_failures_map_to_the_drivers_errors_without_the_token(
    tmp_path: Path, failure: httpx.Response | Exception, error: type[Exception], call: str
) -> None:
    fake = FakeGke()
    service, one = make_service(fake), build(tmp_path)
    fake.fail = [failure]
    calls: dict[str, Callable[[], object]] = {
        "upload": lambda: service.upload_context(one),
        "start": lambda: service.start(one, f"gs://my-bucket/ctx/{'0' * 64}.tar.gz"),
        "status": lambda: service.status("nhx-build-x-0"),
        "cancel": lambda: service.cancel("nhx-build-x-0"),
    }
    with pytest.raises(error) as raised:
        calls[call]()
    assert error is not PermanentError or not isinstance(raised.value, RetryableError)
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize("call", ["start", "status"])
def test_a_body_that_is_not_the_apis_fails_for_good(tmp_path: Path, call: str) -> None:
    fake = FakeGke()
    service, one = make_service(fake), build(tmp_path)
    fake.fail = [httpx.Response(200, text="<html>a proxy</html>")]
    with pytest.raises(PermanentError, match="unexpected response"):
        if call == "start":
            service.start(one, f"gs://my-bucket/ctx/{'0' * 64}.tar.gz")
        else:
            service.status("nhx-build-x-0")


@pytest.mark.parametrize("body", [{}, {"items": None}])
def test_a_list_without_items_is_empty(body: dict[str, Any]) -> None:
    kubernetes = Kubernetes(
        API, "builds", lambda: TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    )
    assert kubernetes.list_jobs("a=b") == [] and kubernetes.job_pods("uid-1") == []


@pytest.mark.parametrize("body", [[], "text", {"items": "x"}, {"items": {}}, {"items": ["x"]}])
def test_a_list_that_is_not_one_fails_for_good(body: object) -> None:
    kubernetes = Kubernetes(
        API, "builds", lambda: TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    )
    for call in (lambda: kubernetes.list_jobs("a=b"), lambda: kubernetes.job_pods("uid-1")):
        with pytest.raises(PermanentError, match="unexpected response"):
            call()


@pytest.mark.parametrize("body", [[], "text", 1, None])
def test_a_job_that_is_not_an_object_fails_for_good(body: object) -> None:
    kubernetes = Kubernetes(
        API, "builds", lambda: TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    )
    with pytest.raises(PermanentError, match="reading the build job: unexpected response"):
        kubernetes.get_job("nhx-build-x-0")


def test_settings_are_read_and_checked() -> None:
    base = {"bucket": "my-bucket", "namespace": "builds", "service_account": "builder"}
    assert Settings.from_settings(base) == dataclasses.replace(SETTINGS, prefix="nhx-build-contexts")
    pinned = "some-fork/executor@sha256:" + "ab" * 32
    full = Settings.from_settings(
        {
            **base,
            "prefix": "/a/b/",
            "cluster_endpoint": f"{API}/",
            "cpu": "1.5",
            "memory": "4Gi",
            "ephemeral_storage": "1Ti",
            "builder_image": pinned,
        }
    )
    assert (full.prefix, full.cluster_endpoint, full.cpu, full.memory) == ("a/b", API, "1.5", "4Gi")
    assert full.ephemeral_storage == "1Ti"
    assert Settings.from_settings({**base, "cpu": "500m"}).cpu == "500m"
    assert Settings.from_settings({**base, "service_account": "kaniko.builds"}).service_account == "kaniko.builds"
    assert Settings.from_settings({**base, "cluster_endpoint": f"{API}:443"}).cluster_endpoint == f"{API}:443"
    assert full.builder_image == pinned
    for bad, match in [
        ({"namespace": "builds", "service_account": "b"}, "settings.bucket is not set"),
        ({**base, "bucket": "Bad Bucket"}, "settings.bucket must be"),
        ({**base, "namespace": "Builds"}, "settings.namespace must be"),
        ({**base, "cluster_endpoint": "http://gke.example.com"}, "cluster_endpoint"),
        ({**base, "cluster_endpoint": f"{API}/path"}, "cluster_endpoint"),
        ({**base, "cluster_endpoint": "https://gke.example.com"}, "under .gke.goog"),
        ({**base, "cluster_endpoint": "https://.gke.goog"}, "under .gke.goog"),
        ({**base, "cluster_endpoint": f"{API}#frag"}, "nothing after it"),
        ({**base, "cluster_endpoint": f"{API}:99999"}, "invalid port"),
        ({**base, "cluster_endpoint": f"{API}:abc"}, "invalid port"),
        ({**base, "service_account": "Builder"}, "settings.service_account must be"),
        ({**base, "service_account": "a." * 127 + "a"}, "settings.service_account must be"),
        ({**base, "namespace": "builds.team"}, "settings.namespace must be"),
        ({**base, "prefix": "a/./b"}, "settings.prefix"),
        ({**base, "cpu": "1.5m"}, "settings.cpu"),
        ({**base, "builder_image": "some-fork/executor:latest"}, "pinned by digest"),
        ({**base, "prefix": "a/../b"}, "settings.prefix"),
        ({**base, "memory": "lots"}, "settings.memory"),
        ({**base, "memory": "500m"}, "settings.memory"),
        ({**base, "memory": "4"}, "settings.memory"),
        ({**base, "cpu": "2Gi"}, "settings.cpu"),
        ({**base, "cpu": "0"}, "settings.cpu must be a quantity above zero"),
        ({**base, "ephemeral_storage": "0Gi"}, "settings.ephemeral_storage"),
        ({**base, "projct": "typo"}, "unknown builder.remote.settings: projct"),
    ]:
        with pytest.raises(SettingsError, match=match):
            Settings.from_settings(bad)


class TestMetadataToken:
    def test_the_token_is_cached_until_shortly_before_it_expires(self) -> None:
        now, fake = [0.0], FakeGke()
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
        now, fake = [0.0], FakeGke()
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
        fake = FakeGke()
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
        settings={"bucket": "my-bucket", "namespace": "builds", "service_account": "builder", "prefix": "ctx"}
        | settings,
        uses_credential=uses_credential,
    )


def test_the_step_refuses_a_credential_secret() -> None:
    with pytest.raises(SettingsError, match="credential_secret to null"):
        build_service(step_config(uses_credential=True), "a-key", token=lambda: TOKEN)


def test_a_cluster_endpoint_is_called_with_the_google_token() -> None:
    fake = FakeGke()
    service = build_service(
        step_config(cluster_endpoint=API),
        None,
        token=lambda: "google-token",
        transport=httpx.MockTransport(fake.handle),
    )
    service._kubernetes.list_jobs("a=b")
    assert str(fake.requests[0].url).startswith(f"{API}/apis/batch/v1/namespaces/builds/jobs")
    assert fake.requests[0].headers["Authorization"] == "Bearer google-token"


def test_in_cluster_the_pods_own_token_is_read_on_every_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cafiles: list[Path] = []
    monkeypatch.setattr(gke, "create_default_context", lambda cafile: cafiles.append(cafile) or ssl_context())
    (tmp_path / "token").write_text("pod-token-1\n")
    fake = FakeGke()
    service = build_service(
        step_config(),
        None,
        token=lambda: "google-token",
        in_cluster=tmp_path,
        transport=httpx.MockTransport(fake.handle),
    )
    service._kubernetes.list_jobs("a=b")
    (tmp_path / "token").write_text("pod-token-2\n")
    service._kubernetes.list_jobs("a=b")
    assert cafiles == [tmp_path / "ca.crt"]
    assert str(fake.requests[0].url).startswith("https://kubernetes.default.svc/apis/batch/v1/namespaces/builds/jobs")
    assert [r.headers["Authorization"] for r in fake.requests] == ["Bearer pod-token-1", "Bearer pod-token-2"]


def ssl_context() -> ssl.SSLContext:
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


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
    fake: FakeGke,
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


@pytest.mark.parametrize(("outcome", "result"), [("Complete", 0), ("Failed", 1)])
def test_a_build_runs_through_the_public_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, result: int
) -> None:
    fake = FakeGke()

    def finish() -> None:
        [name] = fake.jobs
        fake.finish(name, outcome, DIGEST if outcome == "Complete" else "error building image")

    code, rows = drive(tmp_path, monkeypatch, fake, Polls(finish))
    assert code == result
    assert rows.completed == ([("demo-1", DIGEST, None)] if result == 0 else [])
    assert len(fake.objects) == 1 and len(fake.sent("POST", "/jobs")) == 1


@pytest.mark.parametrize("lost", ["a 409 from a start that raced it", "a lost response"])
def test_the_driver_rejoins_a_job_its_first_create_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    fake = FakeGke()

    def handle(request: httpx.Request) -> httpx.Response:
        first = request.method == "POST" and request.url.path.endswith("/jobs") and not fake.jobs
        response = fake.handle(request)
        if first and lost == "a lost response":
            raise httpx.ReadError("connection reset")
        # The job was made; this start's own create then finds it there.
        return fake.handle(request) if first else response

    def finish() -> None:
        [name] = fake.jobs
        fake.finish(name, "Complete", DIGEST)

    code, rows = drive(tmp_path, monkeypatch, fake, Polls(finish), handle)
    assert code == 0 and rows.completed == [("demo-1", DIGEST, None)]
    assert list(fake.jobs) == [
        f"nhx-build-{hashlib.sha256(idempotency_key('job-1', 'demo-1').encode()).hexdigest()[:32]}-0"
    ]


@pytest.mark.parametrize("why", ["SIGTERM", "the deadline"])
def test_the_driver_deletes_the_job_it_gives_up_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    fake, now = FakeGke(), [0.0]

    def on_wait() -> None:
        if why == "SIGTERM":
            stop.set()
        else:
            now[0] = 10_000.0

    stop = Polls(on_wait)
    code, rows = drive(tmp_path, monkeypatch, fake, stop, monotonic=lambda: now[0])
    assert code == 1 and rows.completed == [] and fake.jobs == {}
    [delete] = fake.sent("DELETE", "/jobs/")
    assert delete.url.params["propagationPolicy"] == "Background"


def test_nhx_build_remote_gke_runs_the_step_with_the_gke_client(monkeypatch: pytest.MonkeyPatch) -> None:
    factories: list[object] = []
    monkeypatch.setattr(gke, "step_main", lambda make_service: factories.append(make_service) or 0)
    assert nhx_build(["remote-gke"]) == 0
    assert factories == [build_service]
