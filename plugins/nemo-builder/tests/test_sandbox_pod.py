# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox pod spec, asserted as a document."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path, PurePosixPath
from typing import cast

import pytest
from kubernetes import client as k8s
from kubernetes.client.exceptions import ApiException
from nemo_builder_plugin.run import supervise
from nemo_builder_plugin.run.supervise import (
    KANIKO_CAPABILITIES,
    RESULT_MARKER,
    SANDBOX_ROOT,
    _build_group,
    _build_script,
    _exit_code,
    _pod_manifest,
    _results_from_log,
    _warm_script,
    sandbox_pod_name,
)
from nemo_builder_plugin.steps import (
    ContextSource,
    SandboxCache,
    SandboxGroup,
    SandboxImage,
    SandboxMount,
    SandboxSpec,
    WorkLayout,
)
from urllib3 import HTTPConnectionPool
from urllib3.exceptions import ProtocolError, ReadTimeoutError


def _sandbox(**overrides: object) -> SandboxSpec:
    base: dict[str, object] = {
        "image": "nhx-kaniko:test",
        "work_pvc": "nhx-build-work",
        "node_selector": {"nhx.nvidia.com/build-node": "true"},
        "dns_nameservers": ["8.8.8.8", "1.1.1.1"],
        "cpu": "2",
        "memory": "8Gi",
        "ephemeral_storage": "20Gi",
    }
    base.update(overrides)
    return SandboxSpec.model_validate(base)


def _group(n: int = 2, *, source: ContextSource | None = None) -> SandboxGroup:
    return SandboxGroup(
        source=source or ContextSource(fileset="ws/fs-a"),
        images=[SandboxImage(image=f"demo-1-{i}", platform="linux/amd64", dockerfile="Dockerfile") for i in range(n)],
    )


def _pod():
    return _pod_manifest(
        name="nhx-sbx-abc-g0",
        namespace="nhx-builds",
        group=_group(),
        sandbox=_sandbox(),
        pvc="nhx-build-work",
        job_sub_path="jobs/default/abc",
    )


class TestOneDockerfileCannotTakeTheNode:
    def test_cpu_memory_and_ephemeral_storage_are_requested_and_limited(self) -> None:
        resources = _pod().spec.containers[0].resources
        expected = {"cpu": "2", "memory": "8Gi", "ephemeral-storage": "20Gi"}
        assert (resources.requests, resources.limits) == (expected, expected)

    def test_a_spec_from_before_ephemeral_storage_neither_requests_nor_limits_it(self) -> None:
        pod = _pod_manifest(
            name="nhx-sbx-abc-g0",
            namespace="nhx-builds",
            group=_group(),
            sandbox=_sandbox(ephemeral_storage=None),
            pvc="nhx-build-work",
            job_sub_path="jobs/default/abc",
        )
        resources = pod.spec.containers[0].resources
        assert resources.requests == resources.limits == {"cpu": "2", "memory": "8Gi"}


class TestTheSandboxPullsItsImage:
    def test_with_the_secrets_its_spec_names(self) -> None:
        pod = _pod_manifest(
            name="nhx-sbx-abc-g0",
            namespace="nhx-builds",
            group=_group(),
            sandbox=_sandbox(image_pull_secrets=["nvcr", "mirror"]),
            pvc="nhx-build-work",
            job_sub_path="jobs/default/abc",
        )
        assert pod.spec.image_pull_secrets == [
            k8s.V1LocalObjectReference(name="nvcr"),
            k8s.V1LocalObjectReference(name="mirror"),
        ]

    def test_with_none_from_a_spec_that_names_none(self) -> None:
        assert _pod().spec.image_pull_secrets is None


class TestTheSandboxHoldsNothing:
    def test_no_service_account_token(self) -> None:
        assert _pod().spec.automount_service_account_token is False

    def test_no_environment_and_no_secret_volume(self) -> None:
        container = _pod().spec.containers[0]
        assert not container.env
        assert not container.env_from
        # Nor the `<SERVICE>_SERVICE_HOST` variables the kubelet injects by default.
        assert _pod().spec.enable_service_links is False
        assert [v.name for v in _pod().spec.volumes] == ["work"]
        assert _pod().spec.volumes[0].persistent_volume_claim is not None

    def test_it_ends_even_if_its_supervisor_does_not(self) -> None:
        assert _pod().spec.active_deadline_seconds > supervise._POD_TIMEOUT_SECONDS

    def test_it_wears_the_sandbox_label(self) -> None:
        """What a NetworkPolicy selects on; without it the policy silently does not apply."""
        assert _pod().metadata.labels["nhx.nvidia.com/sandbox"] == "true"


class TestThePostureTheNamespaceAdmits:
    def test_seccomp_is_runtimedefault_not_unconfined(self) -> None:
        ctx = _pod().spec.containers[0].security_context
        assert ctx.seccomp_profile.type == "RuntimeDefault"
        assert ctx.allow_privilege_escalation is False

    def test_root_but_not_the_stock_root(self) -> None:
        ctx = _pod().spec.containers[0].security_context
        assert ctx.run_as_user == 0
        assert ctx.capabilities.drop == ["ALL"]
        assert ctx.capabilities.add == KANIKO_CAPABILITIES
        assert "NET_RAW" not in ctx.capabilities.add
        assert "MKNOD" not in ctx.capabilities.add


class TestMounts:
    def test_context_is_read_only_and_outputs_are_not(self) -> None:
        mounts = {m.mount_path: m for m in _pod().spec.containers[0].volume_mounts}
        assert mounts["/nhx-work/context/ws/fs-a"].read_only is True
        assert not mounts["/nhx-work/out/demo-1-0"].read_only
        assert not mounts["/nhx-work/out/demo-1-1"].read_only

    def test_subpaths_are_scoped_to_this_job_and_this_group(self) -> None:
        mounts = {m.mount_path: m for m in _pod().spec.containers[0].volume_mounts}
        assert mounts["/nhx-work/context/ws/fs-a"].sub_path == "jobs/default/abc/context/ws/fs-a"
        assert mounts["/nhx-work/out/demo-1-0"].sub_path == "jobs/default/abc/out/demo-1-0"

    def test_a_groups_mounts_are_read_only_at_their_targets(self) -> None:
        group = _group(1).model_copy(
            update={
                "mounts": [SandboxMount(source=ContextSource(fileset="ws/tools", context_path="bin"), target="/opt/t")]
            }
        )
        pod = _pod_manifest(
            name="nhx-sbx-abc-g0",
            namespace="nhx-builds",
            group=group,
            sandbox=_sandbox(),
            pvc="nhx-build-work",
            job_sub_path="jobs/default/abc",
        )
        mounts = {m.mount_path: m for m in pod.spec.containers[0].volume_mounts}
        assert mounts["/opt/t"].read_only is True
        assert mounts["/opt/t"].sub_path == "jobs/default/abc/context/ws/tools/bin"

    def test_only_this_groups_outputs_are_mounted(self) -> None:
        mounts = {m.mount_path for m in _pod().spec.containers[0].volume_mounts}
        assert "/nhx-work/out" not in mounts
        assert {m for m in mounts if m.startswith("/nhx-work/out/")} == {
            "/nhx-work/out/demo-1-0",
            "/nhx-work/out/demo-1-1",
        }

    def test_each_mount_is_the_same_layout_path_under_the_sandbox_root(self) -> None:
        """A subtree context is where a second path scheme would show."""
        pod = _pod_manifest(
            name="nhx-sbx-abc-g0",
            namespace="nhx-builds",
            group=_group(source=ContextSource(fileset="ws/fs-a", context_path="env/tests")),
            sandbox=_sandbox(),
            pvc="nhx-build-work",
            job_sub_path="jobs/default/abc",
        )
        for mount in pod.spec.containers[0].volume_mounts:
            relative = PurePosixPath(mount.sub_path).relative_to("jobs/default/abc")
            assert PurePosixPath(mount.mount_path) == SANDBOX_ROOT / relative

    def test_the_script_builds_from_and_writes_to_the_mounted_paths(self) -> None:
        script = _build_script(_group(1), _sandbox())
        mounts = {m.mount_path for m in _pod().spec.containers[0].volume_mounts}
        assert f"--context=dir://{WorkLayout(SANDBOX_ROOT).context(ContextSource(fileset='ws/fs-a'))}" in script
        assert "--oci-layout-path=/nhx-work/out/demo-1-0" in script
        assert {"/nhx-work/context/ws/fs-a", "/nhx-work/out/demo-1-0", "/nhx-work/out/demo-1-1"} == mounts

    def test_a_dockerfile_in_a_mount_is_passed_by_its_absolute_path(self) -> None:
        group = SandboxGroup(
            source=ContextSource(fileset="ws/fs-a"),
            mounts=[SandboxMount(source=ContextSource(fileset="ws/tools"), target="/opt/t")],
            images=[SandboxImage(image="demo-1-0", platform="linux/amd64", dockerfile="/opt/t/Dockerfile")],
        )
        assert "--dockerfile=/opt/t/Dockerfile" in _build_script(group, _sandbox())


class TestPodNames:
    def test_the_same_job_name_in_two_workspaces_is_two_pods(self) -> None:
        assert sandbox_pod_name("team-a", "demo-1", 0) != sandbox_pod_name("team-b", "demo-1", 0)

    def test_a_long_job_name_still_makes_a_legal_pod_name(self) -> None:
        name = sandbox_pod_name("default", "a" * 60 + "-1", 12)
        assert len(name) <= 63
        assert name.endswith("-g12") and "--" not in name


class TestDns:
    def test_public_resolvers_not_cluster_dns(self) -> None:
        spec = _pod().spec
        assert spec.dns_policy == "None"
        assert spec.dns_config.nameservers == ["8.8.8.8", "1.1.1.1"]


class TestTheBuildScript:
    def test_it_never_pushes(self) -> None:
        script = _build_script(_group(), _sandbox())
        assert "--no-push" in script
        assert "crane" not in script and "cosign" not in script

    def test_not_reproducible_with_kanikos_credential_helpers_off(self) -> None:
        script = _build_script(_group(2), _sandbox())
        # `--reproducible` needs more memory than a sandbox has on a large base.
        assert "--reproducible" not in script
        # An empty value turns them all off; without the flag, all of them are on.
        assert script.count("--credential-helpers= ") == 2

    def test_one_invocation_per_image_with_cleanup_between(self) -> None:
        script = _build_script(_group(3), _sandbox())
        assert script.count("/kaniko/executor") == 3
        assert script.count("--cleanup") == 3


class TestTheBuildScriptRuns:
    @staticmethod
    def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dockerfiles: list[str]) -> dict[str, int]:
        executor = tmp_path / "executor"
        # Records its arguments, one invocation a line. Exits 3 for a "broken*" Dockerfile, else 0: not 1, so only
        # kaniko's own status matches. For an "unterminated*" one, its output ends without a newline, as a
        # `RUN printf done` does. A "writes-product-name*" one writes that root file, as a `RUN` there would.
        executor.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{tmp_path / 'calls'}'\n"
            'for arg in "$@"; do case "$arg" in\n'
            "  --dockerfile=broken*) exit 3;;\n"
            "  --dockerfile=unterminated*) printf done; exit 0;;\n"
            f"  --dockerfile=writes-product-name*) : > '{tmp_path / 'product_name'}';;\n"
            "esac; done\nexit 0\n"
        )
        executor.chmod(0o755)
        monkeypatch.setattr(supervise, "KANIKO_EXECUTOR", str(executor))
        # The script empties each image's output directory; point it somewhere of the test's own.
        monkeypatch.setattr(supervise, "SANDBOX_ROOT", PurePosixPath(tmp_path))
        # And it looks for the files kind puts at the root; look in the test's own directory instead.
        monkeypatch.setattr(
            supervise, "_RUNTIME_ROOT_FILES", (str(tmp_path / "product_uuid"), str(tmp_path / "product_name"))
        )

        group = SandboxGroup(
            source=ContextSource(fileset="ws/fs-a"),
            images=[
                SandboxImage(image=f"demo-1-{i}", platform="linux/amd64", dockerfile=dockerfile)
                for i, dockerfile in enumerate(dockerfiles)
            ],
        )
        result = subprocess.run(
            ["sh", "-c", _build_script(group, _sandbox())], capture_output=True, text=True, check=False
        )
        return _results_from_log(result.stdout)

    def test_each_marker_records_kanikos_own_exit_status(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        results = self._run(tmp_path, monkeypatch, ["Dockerfile", "broken.Dockerfile", "Dockerfile"])
        assert results == {"demo-1-0": 0, "demo-1-1": 3, "demo-1-2": 0}

    def test_an_earlier_attempts_layout_is_gone_before_the_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stale = tmp_path / "out" / "demo-1-0"
        stale.mkdir(parents=True)
        for name in ("index.json", "oci-layout", ".hidden"):
            (stale / name).write_text("{}")
        (stale / "blobs").mkdir()
        results = self._run(tmp_path, monkeypatch, ["broken.Dockerfile"])
        assert results == {"demo-1-0": 3}
        assert stale.is_dir() and list(stale.iterdir()) == []

    def test_a_failing_image_does_not_abort_the_set(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        results = self._run(tmp_path, monkeypatch, ["broken.Dockerfile", "Dockerfile"])
        assert results == {"demo-1-0": 3, "demo-1-1": 0}

    def test_output_without_a_final_newline_does_not_hide_the_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        results = self._run(tmp_path, monkeypatch, ["unterminated.Dockerfile", "unterminated.Dockerfile"])
        assert results == {"demo-1-0": 0, "demo-1-1": 0}

    @staticmethod
    def _ignored(tmp_path: Path) -> list[set[str]]:
        """The paths each kaniko invocation was told to ignore, in order."""
        calls = (tmp_path / "calls").read_text().splitlines()
        return [
            {arg.removeprefix("--ignore-path=") for arg in call.split() if arg.startswith("--ignore-path=")}
            for call in calls
        ]

    def test_a_root_file_the_runtime_put_there_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As kind's createContainer hook leaves it: there before the script starts.
        (tmp_path / "product_uuid").write_text("the node's uuid")
        results = self._run(tmp_path, monkeypatch, ["Dockerfile", "Dockerfile"])
        assert results == {"demo-1-0": 0, "demo-1-1": 0}
        assert self._ignored(tmp_path) == [{str(tmp_path / "product_uuid")}] * 2

    def test_without_them_no_path_is_kept_out_of_the_image(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `--ignore-path` also keeps a path out of every layer, so here a file a `RUN` writes there must not be
        # ignored: not even by the next build, after the first one wrote it.
        results = self._run(tmp_path, monkeypatch, ["writes-product-name.Dockerfile", "Dockerfile"])
        assert results == {"demo-1-0": 0, "demo-1-1": 0}
        assert (tmp_path / "product_name").exists()
        assert self._ignored(tmp_path) == [set(), set()]


class _Api:
    """The pod calls a sandbox makes, failing where told to."""

    def __init__(
        self, *, create: Exception | None = None, create_failures: int = -1, delete: Exception | None = None
    ) -> None:
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.timeouts: list[tuple[float, float]] = []
        self._create, self._create_failures, self._delete = create, create_failures, delete

    def create_namespaced_pod(self, *, namespace: str, body: k8s.V1Pod, _request_timeout: tuple[float, float]) -> None:
        self.timeouts.append(_request_timeout)
        if self._create and self._create_failures != 0:
            self._create_failures -= 1
            raise self._create
        self.created.append(body.metadata.name)

    def delete_namespaced_pod(self, *, name: str, namespace: str, grace_period_seconds: int) -> None:
        self.deleted.append(name)
        if self._delete:
            raise self._delete

    def list_namespaced_pod(self, **kwargs: object) -> None:
        """Only named: the faked Watch streams the pods."""


class _Clock:
    """Stands in for supervise's locally bound clock functions.

    Patching ``supervise.time.sleep`` would patch the shared ``time`` module, so every other thread in the
    worker would record its sleeps here and spin, and a failing assert would then format a list too long to
    print before the test timed out.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestEachSandboxFailsAlone:
    NAME = "nhx-sbx-abc-g0"
    BUILT = f"{RESULT_MARKER} demo-1-0 0\n{RESULT_MARKER} demo-1-1 0\n"

    def _build(
        self, monkeypatch: pytest.MonkeyPatch, api: _Api, *, log: str = BUILT, read: Exception | None = None
    ) -> int:
        def read_log(api: object, *, name: str, namespace: str) -> str:
            if read:
                raise read
            return log

        monkeypatch.setattr(supervise, "_await_pod", lambda api, *, name, namespace: "Succeeded")
        monkeypatch.setattr(supervise, "_read_pod_log", read_log)
        return _build_group(
            cast(k8s.CoreV1Api, api), name=self.NAME, manifest=_pod(), group=_group(2), namespace="nhx-builds"
        )

    def test_a_sandbox_that_cannot_be_created_fails_only_its_own_images(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = _Clock()
        monkeypatch.setattr(supervise, "sleep", clock.sleep)
        api = _Api(create=ApiException(status=403, reason="Forbidden"))
        assert self._build(monkeypatch, api) == 2
        assert api.deleted == []
        assert clock.sleeps == []

    def test_a_sandbox_the_quota_rejects_waits_for_room(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = _Clock()
        sleeps = clock.sleeps
        monkeypatch.setattr(supervise, "monotonic", clock.monotonic)
        monkeypatch.setattr(supervise, "sleep", clock.sleep)
        quota = ApiException(status=403, reason="Forbidden")
        quota.body = 'pods "nhx-sbx-abc-g0" is forbidden: exceeded quota: compute, requested: cpu=2'
        api = _Api(create=quota, create_failures=3)
        assert self._build(monkeypatch, api) == 0
        assert api.created == [self.NAME]
        assert sleeps == [5.0, 10.0, 20.0]
        assert api.timeouts == [(60.0, 60.0)] * 4

        sleeps.clear()
        monkeypatch.setattr(supervise, "_RETRY_ATTEMPTS", 2)
        assert self._build(monkeypatch, _Api(create=ApiException(status=429, reason="Too Many Requests"))) == 2
        assert sleeps == [5.0]

        # The last wait is cut to the time left, and each create is bounded by it too.
        sleeps.clear()
        monkeypatch.setattr(supervise, "_RETRY_ATTEMPTS", 60)
        monkeypatch.setattr(supervise, "_RETRY_DEADLINE_SECONDS", 12)
        api = _Api(create=quota)
        assert self._build(monkeypatch, api) == 2
        assert sleeps == [5.0, 7.0]
        assert api.timeouts == [(12.0, 12.0), (7.0, 7.0), (1.0, 1.0)]

    def test_a_log_that_cannot_be_read_fails_the_group_and_the_sandbox_is_still_deleted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = _Api()
        assert self._build(monkeypatch, api, read=ApiException(status=400, reason="container is waiting")) == 2
        assert api.deleted == [self.NAME]

    def test_a_sandbox_that_cannot_be_deleted_keeps_what_it_built(self, monkeypatch: pytest.MonkeyPatch) -> None:
        api = _Api(delete=ApiException(status=404, reason="Not Found"))
        assert self._build(monkeypatch, api) == 0
        assert api.deleted == [self.NAME]

    def test_the_log_is_logged_a_line_at_a_time(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=supervise.__name__):
            self._build(monkeypatch, _Api(), log="STEP 1/2\nSTEP 2/2\n" + self.BUILT)
        messages = [record.getMessage() for record in caplog.records]
        assert "  STEP 1/2" in messages and "  STEP 2/2" in messages


def test_a_dead_sandbox_reports_why_it_died(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    killed = k8s.V1ContainerStatus(
        name="sandbox",
        image="nhx-kaniko:test",
        image_id="",
        ready=False,
        restart_count=0,
        state=k8s.V1ContainerState(terminated=k8s.V1ContainerStateTerminated(exit_code=137, reason="OOMKilled")),
    )
    pod = k8s.V1Pod(status=k8s.V1PodStatus(phase="Failed", container_statuses=[killed]))

    class Watch:
        def stream(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
            return [{"object": pod}]

        def stop(self) -> None:
            pass

    monkeypatch.setattr(supervise, "Watch", Watch)
    monkeypatch.setattr(supervise, "_read_pod_log", lambda api, *, name, namespace: "")
    with caplog.at_level(logging.ERROR, logger=supervise.__name__):
        failures = _build_group(
            cast(k8s.CoreV1Api, _Api()), name="nhx-sbx-abc-g0", manifest=_pod(), group=_group(1), namespace="b"
        )
    assert failures == 1
    assert "no result recorded (sandbox phase Failed: sandbox OOMKilled (exit 137))" in caplog.text


class TestAwaitPod:
    """A watch the API server closes early is opened again: only the deadline ends the wait."""

    NAME = "nhx-sbx-abc-g0"

    @staticmethod
    def _event(phase: str) -> dict[str, object]:
        return {"object": k8s.V1Pod(status=k8s.V1PodStatus(phase=phase))}

    def _await(
        self, monkeypatch: pytest.MonkeyPatch, streams: list[list[dict[str, object]] | Exception]
    ) -> tuple[str, list[int], _Clock]:
        """Await the pod through watches that each yield one of ``streams`` in turn, advancing the clock a minute each."""
        clock = _Clock()
        timeouts: list[int] = []
        remaining = list(streams)

        class Watch:
            def stream(
                self, *args: object, timeout_seconds: int, _request_timeout: tuple[float, float], **kwargs: object
            ) -> list[dict[str, object]]:
                timeouts.append(timeout_seconds)
                # The client gives up on a silent connection soon after the server would have closed it.
                assert _request_timeout[1] <= timeout_seconds + supervise._WATCH_READ_SLACK_SECONDS
                assert timeout_seconds <= supervise._WATCH_WINDOW_SECONDS
                clock.now += 60
                stream = remaining.pop(0) if remaining else []
                if isinstance(stream, Exception):
                    raise stream
                return stream

            def stop(self) -> None:
                pass

        monkeypatch.setattr(supervise, "Watch", Watch)
        monkeypatch.setattr(supervise, "monotonic", clock.monotonic)
        monkeypatch.setattr(supervise, "sleep", clock.sleep)
        phase = supervise._await_pod(cast(k8s.CoreV1Api, _Api()), name=self.NAME, namespace="b")
        return phase, timeouts, clock

    def test_a_watch_that_closes_early_is_opened_again_until_the_sandbox_ends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        phase, timeouts, _ = self._await(
            monkeypatch, [[self._event("Pending")], [self._event("Running")], [self._event("Succeeded")]]
        )
        assert phase == "Succeeded"
        assert len(timeouts) == 3
        assert timeouts == sorted(timeouts, reverse=True), "each watch asks only for the time left"

    @pytest.mark.parametrize(
        "error", [ApiException(status=410, reason="Gone"), ProtocolError("Connection broken")], ids=["410", "dropped"]
    )
    def test_a_watch_that_fails_is_opened_again(self, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
        phase, timeouts, _ = self._await(monkeypatch, [error, [self._event("Failed")]])
        assert phase == "Failed"
        assert len(timeouts) == 2

    def test_a_silent_watch_is_noticed_within_minutes_not_at_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A watch the server keeps open while the pod runs sends nothing, so a dead connection looks the same;
        each watch is short, so the client's read timeout catches one long before the build's hour is up."""
        _, timeouts, _ = self._await(monkeypatch, [[self._event("Running")], [self._event("Succeeded")]])
        assert timeouts[0] <= supervise._WATCH_WINDOW_SECONDS < supervise._POD_TIMEOUT_SECONDS / 4

    @pytest.mark.parametrize("status", [401, 403, 404])
    def test_a_watch_the_api_server_refuses_is_not_retried(self, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
        with pytest.raises(ApiException):
            self._await(monkeypatch, [ApiException(status=status, reason="refused"), [self._event("Succeeded")]])

    @pytest.mark.parametrize("status", [410, 429, 500, 503])
    def test_a_watch_that_fails_for_now_is_opened_again(self, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
        phase, timeouts, _ = self._await(
            monkeypatch, [ApiException(status=status, reason="later"), [self._event("Failed")]]
        )
        assert phase == "Failed"
        assert len(timeouts) == 2

    def test_a_watch_that_goes_silent_is_opened_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        phase, timeouts, _ = self._await(
            monkeypatch,
            [ReadTimeoutError(HTTPConnectionPool("api.test"), "", "read timed out"), [self._event("Succeeded")]],
        )
        assert phase == "Succeeded"
        assert len(timeouts) == 2

    def test_only_the_deadline_ends_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        phase, _, clock = self._await(monkeypatch, [])
        assert phase == "Unknown"
        assert clock.now >= supervise._POD_TIMEOUT_SECONDS


class TestResultParsing:
    def test_reads_per_image_exit_codes_from_the_log(self) -> None:
        log = f"noise\n{RESULT_MARKER} demo-1-0 0\nmore noise\n{RESULT_MARKER} demo-1-1 1\n"
        assert _results_from_log(log) == {"demo-1-0": 0, "demo-1-1": 1}

    def test_reads_a_bytes_log_too(self) -> None:
        log = f"\x1b[36mINFO\x1b[0m noise\n{RESULT_MARKER} demo-1-0 0\n".encode()
        assert _results_from_log(log) == {"demo-1-0": 0}

    def test_undecodable_bytes_do_not_lose_the_verdict(self) -> None:
        log = b"\xff\xfe garbage\n" + f"{RESULT_MARKER} demo-1-0 0\n".encode()
        assert _results_from_log(log) == {"demo-1-0": 0}

    def test_a_bytes_repr_string_finds_nothing_which_is_why_the_source_is_fixed(self) -> None:
        """The client's `str` for a non-UTF-8 log is a bytes repr; `_read_pod_log` avoids it."""
        broken = "b'" + f"noise\\n{RESULT_MARKER} demo-1-0 0\\n" + "'"
        assert "\n" not in broken.replace("\\n", "")
        assert _results_from_log(broken) == {}

    def test_ignores_lines_that_only_look_like_markers(self) -> None:
        log = f"{RESULT_MARKER} demo-1-0 notanumber\n{RESULT_MARKER} oops\n"
        assert _results_from_log(log) == {}

    @pytest.mark.parametrize("code", ["²", "①", "٣"])
    def test_a_digit_int_cannot_read_is_ignored_rather_than_raised(self, code: str) -> None:
        log = f"{RESULT_MARKER} demo-1-0 {code}\n{RESULT_MARKER} demo-1-1 0\n"
        assert _results_from_log(log) == {"demo-1-1": 0}


class TestExitCode:
    def test_a_partial_failure_still_lets_push_run(self) -> None:
        assert _exit_code(failures=1, total=10) == 0

    def test_a_clean_set_succeeds(self) -> None:
        assert _exit_code(failures=0, total=3) == 0

    def test_a_set_where_nothing_built_fails_the_step(self) -> None:
        assert _exit_code(failures=3, total=3) == 1

    def test_a_single_image_set_that_failed_fails_the_step(self) -> None:
        assert _exit_code(failures=1, total=1) == 1


CACHE = SandboxCache(bases="builder-cache/ws-0123/bases", pruner_image="nhx-builder-tasks:test", ttl_hours=336)


def _cached_pod(group: SandboxGroup | None = None, **cache: object) -> k8s.V1Pod:
    return _pod_manifest(
        name="nhx-sbx-abc-g0",
        namespace="nhx-builds",
        group=group or _group(),
        sandbox=_sandbox(cache=CACHE.model_copy(update=cache)),
        pvc="nhx-build-work",
        job_sub_path="jobs/default/abc",
    )


def _mounts(container: k8s.V1Container) -> dict[str, tuple[str, bool]]:
    return {m.mount_path: (m.sub_path, bool(m.read_only)) for m in container.volume_mounts}


class TestTheCacheFlags:
    def test_without_a_cache_kaniko_reads_none(self) -> None:
        script = _build_script(_group(2), _sandbox())
        assert script.count("--no-push-cache") == 2
        assert "--cache" not in script.replace("--no-push-cache", "")

    def test_bases_come_from_the_cache_and_no_layer_is_cached(self) -> None:
        script = _build_script(_group(1), _sandbox(cache=CACHE))
        for flag in (
            # kaniko reads `--cache-dir` only with the cache on; both layer caches stay off.
            "--cache=true",
            "--cache-run-layers=false",
            "--cache-copy-layers=false",
            # The pruner alone expires a base: kaniko pulling one past a TTL of its own pulls it in every build.
            "--cache-ttl=876000h",
            "--cache-dir=/nhx-cache/bases",
            "--no-push-cache",
        ):
            assert f" {flag} " in script
        assert "--cache-from" not in script
        assert "--cache-to" not in script
        assert "--cache-repo" not in script


class TestTheCacheMounts:
    def test_no_dockerfile_can_change_the_cache(self) -> None:
        mounts = _mounts(_cached_pod().spec.containers[0])
        assert {path: mount for path, mount in mounts.items() if path.startswith("/nhx-cache")} == {
            "/nhx-cache/bases": ("builder-cache/ws-0123/bases", True)
        }

    def test_without_a_cache_nothing_of_it_is_mounted_and_nothing_runs_first(self) -> None:
        pod = _pod()
        assert pod.spec.init_containers is None
        assert not [path for path in _mounts(pod.spec.containers[0]) if path.startswith("/nhx-cache")]


class TestTheCachesWriters:
    def test_pruning_then_warming_run_before_any_dockerfile(self) -> None:
        init = _cached_pod().spec.init_containers
        assert [c.name for c in init] == ["cache-prune", "cache-warm"]

    def test_the_pruner_runs_the_step_image_over_the_bases_alone(self) -> None:
        prune = _cached_pod().spec.init_containers[0]
        assert prune.image == "nhx-builder-tasks:test"
        assert prune.command == [
            "nhx-build",
            "cache-prune",
            "--bases=/nhx-cache/bases",
            "--ttl-hours=336",
            # Past the sandbox's deadline, with room for the nodes' clocks to disagree.
            f"--reader-seconds={supervise._POD_DEADLINE_SECONDS + 15 * 60}",
        ]
        assert _mounts(prune) == {"/nhx-cache/bases": ("builder-cache/ws-0123/bases", False)}
        assert prune.security_context.capabilities.add == []

    def test_the_warmer_writes_only_the_bases_and_reads_its_inputs_at_paths_of_its_own(self) -> None:
        # A mount at a path of the spec's choosing, such as /usr/local/bin, could replace what the warmer runs.
        group = SandboxGroup(
            source=ContextSource(fileset="ws/fs-a"),
            mounts=[
                SandboxMount(source=ContextSource(fileset="ws/fs-b"), target="/opt/shared"),
                SandboxMount(source=ContextSource(fileset="ws/fs-c"), target="/usr/local/bin"),
            ],
            images=[
                SandboxImage(image="demo-1-0", platform="linux/arm64", dockerfile="/opt/shared/sub/Dockerfile"),
                SandboxImage(image="demo-1-1", platform="linux/amd64", dockerfile="Dockerfile"),
            ],
        )
        warm = _cached_pod(group).spec.init_containers[1]
        assert warm.image == "nhx-kaniko:test"
        mounts = _mounts(warm)
        assert [path for path, (_, read_only) in mounts.items() if not read_only] == ["/nhx-cache/bases"]
        assert "/opt/shared" not in mounts and "/usr/local/bin" not in mounts
        volume = WorkLayout(PurePosixPath("jobs/default/abc"))
        assert mounts["/nhx-warm/0"] == (str(volume.context(ContextSource(fileset="ws/fs-b"))), True)
        script = warm.command[2]
        assert "--dockerfile=/nhx-warm/0/sub/Dockerfile --customPlatform=linux/arm64" in script
        assert f"--dockerfile={SANDBOX_ROOT}/" in script
        assert " timeout " not in f" {script}"
        assert "/busybox/timeout" in script

    def test_the_build_still_sees_its_mounts_where_it_asked(self) -> None:
        group = SandboxGroup(
            source=ContextSource(fileset="ws/fs-a"),
            mounts=[SandboxMount(source=ContextSource(fileset="ws/fs-b"), target="/opt/shared")],
            images=[SandboxImage(image="demo-1-0", platform="linux/arm64", dockerfile="/opt/shared/Dockerfile")],
        )
        build = _cached_pod(group).spec.containers[0]
        assert "/opt/shared" in _mounts(build)
        assert "--dockerfile=/opt/shared/Dockerfile" in build.command[2]

    def test_the_cache_writers_fit_inside_the_sandboxs_own_resources(self) -> None:
        pod = _cached_pod()
        build = pod.spec.containers[0].resources
        for container in pod.spec.init_containers:
            assert (container.resources.requests, container.resources.limits) == (build.requests, build.limits)
            assert container.security_context.allow_privilege_escalation is False
            assert container.security_context.capabilities.drop == ["ALL"]

    def test_a_base_the_warmer_cannot_fetch_never_fails_the_sandbox(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warmer = _fake_busybox(tmp_path, monkeypatch, warmer_exit=1)
        result = subprocess.run(["sh", "-c", _warm_script(_group(2))], capture_output=True, text=True, check=False)
        assert result.returncode == 0
        assert len(warmer.read_text().splitlines()) == 2
        assert "demo-1-1: base images not cached" in result.stdout

    def test_warming_shares_one_budget_so_the_builds_keep_their_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _fake_busybox(tmp_path, monkeypatch, warmer_exit=0, warm_seconds=2)
        monkeypatch.setattr(supervise, "_WARM_BUDGET_SECONDS", 3)
        result = subprocess.run(["sh", "-c", _warm_script(_group(4))], capture_output=True, text=True, check=False)
        assert result.returncode == 0
        timeouts = [int(line.split()[0]) for line in calls.read_text().splitlines()]
        # Each warm gets what is left of the budget; once it is spent the rest are left to kaniko to pull.
        assert 2 <= timeouts[0] <= 3 and all(t <= 3 for t in timeouts) and len(timeouts) < 4
        assert "base images not cached: no time left to warm them" in result.stdout


def _fake_busybox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, warmer_exit: int, warm_seconds: int = 0) -> Path:
    """A busybox of the test's own: `timeout` records its limit and runs the rest; `date` is the host's."""
    busybox = tmp_path / "busybox"
    busybox.mkdir()
    calls = tmp_path / "calls"
    (busybox / "timeout").write_text(f'#!/bin/sh\nprintf "%s %s\\n" "$1" "$*" >> \'{calls}\'\nshift\nexec "$@"\n')
    (busybox / "date").symlink_to("/bin/date")
    warmer = tmp_path / "warmer"
    warmer.write_text(f"#!/bin/sh\nsleep {warm_seconds}\nexit {warmer_exit}\n")
    for tool in (busybox / "timeout", warmer):
        tool.chmod(0o755)
    monkeypatch.setattr(supervise, "KANIKO_WARMER", str(warmer))
    monkeypatch.setattr(supervise, "BUSYBOX", busybox)
    return calls


class TestTheCachesLogs:
    def test_the_build_log_is_read_from_the_build_container_by_name(self) -> None:
        calls: list[dict[str, object]] = []

        class Api:
            def read_namespaced_pod_log(self, **kwargs: object) -> object:
                calls.append(kwargs)
                return type("Response", (), {"data": b"log"})()

        assert supervise._read_pod_log(cast(k8s.CoreV1Api, Api()), name="p", namespace="n") == "log"
        assert calls[0]["container"] == "build"

    def test_an_init_container_that_failed_is_named_in_why_the_sandbox_ended(self) -> None:
        def status(name: str, code: int) -> k8s.V1ContainerStatus:
            return k8s.V1ContainerStatus(
                name=name,
                image="i",
                image_id="",
                ready=False,
                restart_count=0,
                state=k8s.V1ContainerState(terminated=k8s.V1ContainerStateTerminated(exit_code=code, reason="Error")),
            )

        pod = k8s.V1Pod(
            status=k8s.V1PodStatus(
                phase="Failed", init_container_statuses=[status("cache-prune", 0), status("cache-warm", 137)]
            )
        )
        assert supervise._terminations(pod) == ": cache-warm Error (exit 137)"
