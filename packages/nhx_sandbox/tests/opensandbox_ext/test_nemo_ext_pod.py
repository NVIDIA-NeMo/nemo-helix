# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The OpenSandbox server extension's pod builder and pod state reader."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("kubernetes")

from kubernetes.client import (
    V1ContainerState,
    V1ContainerStateRunning,
    V1ContainerStateTerminated,
    V1ContainerStateWaiting,
    V1ContainerStatus,
    V1Pod,
    V1PodStatus,
)
from nemo_ext_pod import (
    add_agent_bundle,
    add_process_oom_kill,
    add_sandbox_audit,
    add_services,
    agent_bundle_state,
    move_egress_api,
    service_states,
)
from nhx_sandbox.harbor_opensandbox_services import ComposeServices, SandboxAgentBundle, parse_compose_services

SERVICES = parse_compose_services(
    {
        "volumes": ["shared"],
        "services": [
            {
                "name": "db",
                "image": "docker.io/library/postgres:16",
                "env": {"POSTGRES_PASSWORD": "pw"},
                "ports": [5432],
                "readiness": {"exec": ["pg_isready"]},
                "volume_mounts": [{"name": "shared", "mount_path": "/data"}],
                "shm_size": "1Gi",
            },
            {"name": "migrate", "image": "docker.io/library/busybox:1", "command": ["true"], "role": "run_once"},
            {"name": "cache", "image": "docker.io/library/redis:7"},
            {
                "name": "worker",
                "image": "docker.io/library/redis:7",
                "role": "after_main",
                "readiness": {"exec": ["redis-cli", "ping"]},
                "resources": {"limits": {"cpu": "1"}},
            },
        ],
        "main": {"volume_mounts": [{"name": "shared", "mount_path": "/shared"}], "add_capabilities": ["SYS_PTRACE"]},
    }
)


def stock_pod_spec(*, egress: bool = True) -> dict[str, Any]:
    """The parts of the pod spec opensandbox-server 1.1.1 builds that ``add_services`` touches."""
    containers: list[dict[str, Any]] = [
        {
            "name": "sandbox",
            "image": "registry.example.com/task:1",
            "securityContext": {"capabilities": {"drop": ["NET_ADMIN"]}},
        }
    ]
    if egress:
        containers.append(
            {
                "name": "egress",
                "image": "registry.example.com/egress:1",
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": 18080}, "periodSeconds": 1},
            }
        )
    return {
        "initContainers": [{"name": "execd-installer", "image": "registry.example.com/execd:1"}],
        "containers": containers,
        "volumes": [{"name": "opensandbox-bin", "emptyDir": {}}],
    }


def test_services_are_placed_by_role_after_egress() -> None:
    pod_spec = stock_pod_spec()

    add_services(pod_spec, SERVICES, "Always")

    assert [c["name"] for c in pod_spec["initContainers"]] == ["execd-installer", "egress", "db", "migrate", "cache"]
    assert [c["name"] for c in pod_spec["containers"]] == ["sandbox", "worker"]
    init = {c["name"]: c for c in pod_spec["initContainers"]}
    assert init["egress"]["restartPolicy"] == "Always"
    assert init["egress"]["startupProbe"]["httpGet"]["port"] == 18080

    db = init["db"]
    assert db["restartPolicy"] == "Always"
    assert db["imagePullPolicy"] == "Always"
    assert db["startupProbe"]["exec"]["command"] == ["pg_isready"]
    assert db["readinessProbe"]["failureThreshold"] == 3
    # Compose's default healthcheck timeout, so a check slower than a few seconds still passes.
    assert db["startupProbe"]["timeoutSeconds"] == db["readinessProbe"]["timeoutSeconds"] == 30
    assert db["env"] == [{"name": "POSTGRES_PASSWORD", "value": "pw"}]
    assert db["volumeMounts"] == [
        {"name": "nemo-vol-shared", "mountPath": "/data", "readOnly": False},
        {"name": "nemo-shm-db", "mountPath": "/dev/shm"},
    ]
    assert db["securityContext"]["capabilities"]["drop"] == ["NET_ADMIN", "NET_RAW"]

    migrate = init["migrate"]
    assert migrate["command"] == ["true"]
    assert not {"restartPolicy", "startupProbe", "readinessProbe"} & migrate.keys()

    # A sidecar without readiness only holds the next container until it starts.
    assert init["cache"]["restartPolicy"] == "Always"
    assert "startupProbe" not in init["cache"]

    worker = pod_spec["containers"][1]
    assert "restartPolicy" not in worker and "startupProbe" not in worker
    assert worker["readinessProbe"]["exec"]["command"] == ["redis-cli", "ping"]
    assert worker["resources"] == {"limits": {"cpu": "1"}}


def test_a_spec_that_only_changes_main_sets_its_working_dir_and_adds_no_containers() -> None:
    pod_spec = stock_pod_spec()
    add_services(
        pod_spec, parse_compose_services({"main": {"command": ["/app/run.sh"], "working_dir": "/app"}}), "Always"
    )

    sandbox = pod_spec["containers"][0]
    assert sandbox["workingDir"] == "/app"
    assert [container["name"] for container in pod_spec["containers"]] == ["sandbox"]
    assert pod_spec["hostAliases"] == [{"ip": "127.0.0.1", "hostnames": ["main"]}]


def test_pod_gets_volumes_host_aliases_and_main_options() -> None:
    pod_spec = stock_pod_spec()

    add_services(pod_spec, SERVICES, "IfNotPresent")

    assert pod_spec["volumes"][1:] == [
        {"name": "nemo-vol-shared", "emptyDir": {}},
        {"name": "nemo-shm-db", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}},
    ]
    assert pod_spec["hostAliases"] == [{"ip": "127.0.0.1", "hostnames": ["db", "migrate", "cache", "worker", "main"]}]
    sandbox = pod_spec["containers"][0]
    assert sandbox["volumeMounts"] == [{"name": "nemo-vol-shared", "mountPath": "/shared", "readOnly": False}]
    assert sandbox["securityContext"]["capabilities"] == {"drop": ["NET_ADMIN"], "add": ["SYS_PTRACE"]}


def test_the_egress_api_moves_with_its_port_and_probes_after_the_bundle() -> None:
    pod_spec = stock_pod_spec()
    # The bundle moves egress into the init containers first, copying its readiness probe as a startup probe.
    add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")
    egress = next(c for c in pod_spec["initContainers"] if c["name"] == "egress")
    egress["ports"] = [{"name": "egress-api", "containerPort": 18080}]
    egress["env"] = [{"name": "OPENSANDBOX_EGRESS_HTTP_ADDR", "value": ":18080"}]

    assert move_egress_api(pod_spec, 18081)

    assert egress["env"] == [{"name": "OPENSANDBOX_EGRESS_HTTP_ADDR", "value": ":18081"}]
    assert egress["ports"] == [{"name": "egress-api", "containerPort": 18081}]
    assert egress["readinessProbe"]["httpGet"]["port"] == 18081
    assert egress["startupProbe"]["httpGet"]["port"] == 18081


def test_a_sandbox_without_network_policy_has_no_egress_api_to_move() -> None:
    assert not move_egress_api(stock_pod_spec(egress=False), 18081)


def test_security_narrows_each_container_and_tmpfs_gets_its_own_memory_volume() -> None:
    pod_spec = stock_pod_spec()
    services = parse_compose_services(
        {
            "services": [
                {
                    "name": "cache",
                    "image": "docker.io/library/redis:7",
                    "security": {"run_as_user": 999, "drop_capabilities": ["ALL"]},
                    "tmpfs": [{"mount_path": "/data"}],
                }
            ],
            "main": {
                "add_capabilities": ["SYS_PTRACE"],
                "security": {
                    "run_as_user": 1000,
                    "run_as_group": 1000,
                    "read_only_root_filesystem": True,
                    "drop_capabilities": ["ALL"],
                    "no_new_privileges": True,
                },
                "tmpfs": [{"mount_path": "/tmp", "size_limit": "32Mi"}, {"mount_path": "/tests"}],
            },
        }
    )

    add_services(pod_spec, services, "IfNotPresent")

    sandbox = pod_spec["containers"][0]
    # The stock drop and main's one added capability survive; Kubernetes drops first, then adds.
    assert sandbox["securityContext"] == {
        "capabilities": {"drop": ["ALL", "NET_ADMIN"], "add": ["SYS_PTRACE"]},
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "readOnlyRootFilesystem": True,
        "allowPrivilegeEscalation": False,
    }
    assert sandbox["volumeMounts"] == [
        {"name": "nemo-t0-sandbox", "mountPath": "/tmp"},
        {"name": "nemo-t1-sandbox", "mountPath": "/tests"},
    ]

    cache = next(container for container in pod_spec["initContainers"] if container["name"] == "cache")
    assert cache["securityContext"] == {
        "privileged": False,
        "capabilities": {"drop": ["ALL", "NET_ADMIN", "NET_RAW"]},
        "runAsUser": 999,
    }
    assert cache["volumeMounts"] == [{"name": "nemo-t0-cache", "mountPath": "/data"}]

    # Each tmpfs is a volume of its own, so no two containers share one.
    assert [volume for volume in pod_spec["volumes"] if volume["name"].startswith("nemo-t")] == [
        {"name": "nemo-t0-cache", "emptyDir": {"medium": "Memory"}},
        {"name": "nemo-t0-sandbox", "emptyDir": {"medium": "Memory", "sizeLimit": "32Mi"}},
        {"name": "nemo-t1-sandbox", "emptyDir": {"medium": "Memory"}},
    ]


@pytest.mark.parametrize(
    ("where", "spec", "message"),
    [
        ("pod", {"main": {"security": {"run_as_user": 0}}}, "sandbox: the sandbox runs as runAsUser 1000"),
        ("container", {"main": {"security": {"run_as_user": 0}}}, "sandbox: the sandbox runs as runAsUser 1000"),
        (
            "pod",
            {"services": [{"name": "db", "image": "docker.io/x:1", "security": {"run_as_user": 0}}]},
            "db: the sandbox runs as runAsUser 1000",
        ),
        (
            "pod",
            {"main": {"security": {"run_as_user": 1000, "run_as_group": 0}}},
            "sandbox: the sandbox runs as runAsGroup 1000",
        ),
    ],
)
def test_a_task_cannot_replace_the_uid_or_gid_the_template_sets(where: str, spec: dict[str, Any], message: str) -> None:
    pod_spec = stock_pod_spec()
    identity = {"runAsUser": 1000, "runAsGroup": 1000}
    if where == "pod":
        pod_spec["securityContext"] = identity
    else:
        pod_spec["containers"][0]["securityContext"].update(identity)

    with pytest.raises(ValueError, match=message):
        add_services(pod_spec, parse_compose_services(spec), "IfNotPresent")


def test_a_task_may_repeat_the_uid_the_template_sets() -> None:
    pod_spec = stock_pod_spec()
    pod_spec["securityContext"] = {"runAsUser": 1000}

    add_services(pod_spec, parse_compose_services({"main": {"security": {"run_as_user": 1000}}}), "IfNotPresent")

    assert pod_spec["containers"][0]["securityContext"]["runAsUser"] == 1000


def template_pod_spec() -> dict[str, Any]:
    """The stock pod built from the example BatchSandbox template, which mounts writable folders for Harbor."""
    pod_spec = stock_pod_spec()
    pod_spec["volumes"] += [
        {"name": "harbor-logs", "emptyDir": {"sizeLimit": "2Gi"}},
        {"name": "harbor-solution", "emptyDir": {"sizeLimit": "1Gi"}},
        {"name": "harbor-installed-agent", "emptyDir": {"sizeLimit": "2Gi"}},
    ]
    pod_spec["containers"][0]["volumeMounts"] = [
        {"name": "harbor-logs", "mountPath": "/logs"},
        {"name": "harbor-solution", "mountPath": "/solution"},
        {"name": "harbor-installed-agent", "mountPath": "/installed-agent"},
    ]
    return pod_spec


def test_main_s_own_logs_and_solution_mounts_replace_the_template_s() -> None:
    pod_spec = template_pod_spec()
    services = parse_compose_services(
        {
            "volumes": ["main-anon-0"],
            "main": {
                "volume_mounts": [{"name": "main-anon-0", "mount_path": "/logs"}],
                "tmpfs": [{"mount_path": "/solution/", "size_limit": "4Mi"}],
            },
        }
    )

    add_services(pod_spec, services, "IfNotPresent")

    # One mount per path: the task's own at /logs and /solution, the template's at /installed-agent.
    assert pod_spec["containers"][0]["volumeMounts"] == [
        {"name": "harbor-installed-agent", "mountPath": "/installed-agent"},
        {"name": "nemo-vol-main-anon-0", "mountPath": "/logs", "readOnly": False},
        {"name": "nemo-t0-sandbox", "mountPath": "/solution"},
    ]


def test_main_s_mounts_elsewhere_leave_the_template_s_alone() -> None:
    pod_spec = template_pod_spec()

    add_services(pod_spec, parse_compose_services({"main": {"tmpfs": [{"mount_path": "/tmp"}]}}), "IfNotPresent")

    assert [mount["mountPath"] for mount in pod_spec["containers"][0]["volumeMounts"]] == [
        "/logs",
        "/solution",
        "/installed-agent",
        "/tmp",
    ]


@pytest.mark.parametrize("path", ["/installed-agent", "/installed-agent/bin", "//installed-agent"])
def test_main_cannot_mount_over_the_agent_s_install(path: str) -> None:
    with pytest.raises(ValueError, match="the agent is installed in /installed-agent"):
        add_services(
            template_pod_spec(), parse_compose_services({"main": {"tmpfs": [{"mount_path": path}]}}), "IfNotPresent"
        )


def test_main_cannot_replace_a_mount_the_sandbox_needs() -> None:
    # A mount the server adds for itself, which a task's tmpfs would hide.
    pod_spec = template_pod_spec()
    pod_spec["containers"][0]["volumeMounts"].append({"name": "opensandbox-bin", "mountPath": "/opt/opensandbox"})
    services = parse_compose_services({"main": {"tmpfs": [{"mount_path": "/opt/opensandbox"}]}})

    with pytest.raises(ValueError, match=r"main can't mount \['/opt/opensandbox'\]: the sandbox already mounts"):
        add_services(pod_spec, services, "IfNotPresent")


def test_the_agent_bundle_and_main_s_logs_mount_fit_together() -> None:
    # The bundle reuses the template's /installed-agent; main's own /logs then replaces the template's.
    pod_spec = template_pod_spec()
    bundle = SandboxAgentBundle(
        image="registry.example.com/agent@sha256:" + "a" * 64, installer="/install", entrypoint="bin/agent"
    )
    add_agent_bundle(pod_spec, bundle, "IfNotPresent")
    services = parse_compose_services(
        {"volumes": ["main-anon-0"], "main": {"volume_mounts": [{"name": "main-anon-0", "mount_path": "/logs"}]}}
    )

    add_services(pod_spec, services, "IfNotPresent")

    mounts = {mount["mountPath"]: mount for mount in pod_spec["containers"][0]["volumeMounts"]}
    assert mounts["/logs"]["name"] == "nemo-vol-main-anon-0"
    assert mounts["/installed-agent"] == {
        "name": "harbor-installed-agent",
        "mountPath": "/installed-agent",
        "readOnly": True,
    }


def test_sandbox_without_network_policy_has_no_egress_to_move() -> None:
    pod_spec = stock_pod_spec(egress=False)

    add_services(pod_spec, SERVICES, "IfNotPresent")

    assert [c["name"] for c in pod_spec["initContainers"]] == ["execd-installer", "db", "migrate", "cache"]


@pytest.mark.parametrize(
    ("pod_spec", "message"),
    [
        ({"containers": [{"name": "other"}]}, "first container is not 'sandbox'"),
        ({"containers": [{"name": "sandbox"}, {"name": "db"}]}, r"clash .* \['db'\]"),
    ],
)
def test_unexpected_pod_shape_is_rejected(pod_spec: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        add_services(pod_spec, SERVICES, "IfNotPresent")


def _status(name: str, *, ready: bool = False, restarts: int = 0, **state: Any) -> V1ContainerStatus:
    """A container status for ``name``; ``state`` is one ``V1ContainerState`` field (running, waiting, terminated)."""
    return V1ContainerStatus(
        name=name, image="i", image_id="", ready=ready, restart_count=restarts, state=V1ContainerState(**state)
    )


def _running(name: str, *, ready: bool = True, restarts: int = 0) -> V1ContainerStatus:
    """A running container, ready unless told otherwise."""
    return _status(name, ready=ready, restarts=restarts, running=V1ContainerStateRunning())


def _exited(name: str, code: int, *, restarts: int = 0) -> V1ContainerStatus:
    """A container that terminated with exit ``code``."""
    return _status(name, restarts=restarts, terminated=V1ContainerStateTerminated(exit_code=code, reason="Error"))


def _pod(*statuses: V1ContainerStatus) -> V1Pod:
    """A pod with these statuses, split the way Kubernetes reports them: regular containers vs init containers."""
    # sandbox and the after_main service are regular containers; every other service is an init container.
    main = {"sandbox", "worker"}
    return V1Pod(
        status=V1PodStatus(
            init_container_statuses=[s for s in statuses if s.name not in main],
            container_statuses=[s for s in statuses if s.name in main],
        )
    )


def _states(*statuses: V1ContainerStatus, services: ComposeServices = SERVICES) -> tuple[Any, list[str]]:
    """``service_states`` for a pod with these container statuses."""
    return service_states(_pod(*statuses), services)


def test_all_services_up() -> None:
    assert _states(_running("db"), _exited("migrate", 0), _running("cache"), _running("worker")) == (None, [])


def test_services_still_starting_are_not_ready() -> None:
    assert _states(_running("db", ready=False)) == (None, ["db", "migrate", "cache", "worker"])
    assert _states(_running("db"), _status("migrate", running=V1ContainerStateRunning())) == (
        None,
        ["migrate", "cache", "worker"],
    )


@pytest.mark.parametrize(
    ("statuses", "failure"),
    [
        ((_running("db"), _exited("migrate", 2)), ("migrate", "exited with code 2 (Error)")),
        (
            (_status("db", waiting=V1ContainerStateWaiting(reason="ImagePullBackOff", message="not found")),),
            ("db", "ImagePullBackOff: not found"),
        ),
        (
            (_running("db"), _exited("migrate", 0), _running("cache"), _exited("worker", 0)),
            ("worker", "exited with code 0 (Error)"),
        ),
        ((_running("db", restarts=2),), None),
    ],
)
def test_failures(statuses: tuple[V1ContainerStatus, ...], failure: tuple[str, str] | None) -> None:
    assert _states(*statuses)[0] == failure


@pytest.mark.parametrize(("restarts", "failed"), [(2, False), (3, True)])
def test_crash_looping_sidecar_fails_after_three_restarts(restarts: int, failed: bool) -> None:
    crashing = V1ContainerStatus(
        name="db",
        image="i",
        image_id="",
        ready=False,
        restart_count=restarts,
        state=V1ContainerState(waiting=V1ContainerStateWaiting(reason="CrashLoopBackOff")),
        last_state=V1ContainerState(terminated=V1ContainerStateTerminated(exit_code=1, reason="Error")),
    )

    assert _states(crashing)[0] == (("db", "exited with code 1 (Error)") if failed else None)


BUNDLE = SandboxAgentBundle(
    image="registry.example.com/bundles/claude@sha256:" + "a" * 64,
    installer="/opt/agent-bundle/copy-agent",
    entrypoint="bin/claude",
)


def _with_template_mount(pod_spec: dict[str, Any]) -> dict[str, Any]:
    """``pod_spec`` with the Harbor template's writable ``/installed-agent`` emptyDir on ``sandbox``."""
    pod_spec["volumes"].append({"name": "harbor-installed-agent", "emptyDir": {"sizeLimit": "2Gi"}})
    pod_spec["containers"][0]["volumeMounts"] = [{"name": "harbor-installed-agent", "mountPath": "/installed-agent"}]
    return pod_spec


def test_bundle_installs_after_egress_into_the_template_volume_mounted_read_only() -> None:
    pod_spec = _with_template_mount(stock_pod_spec())

    add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")

    assert [c["name"] for c in pod_spec["initContainers"]] == ["execd-installer", "egress", "agent-bundle"]
    bundle = pod_spec["initContainers"][-1]
    assert bundle["image"] == BUNDLE.image
    assert bundle["command"] == ["/opt/agent-bundle/copy-agent", "/installed-agent"]
    assert "env" not in bundle
    assert bundle["volumeMounts"] == [{"name": "harbor-installed-agent", "mountPath": "/installed-agent"}]
    assert bundle["securityContext"]["capabilities"]["drop"] == ["NET_ADMIN", "NET_RAW"]
    # A plain init container: main starts only once it exited 0.
    assert not {"restartPolicy", "startupProbe", "readinessProbe"} & bundle.keys()
    assert pod_spec["containers"][0]["volumeMounts"] == [
        {"name": "harbor-installed-agent", "mountPath": "/installed-agent", "readOnly": True}
    ]
    # The template's volume is reused, not duplicated.
    assert [v["name"] for v in pod_spec["volumes"]] == ["opensandbox-bin", "harbor-installed-agent"]


def test_bundle_brings_its_own_volume_without_the_template_mount() -> None:
    pod_spec = stock_pod_spec()

    add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")

    assert pod_spec["volumes"][-1] == {"name": "nemo-installed-agent", "emptyDir": {}}
    assert pod_spec["containers"][0]["volumeMounts"] == [
        {"name": "nemo-installed-agent", "mountPath": "/installed-agent", "readOnly": True}
    ]
    assert pod_spec["initContainers"][-1]["volumeMounts"][0]["name"] == "nemo-installed-agent"


def test_bundle_installs_before_the_services() -> None:
    pod_spec = stock_pod_spec()

    add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")
    add_services(pod_spec, SERVICES, "IfNotPresent")

    assert [c["name"] for c in pod_spec["initContainers"]] == [
        "execd-installer",
        "egress",
        "agent-bundle",
        "db",
        "migrate",
        "cache",
    ]


def test_bundle_without_network_policy_has_no_egress_to_move() -> None:
    pod_spec = stock_pod_spec(egress=False)

    add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")

    assert [c["name"] for c in pod_spec["initContainers"]] == ["execd-installer", "agent-bundle"]


def test_bundle_name_clash_is_rejected() -> None:
    pod_spec = stock_pod_spec()
    pod_spec["initContainers"].append({"name": "agent-bundle"})

    with pytest.raises(ValueError, match="already has a container named 'agent-bundle'"):
        add_agent_bundle(pod_spec, BUNDLE, "IfNotPresent")


@pytest.mark.parametrize(
    ("statuses", "state"),
    [
        ((), (None, False)),
        ((_status("agent-bundle", running=V1ContainerStateRunning()),), (None, False)),
        ((_exited("agent-bundle", 0),), (None, True)),
        ((_exited("agent-bundle", 3),), ("exited with code 3 (Error)", False)),
        (
            (_status("agent-bundle", waiting=V1ContainerStateWaiting(reason="ErrImagePull", message="denied")),),
            ("ErrImagePull: denied", False),
        ),
        ((_status("agent-bundle", waiting=V1ContainerStateWaiting(reason="PodInitializing")),), (None, False)),
        # CRI-O refuses a short image name it can't resolve; it never pulls, so waiting can't help.
        (
            (
                _status(
                    "agent-bundle", waiting=V1ContainerStateWaiting(reason="ImageInspectError", message="ambiguous")
                ),
            ),
            ("ImageInspectError: ambiguous", False),
        ),
    ],
)
def test_bundle_state(statuses: tuple[V1ContainerStatus, ...], state: tuple[str | None, bool]) -> None:
    assert agent_bundle_state(_pod(*statuses)) == state


def test_an_oom_kill_request_annotates_only_the_sandbox_container_for_the_nri_plugin() -> None:
    """Per container, so the egress sidecar and compose services keep Kubernetes' default."""
    metadata: dict[str, Any] = {"annotations": {"existing": "kept"}}

    add_process_oom_kill(metadata)

    assert metadata["annotations"] == {"existing": "kept", "memory.oom.group.memory-qos.nri.io/sandbox": "0"}


def test_audit_sidecar_receives_egress_denials_and_holds_the_only_key_mount() -> None:
    for services in (None, SERVICES):
        pod_spec = stock_pod_spec()
        if services is not None:
            add_services(pod_spec, services, "IfNotPresent")
        batchsandbox = {"metadata": {"name": "sb-1"}, "spec": {"template": {"spec": pod_spec}}}
        assert add_sandbox_audit(batchsandbox, "python:3.12-slim", "print()", "audit-key", "IfNotPresent")

        everything = [*pod_spec["initContainers"], *pod_spec["containers"]]
        egress = next(c for c in everything if c["name"] == "egress")
        audit = next(c for c in everything if c["name"] == "nemo-sandbox-audit")
        webhook = next(e["value"] for e in egress["env"] if e["name"] == "OPENSANDBOX_EGRESS_DENY_WEBHOOK")
        token = next(e["value"] for e in audit["env"] if e["name"] == "NEMO_SANDBOX_AUDIT_TOKEN")
        assert webhook == f"http://127.0.0.1:18099/deny/{token}"
        assert audit["command"][-1] == "print()" and audit["securityContext"]["runAsNonRoot"]
        # Only the audit container mounts the key or knows the token.
        assert [
            c["name"]
            for c in everything
            if c.get("volumeMounts") and any(m["name"] == "nemo-sandbox-audit" for m in c["volumeMounts"])
        ] == ["nemo-sandbox-audit"]
        assert token not in str(pod_spec["containers"][0])
        assert batchsandbox["spec"]["template"]["metadata"]["labels"]["nemo.nvidia.com/sandbox-audit"] == "enabled"
        if services is None:
            assert pod_spec["containers"][-1] is audit
        else:
            init = pod_spec["initContainers"]
            assert init[init.index(egress) + 1] is audit and audit["restartPolicy"] == "Always"

    no_egress = {"metadata": {"name": "sb-2"}, "spec": {"template": {"spec": stock_pod_spec(egress=False)}}}
    assert not add_sandbox_audit(no_egress, "python:3.12-slim", "print()", None, "IfNotPresent")
    assert "labels" not in no_egress["metadata"]
