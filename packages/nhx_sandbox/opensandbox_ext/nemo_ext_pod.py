# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adds a task's Compose services and agent bundle to the BatchSandbox pod the stock server built, and reads their state back.

The stock pod has the task container (``sandbox``), an ``egress`` container that enforces the
network policy, and an ``execd-installer`` init container. Kubernetes does all the ordering:

* ``egress`` moves to the front of the init containers, so its rules cover everything after it.
* The agent bundle becomes a plain init container that copies the agent into ``/installed-agent``.
* ``sidecar`` services become native sidecars (init containers with ``restartPolicy: Always``).
  Init containers start one at a time, and a sidecar's startup probe (its ``readiness`` command)
  holds the next one, and ``sandbox``, until it passes.
* ``run_once`` services become plain init containers, which must exit 0 before the next starts.
* ``after_main`` services become regular containers that start next to ``sandbox``.
* Host aliases resolve every service name, and ``main``, to 127.0.0.1.
* Each container's ``security`` narrows its ``securityContext``, and each ``tmpfs`` becomes a
  memory-backed ``emptyDir`` mounted only in that container.
* An OOM kill request annotates the pod so the NRI memory-qos plugin, where a node runs it, kills
  only the process in ``sandbox`` that ran out of memory.
* Where the server enables it, a ``nemo-sandbox-audit`` sidecar records what ``egress`` denied.

Pure functions over manifest dicts and kubernetes ``V1Pod`` objects; no API calls.
"""

from __future__ import annotations

import posixpath
import secrets
from pathlib import PurePosixPath
from typing import Any

from nhx_sandbox.harbor_opensandbox_services import (
    AGENT_BUNDLE_CONTAINER,
    INSTALLED_AGENT_DIR,
    ComposeServices,
    Main,
    Readiness,
    SandboxAgentBundle,
    Security,
    Service,
    Tmpfs,
    VolumeMount,
)

SANDBOX_CONTAINER = "sandbox"
EGRESS_CONTAINER = "egress"
# The env var the egress sidecar reads its policy API address from. OpenSandbox's server doesn't set it, so the
# sidecar falls back to :18080.
EGRESS_HTTP_ADDR_ENV = "OPENSANDBOX_EGRESS_HTTP_ADDR"
# The optional audit sidecar (add_sandbox_audit): its container, the label on its pods, where its signing key is
# mounted, the loopback port egress posts denials to, and the egress env it sets.
SANDBOX_AUDIT_CONTAINER = "nemo-sandbox-audit"
SANDBOX_AUDIT_LABEL = "nemo.nvidia.com/sandbox-audit"
SANDBOX_AUDIT_KEY_DIR = "/var/run/nemo-sandbox-audit"
SANDBOX_AUDIT_PORT = 18099
EGRESS_AUDIT_ENV = frozenset({"OPENSANDBOX_EGRESS_SANDBOX_ID", "OPENSANDBOX_EGRESS_DENY_WEBHOOK"})
# The volume the bundle is installed into when the template doesn't already mount /installed-agent.
INSTALLED_AGENT_VOLUME = "nemo-installed-agent"
# Folders the sandbox templates mount empty and writable for Harbor, so non-root images can write there. A task that
# mounts its own folder at one of them gets its own instead: both are empty writable folders.
REPLACEABLE_TEMPLATE_MOUNTS = frozenset({"/logs", "/solution"})

# The NRI memory-qos plugin's annotation for ``sandbox``'s ``memory.oom.group``:
# https://containers.github.io/nri-plugins/stable/docs/memory/memory-qos.html
NRI_OOM_GROUP_ANNOTATION = f"memory.oom.group.memory-qos.nri.io/{SANDBOX_CONTAINER}"

# Probes run every second, so failure thresholds are roughly seconds while checks answer quickly: a
# service gets ~10 minutes to become ready once it runs, egress 2 minutes.
STARTUP_PROBE_FAILURES = 600
EGRESS_STARTUP_PROBE_FAILURES = 120
READINESS_PROBE_FAILURES = 3
# How long one service check may run: Compose's default healthcheck timeout, which is what a check
# that doesn't set its own ``timeout`` gets under Harbor.
PROBE_TIMEOUT_SECONDS = 30

# Kubernetes restarts a crashing sidecar forever; after this many restarts it counts as failed.
CRASH_RESTARTS = 3
# Waiting reasons that never clear on their own.
FATAL_WAITING_REASONS = frozenset(
    {
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
        "ErrImageNeverPull",
        "CreateContainerConfigError",
        "ImageInspectError",
    }
)


def _probe(readiness: Readiness, failure_threshold: int) -> dict[str, Any]:
    """An exec probe that runs ``readiness`` every second and fails after ``failure_threshold`` misses in a row."""
    return {
        "exec": {"command": list(readiness.exec_)},
        "periodSeconds": 1,
        "timeoutSeconds": PROBE_TIMEOUT_SECONDS,
        "failureThreshold": failure_threshold,
    }


def _mounts(mounts: list[VolumeMount]) -> list[dict[str, Any]]:
    """Container ``volumeMounts`` for spec mounts; each spec volume is the pod volume ``nemo-vol-<name>``."""
    return [{"name": f"nemo-vol-{m.name}", "mountPath": m.mount_path, "readOnly": m.read_only} for m in mounts]


def _restrict(pod_spec: dict[str, Any], container: dict[str, Any], security: Security | None) -> None:
    """Narrow ``container``'s ``securityContext`` by ``security``, keeping what it already sets.

    Capabilities already dropped stay dropped, and any already added (``main``'s ``SYS_PTRACE``) stay added:
    Kubernetes drops first, then adds, as Docker does with ``cap_drop: [ALL]`` and ``cap_add``.

    A uid or gid the sandbox's template already sets, on the container or the whole pod, is the operator's, so a task
    can't replace it: ``ValueError`` if it asks for a different one. A container's own value would override the pod's.
    """
    if security is None:
        return
    context: dict[str, Any] = container.setdefault("securityContext", {})
    pod_context: dict[str, Any] = pod_spec.get("securityContext") or {}
    for key, value in (("runAsUser", security.run_as_user), ("runAsGroup", security.run_as_group)):
        if value is None:
            continue
        existing = context.get(key, pod_context.get(key))
        if existing is not None and existing != value:
            raise ValueError(
                f"{container['name']}: the sandbox runs as {key} {existing}; a task can't change it to {value}"
            )
        context[key] = value
    if security.read_only_root_filesystem:
        context["readOnlyRootFilesystem"] = True
    if security.no_new_privileges:
        context["allowPrivilegeEscalation"] = False
    if security.drop_capabilities:
        capabilities = context.setdefault("capabilities", {})
        capabilities["drop"] = sorted(set(capabilities.get("drop") or []) | set(security.drop_capabilities))


def _tmpfs_volume_name(container: str, index: int) -> str:
    """The pod volume for a container's ``index``-th tmpfs; ``Name`` and ``MAX_TMPFS_MOUNTS`` keep it within 63."""
    return f"nemo-t{index}-{container}"


def _add_tmpfs(pod_spec: dict[str, Any], container: dict[str, Any], tmpfs: list[Tmpfs]) -> None:
    """Mount each of ``tmpfs`` into ``container`` as its own memory-backed ``emptyDir``.

    Kubernetes creates an ``emptyDir`` with mode 0777, so Compose's usual ``mode=1777`` loses only its sticky bit.
    """
    for index, mount in enumerate(tmpfs):
        name = _tmpfs_volume_name(container["name"], index)
        empty_dir: dict[str, Any] = {"medium": "Memory"}
        if mount.size_limit is not None:
            empty_dir["sizeLimit"] = mount.size_limit
        pod_spec.setdefault("volumes", []).append({"name": name, "emptyDir": empty_dir})
        container.setdefault("volumeMounts", []).append({"name": name, "mountPath": mount.mount_path})


def service_container(svc: Service, image_pull_policy: str) -> dict[str, Any]:
    """The container manifest for one service.

    Its role decides where it goes and which probes it gets: a ``sidecar`` restarts with the pod
    and, with ``readiness``, gets a startup probe that holds the containers after it; ``run_once``
    gets no probes, since it's done when it exits 0; every role but ``run_once`` gets a readiness
    probe, so the pod's Ready condition and the services route both track it.
    """
    container: dict[str, Any] = {
        "name": svc.name,
        "image": svc.image,
        "imagePullPolicy": image_pull_policy,
        # Services share the pod network with egress; without these they could rewrite its rules.
        "securityContext": {"privileged": False, "capabilities": {"drop": ["NET_ADMIN", "NET_RAW"]}},
    }
    if svc.command is not None:
        container["command"] = list(svc.command)
    if svc.args is not None:
        container["args"] = list(svc.args)
    if svc.env:
        container["env"] = [{"name": k, "value": v} for k, v in svc.env.items()]
    if svc.ports:
        container["ports"] = [{"containerPort": p} for p in svc.ports]
    if svc.resources is not None:
        container["resources"] = svc.resources.model_dump(exclude_none=True)

    mounts = _mounts(svc.volume_mounts)
    if svc.shm_size is not None:
        mounts.append({"name": f"nemo-shm-{svc.name}", "mountPath": "/dev/shm"})
    if mounts:
        container["volumeMounts"] = mounts

    if svc.role == "sidecar":
        container["restartPolicy"] = "Always"
        if svc.readiness is not None:
            # Kubernetes holds the next init container on a sidecar's startup probe, not its readiness probe.
            container["startupProbe"] = _probe(svc.readiness, STARTUP_PROBE_FAILURES)
    if svc.role != "run_once" and svc.readiness is not None:
        container["readinessProbe"] = _probe(svc.readiness, READINESS_PROBE_FAILURES)
    return container


def _pod_containers(pod_spec: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The pod's ``(containers, initContainers)``; ``ValueError`` if the stock pod isn't shaped as expected.

    The ordering the callers rely on means nothing on a pod of another shape.
    """
    containers: list[dict[str, Any]] = pod_spec["containers"]
    init: list[dict[str, Any]] = pod_spec.setdefault("initContainers", [])

    if not containers or containers[0].get("name") != SANDBOX_CONTAINER:
        raise ValueError(f"unexpected BatchSandbox pod: the first container is not {SANDBOX_CONTAINER!r}")

    return containers, init


def _egress_first(containers: list[dict[str, Any]], init: list[dict[str, Any]]) -> None:
    """Make ``egress`` the next init container, as a sidecar gated on its own readiness probe.

    Every init container added after it then starts only once the egress rules are in place.
    A no-op when it already moved, and for a sandbox without a network policy, which has none.
    """
    egress = next((c for c in containers if c.get("name") == EGRESS_CONTAINER), None)
    if egress is None:
        return
    containers.remove(egress)
    egress["restartPolicy"] = "Always"
    if egress.get("readinessProbe"):
        egress["startupProbe"] = {**egress["readinessProbe"], "failureThreshold": EGRESS_STARTUP_PROBE_FAILURES}
    init.append(egress)


def add_agent_bundle(pod_spec: dict[str, Any], bundle: SandboxAgentBundle, image_pull_policy: str) -> None:
    """Add the init container that installs ``bundle`` into ``/installed-agent``; ``ValueError`` on an unexpected pod.

    It runs after ``egress``, so the installer gets the sandbox's egress rules, and before any
    Compose service, which ``add_services`` appends after it. ``main`` starts only once it
    exits 0, and mounts ``/installed-agent`` read-only, so the agent can't change its own
    installation. The template's ``/installed-agent`` volume is reused when it has one.
    """
    containers, init = _pod_containers(pod_spec)
    if AGENT_BUNDLE_CONTAINER in {c.get("name") for c in [*containers, *init]}:
        raise ValueError(f"the sandbox pod already has a container named {AGENT_BUNDLE_CONTAINER!r}")

    # The installer runs under the sandbox's egress rules, like everything else in the pod.
    _egress_first(containers, init)

    # main reads the agent from /installed-agent: reuse the template's volume there, or add an emptyDir.
    sandbox = containers[0]
    mounts: list[dict[str, Any]] = sandbox.setdefault("volumeMounts", [])
    installed_agent_mount: dict[str, Any] | None = next(
        (m for m in mounts if m.get("mountPath") == INSTALLED_AGENT_DIR), None
    )
    if installed_agent_mount is None:
        installed_agent_mount = {"name": INSTALLED_AGENT_VOLUME, "mountPath": INSTALLED_AGENT_DIR}
        mounts.append(installed_agent_mount)
        pod_spec.setdefault("volumes", []).append({"name": INSTALLED_AGENT_VOLUME, "emptyDir": {}})
    installed_agent_mount["readOnly"] = True

    # The installer gets the same volume writable, and copies the agent into it.
    bundle_container: dict[str, Any] = {
        "name": AGENT_BUNDLE_CONTAINER,
        "image": bundle.image,
        # The operator's policy, as for the task image and the services.
        "imagePullPolicy": image_pull_policy,
        "command": [bundle.installer, INSTALLED_AGENT_DIR],
        "volumeMounts": [{"name": installed_agent_mount["name"], "mountPath": INSTALLED_AGENT_DIR}],
        # It shares the pod network with egress; without these it could rewrite egress's rules.
        "securityContext": {"privileged": False, "capabilities": {"drop": ["NET_ADMIN", "NET_RAW"]}},
    }
    init.append(bundle_container)


def add_process_oom_kill(template_metadata: dict[str, Any]) -> None:
    """Ask the NRI memory-qos plugin to kill only the process in ``sandbox`` that runs out of memory, as Docker does.

    A node without the plugin ignores the annotation.
    """
    template_metadata.setdefault("annotations", {})[NRI_OOM_GROUP_ANNOTATION] = "0"


def add_sandbox_audit(
    batchsandbox: dict[str, Any], image: str, source: str, key_secret: str | None, image_pull_policy: str
) -> bool:
    """Add the audit sidecar that records ``egress``'s denials; False, changing nothing, for a pod without ``egress``.

    ``egress`` gets the sandbox's ID and a deny webhook whose path holds a fresh token that only the audit container
    also has, so ``sandbox`` can neither post fake denials nor read the token. The sidecar runs ``source``
    (sandbox_audit.py) and, with ``key_secret``, signs its records with the Secret's ``key``, mounted only in it.
    """
    template = batchsandbox["spec"]["template"]
    pod_spec = template["spec"]
    containers, init = _pod_containers(pod_spec)
    egress = next((c for c in [*containers, *init] if c.get("name") == EGRESS_CONTAINER), None)
    if egress is None:
        return False

    token = secrets.token_urlsafe(24)
    egress_env = {variable.get("name"): variable.get("value") for variable in egress.get("env") or []}
    egress_port = (egress_env.get(EGRESS_HTTP_ADDR_ENV) or ":18080").rsplit(":", 1)[-1]
    egress["env"] = [
        variable for variable in egress.get("env") or [] if variable.get("name") not in EGRESS_AUDIT_ENV
    ] + [
        {"name": "OPENSANDBOX_EGRESS_SANDBOX_ID", "value": batchsandbox["metadata"]["name"]},
        {"name": "OPENSANDBOX_EGRESS_DENY_WEBHOOK", "value": f"http://127.0.0.1:{SANDBOX_AUDIT_PORT}/deny/{token}"},
    ]
    audit: dict[str, Any] = {
        "name": SANDBOX_AUDIT_CONTAINER,
        "image": image,
        "imagePullPolicy": image_pull_policy,
        "command": ["python3", "-u", "-c", source],
        "env": [
            {"name": "NEMO_SANDBOX_AUDIT_SANDBOX_ID", "value": batchsandbox["metadata"]["name"]},
            {"name": "NEMO_SANDBOX_AUDIT_TOKEN", "value": token},
            {"name": "NEMO_SANDBOX_AUDIT_PORT", "value": str(SANDBOX_AUDIT_PORT)},
            {"name": "NEMO_SANDBOX_AUDIT_EGRESS_API", "value": f"http://127.0.0.1:{egress_port}"},
            {"name": "NEMO_SANDBOX_AUDIT_EGRESS_TOKEN", "value": egress_env.get("OPENSANDBOX_EGRESS_TOKEN") or ""},
        ],
        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
        "securityContext": {
            "runAsUser": 65534,
            "runAsNonRoot": True,
            "readOnlyRootFilesystem": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    if key_secret:
        pod_spec.setdefault("volumes", []).append(
            {
                "name": SANDBOX_AUDIT_CONTAINER,
                "secret": {"secretName": key_secret, "items": [{"key": "key", "path": "key"}]},
            }
        )
        audit["volumeMounts"] = [
            {"name": SANDBOX_AUDIT_CONTAINER, "mountPath": SANDBOX_AUDIT_KEY_DIR, "readOnly": True}
        ]

    if egress in init:
        # A native sidecar right after egress: later init containers start only once denials can be received.
        # ponytail: the probe only checks the port is open; a compose service on SANDBOX_AUDIT_PORT would pass it.
        audit["restartPolicy"] = "Always"
        audit["startupProbe"] = {
            "exec": {
                "command": [
                    "python3",
                    "-c",
                    f"import socket; socket.create_connection(('127.0.0.1', {SANDBOX_AUDIT_PORT}), 1)",
                ]
            },
            "periodSeconds": 1,
            "failureThreshold": EGRESS_STARTUP_PROBE_FAILURES,
        }
        init.insert(init.index(egress) + 1, audit)
    else:
        containers.append(audit)
    for metadata in (batchsandbox.setdefault("metadata", {}), template.setdefault("metadata", {})):
        metadata.setdefault("labels", {})[SANDBOX_AUDIT_LABEL] = "enabled"
    return True


def agent_bundle_state(pod: Any) -> tuple[str | None, bool]:
    """``(failure, installed)`` for the bundle's init container: why it can't finish, and whether it exited 0."""
    statuses = pod.status.init_container_statuses or []
    st = next((s for s in statuses if s.name == AGENT_BUNDLE_CONTAINER), None)
    # Kubernetes hasn't reached it yet.
    if st is None or st.state is None:
        return None, False

    waiting, term = st.state.waiting, st.state.terminated
    # An image that can't be pulled never clears on its own.
    if waiting is not None and waiting.reason in FATAL_WAITING_REASONS:
        return f"{waiting.reason}: {waiting.message or ''}".strip(), False
    # Still pulling or copying.
    if term is None:
        return None, False

    # A BatchSandbox pod never restarts its containers, so a non-zero exit is final.
    if term.exit_code != 0:
        return f"exited with code {term.exit_code} ({term.reason})", False
    return None, True


def move_egress_api(pod_spec: dict[str, Any], port: int) -> bool:
    """Move the egress sidecar's policy API to ``port``. Returns False if the pod has no egress sidecar.

    A sandbox without a network policy has no sidecar, so there's nothing to move. Otherwise the listen address, the
    container port and the health probes all have to change together: a probe left on 18080 would reach the compose
    service there instead, and the sidecar would never report ready.
    """
    # The sidecar starts out as a regular container, and _egress_first may already have made it an init container.
    all_containers = [*pod_spec["containers"], *pod_spec.get("initContainers", [])]
    egress = next((container for container in all_containers if container.get("name") == EGRESS_CONTAINER), None)
    if egress is None:
        return False

    # Tell the sidecar where to listen.
    env = [variable for variable in egress.get("env") or [] if variable.get("name") != EGRESS_HTTP_ADDR_ENV]
    env.append({"name": EGRESS_HTTP_ADDR_ENV, "value": f":{port}"})
    egress["env"] = env

    # Point the declared port and every HTTP probe at the new port.
    for container_port in egress.get("ports") or []:
        container_port["containerPort"] = port
    for probe_name in ("readinessProbe", "startupProbe", "livenessProbe"):
        http_get = (egress.get(probe_name) or {}).get("httpGet")
        if http_get is not None:
            http_get["port"] = port

    return True


def _make_room_for_main_mounts(sandbox_container: dict[str, Any], main: Main) -> None:
    """Remove the template's mounts that ``main``'s own volumes and tmpfs replace; ``ValueError`` where they can't.

    Kubernetes rejects a container with two mounts at one path, and the sandbox templates already mount ``/logs``,
    ``/solution`` and ``/installed-agent``. A task's own mount at ``/logs`` or ``/solution`` replaces the template's.
    One at or inside ``/installed-agent`` is refused, since the agent is installed there and must stay read-only, as
    is one at any other path the sandbox already mounts, which OpenSandbox itself may need.
    """
    # Where the task mounts its own folders in main. The spec already cleans these paths, so `/logs/` reads `/logs`.
    task_mount_paths = {mount.mount_path for mount in [*main.volume_mounts, *main.tmpfs]}

    # Nothing may be mounted over the agent's install, or inside it: a writable folder there would let the agent's
    # files be replaced.
    paths_in_agent_install = sorted(
        path for path in task_mount_paths if PurePosixPath(path).is_relative_to(INSTALLED_AGENT_DIR)
    )
    if paths_in_agent_install:
        raise ValueError(f"main can't mount {paths_in_agent_install}: the agent is installed in {INSTALLED_AGENT_DIR}")

    sandbox_mounts = sandbox_container.get("volumeMounts") or []
    # Paths the task and the sandbox both mount; Kubernetes would reject the pod with both.
    doubly_mounted_paths = task_mount_paths & {posixpath.normpath(mount["mountPath"]) for mount in sandbox_mounts}

    # Only the template's empty Harbor folders can give way to the task's. Anything else the sandbox mounts may be
    # something OpenSandbox needs, so it's never replaced.
    unreplaceable_paths = sorted(doubly_mounted_paths - REPLACEABLE_TEMPLATE_MOUNTS)
    if unreplaceable_paths:
        raise ValueError(f"main can't mount {unreplaceable_paths}: the sandbox already mounts something there")

    # Drop the sandbox's mount at each such path; add_services then adds the task's own in its place.
    if doubly_mounted_paths:
        sandbox_container["volumeMounts"] = [
            mount for mount in sandbox_mounts if posixpath.normpath(mount["mountPath"]) not in doubly_mounted_paths
        ]


def add_services(pod_spec: dict[str, Any], services: ComposeServices, image_pull_policy: str) -> None:
    """Add ``services`` to the BatchSandbox pod spec in place; ``ValueError`` if the pod isn't shaped as expected.

    Init containers start in list order, after the stock ones (``execd-installer``), so the final
    order is: stock init containers, ``egress``, the agent bundle if any, then the services in
    spec order. ``after_main`` services join ``sandbox`` as regular containers.
    """
    containers, init = _pod_containers(pod_spec)
    # Service names the pod's own containers already use.
    conflicting_names = set(services.names()).intersection(c.get("name") for c in [*containers, *init])
    if conflicting_names:
        raise ValueError(f"service names clash with sandbox pod containers: {sorted(conflicting_names)}")

    # egress becomes the first sidecar, so no service starts before its rules are in place.
    _egress_first(containers, init)

    # Services in spec order: init containers start one at a time, which gives depends_on order.
    for svc in services.services:
        container = service_container(svc, image_pull_policy)
        _restrict(pod_spec, container, svc.security)
        _add_tmpfs(pod_spec, container, svc.tmpfs)
        (containers if svc.role == "after_main" else init).append(container)

    # Shared volumes and per-service /dev/shm are emptyDirs, so they live and die with the pod.
    volumes = pod_spec.setdefault("volumes", [])
    volumes.extend({"name": f"nemo-vol-{v}", "emptyDir": {}} for v in services.volumes)
    volumes.extend(
        {"name": f"nemo-shm-{s.name}", "emptyDir": {"medium": "Memory", "sizeLimit": s.shm_size}}
        for s in services.services
        if s.shm_size is not None
    )

    # main is the stock sandbox container; it only gains mounts, the one allowed capability, its working directory and
    # the restrictions the compose file puts on it.
    sandbox = containers[0]

    # Ensure the main container can mount its own volumes and tmpfs
    _make_room_for_main_mounts(sandbox, services.main)

    if services.main.working_dir is not None:
        # The stock server sets none, so the image's WORKDIR applied; Compose's `working_dir` replaces it.
        sandbox["workingDir"] = services.main.working_dir
    if services.main.volume_mounts:
        sandbox.setdefault("volumeMounts", []).extend(_mounts(services.main.volume_mounts))
    if services.main.add_capabilities:
        caps = sandbox.setdefault("securityContext", {}).setdefault("capabilities", {})
        caps["add"] = sorted(set(caps.get("add") or []) | set(services.main.add_capabilities))

    # Apply security context to the main container
    _restrict(pod_spec, sandbox, services.main.security)
    # Mount tmpfs to the main container
    _add_tmpfs(pod_spec, sandbox, services.main.tmpfs)

    # Every container shares the pod network, so each Compose name is 127.0.0.1.
    pod_spec.setdefault("hostAliases", []).append({"ip": "127.0.0.1", "hostnames": [*services.names(), "main"]})


def service_states(pod: Any, services: ComposeServices) -> tuple[tuple[str, str] | None, list[str]]:
    """``(failure, not_ready)`` for the pod's services.

    ``failure`` is ``(service, why)`` for the first service, in start order, that can't come up
    anymore; None while they all still may. ``not_ready`` lists the services that aren't up yet:
    a ``run_once`` service until it exited 0, any other until Kubernetes reports it ready.
    """
    # Init containers and regular containers report separately; services can be either.
    status = pod.status
    statuses = {s.name: s for s in [*(status.init_container_statuses or []), *(status.container_statuses or [])]}
    failure: tuple[str, str] | None = None
    not_ready = []
    for svc in services.services:
        # A container Kubernetes hasn't reached yet has no status at all.
        st = statuses.get(svc.name)
        state = st.state if st is not None else None
        term = state.terminated if state is not None else None

        # Readiness: run_once is done when it exited 0; the rest when Kubernetes says ready.
        if svc.role == "run_once":
            if term is None or term.exit_code != 0:
                not_ready.append(svc.name)
        elif st is None or not st.ready:
            not_ready.append(svc.name)

        # Failure: only the first one, in start order, is reported, since it holds up the rest.
        if st is None or failure is not None:
            continue
        waiting = state.waiting if state is not None else None
        # A restarting sidecar is running or waiting again; its exit is in last_state.
        last = term or (st.last_state.terminated if st.last_state is not None else None)
        if waiting is not None and waiting.reason in FATAL_WAITING_REASONS:
            failure = (svc.name, f"{waiting.reason}: {waiting.message or ''}".strip())
        elif last is not None and (
            # A run_once that exited non-zero has failed; the task's setup step didn't complete.
            (svc.role == "run_once" and last.exit_code != 0)
            # A BatchSandbox pod never restarts regular containers, so any exit is final.
            or svc.role == "after_main"
            or (svc.role == "sidecar" and (st.restart_count or 0) >= CRASH_RESTARTS)
        ):
            failure = (svc.name, f"exited with code {last.exit_code} ({last.reason})")
    return failure, not_ready
