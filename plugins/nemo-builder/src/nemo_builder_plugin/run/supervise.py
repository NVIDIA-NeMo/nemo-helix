# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build supervise``: the build step. It runs the sandbox pods that build with kaniko.

It mounts no volume itself, so it learns each image's result from its sandbox's log.
"""

from __future__ import annotations

import hashlib
import logging
import shlex
from pathlib import Path, PurePosixPath
from time import monotonic, sleep

from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException
from kubernetes.watch import Watch
from nemo_builder_plugin.run.utils import job_identity, read_step_config
from nemo_builder_plugin.steps import (
    SandboxCache,
    SandboxGroup,
    SandboxImage,
    SandboxSpec,
    SuperviseStepConfig,
    WorkLayout,
)
from nemo_helix_plugin.jobs.constants import job_storage_subpath
from nemo_helix_plugin.log_utils import sanitize_for_log
from urllib3.exceptions import HTTPError

logger = logging.getLogger(__name__)

#: The root of the job's `WorkLayout` in the sandbox. A `RUN` that writes here writes to the work
#: volume, so it is a name no Dockerfile would plausibly use.
SANDBOX_ROOT = PurePosixPath("/nhx-work")

#: All kaniko needs of the container runtime's default capabilities.
KANIKO_CAPABILITIES = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"]

RESULT_MARKER = "NHX_IMAGE_RESULT"

#: Where the workspace's base-image cache is in the sandbox.
CACHE_BASES = PurePosixPath("/nhx-cache/bases")
#: The container that runs the Dockerfiles, whose log holds each image's result.
BUILD_CONTAINER = "build"
#: Where the warmer reads the group's mounts: paths of Builder's own, as a mount at a path of the spec's choosing
#: could replace a program the warmer runs.
WARM_MOUNTS = PurePosixPath("/nhx-warm")
#: Where the warmer's shell finds the programs it runs, by path rather than by name for the same reason.
BUSYBOX = PurePosixPath("/busybox")
#: How long the warmer may spend on all the group's base images before the builds go on without the rest.
_WARM_BUDGET_SECONDS = 10 * 60
#: kaniko's own TTL for a cached base image, past which it pulls the image in every build rather than read it.
#: Long enough never to pass: the pruner alone expires base images.
_NO_EXPIRY = "876000h"

KANIKO_EXECUTOR = "/kaniko/executor"
KANIKO_WARMER = "/kaniko/warmer"

_POD_TIMEOUT_SECONDS = 60 * 60

#: Enforced by the kubelet, so a sandbox ends even if this step is killed before it can delete it.
_POD_DEADLINE_SECONDS = _POD_TIMEOUT_SECONDS + 5 * 60
#: How long a pruner counts another sandbox as reading the cache: past its deadline, with room for the nodes' clocks
#: to disagree.
_READER_SECONDS = _POD_DEADLINE_SECONDS + 15 * 60
# How long to wait before watching a sandbox again after a watch ends without its result.
_REWATCH_DELAY_SECONDS = 5
# How long each watch lasts before the server closes it and it's opened again.
_WATCH_WINDOW_SECONDS = 5 * 60
# How much longer than the server's own watch timeout the client waits on a silent connection.
_WATCH_READ_SLACK_SECONDS = 30

#: (status, text in the body) of the create errors a sandbox retries.
_RETRYABLE_ERRORS = ((403, "exceeded quota"), (429, ""))
_RETRY_ATTEMPTS = 60
_RETRY_DEADLINE_SECONDS = 60 * 60
_RETRY_MAX_DELAY_SECONDS = 60.0
#: The client sets no timeout of its own, so a stalled create would outlast the retry deadline.
_CREATE_TIMEOUT_SECONDS = 60.0

#: This step's namespace, which Kubernetes mounts beside the ServiceAccount token.
_NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")

#: Files kind's createContainer hook copies to the root of every container, to bind-mount them over /sys's DMI files.
#: They aren't mount points at the root, so kaniko's ignore list misses them: `--cleanup` fails deleting them
#: (`unlinkat //product_uuid: device or resource busy`), and a snapshot would put the node's in the image.
#: The script ignores only those the sandbox starts with: an ignored path is also kept out of every layer, so on any
#: other runtime it would drop a file a `RUN` writes there. On kind, such a file is still dropped.
_RUNTIME_ROOT_FILES = ("/product_uuid", "/product_name")


def _cache_args() -> list[str]:
    """kaniko's flags to read base images from the cache, and to cache no layer.

    kaniko reads ``--cache-dir`` only with ``--cache=true``, which on its own would cache layers too: a ``RUN`` runs
    beside kaniko, so a Dockerfile could plant a layer under another step's key (see the README's base-image cache).
    """
    return [
        "--cache=true",
        "--cache-run-layers=false",
        "--cache-copy-layers=false",
        f"--cache-ttl={_NO_EXPIRY}",
        f"--cache-dir={CACHE_BASES}",
    ]


def _build_script(group: SandboxGroup, sandbox: SandboxSpec) -> str:
    """The shell the sandbox runs: one kaniko invocation per image, in turn, with ``--cleanup`` between them.

    No ``set -e``, so one failure doesn't stop the rest; each marker line's ``$?`` must be kaniko's status.
    """
    view = WorkLayout(SANDBOX_ROOT)
    # Before the first build: kaniko builds in this container's own root, so after it a file there may be one of its
    # `RUN`s'. Unquoted where it's used, to split into one flag a path; the paths hold no space or glob.
    lines = [
        "set -u",
        "runtime_ignores=",
        f"for path in {' '.join(shlex.quote(path) for path in _RUNTIME_ROOT_FILES)}; do",
        '  if [ -e "$path" ]; then runtime_ignores="$runtime_ignores --ignore-path=$path"; fi',
        "done",
    ]
    for image in group.images:
        layout = view.output(image.image)
        # Empty the output first, or a failed build would leave an earlier attempt's layout for
        # `push` to publish. It is a mount point, so only its contents can go.
        quoted = shlex.quote(str(layout))
        lines.append(f"rm -rf {quoted}/* {quoted}/.[!.]* {quoted}/..?*")
        args = [
            KANIKO_EXECUTOR,
            f"--context=dir://{view.context(group.source)}",
            f"--dockerfile={image.dockerfile}",
            f"--custom-platform={image.platform}",
            "--no-push",
            "--no-push-cache",
            *(_cache_args() if sandbox.cache else []),
            f"--oci-layout-path={layout}",
            # Not `--reproducible`, even with the fork's preserve-base-layers flag: it took more than 16Gi on a 2.4 GiB
            # base that builds in about 1.3Gi without it. So a rebuild's new layers can differ in their timestamps.
            # Not the google, ECR, ACR and GitLab lookups compiled into the executor: the sandbox holds no credential.
            "--credential-helpers=",
            "--cleanup",
            "--verbosity=info",
        ]
        lines.append(" ".join(shlex.quote(a) for a in args) + " $runtime_ignores")
        # On a line of its own: kaniko passes a `RUN`'s output through as is, so it may not end in a newline.
        lines.append(f"printf '\\n%s %s %s\\n' {RESULT_MARKER} {shlex.quote(image.image)} \"$?\"")
    return "\n".join(lines)


def _warm_dockerfile(group: SandboxGroup, image: SandboxImage) -> PurePosixPath | None:
    """Where the warmer reads ``image``'s Dockerfile, which the build reads in its context or one of its mounts."""
    dockerfile = PurePosixPath(image.dockerfile)
    if not dockerfile.is_absolute():
        return WorkLayout(SANDBOX_ROOT).context(group.source) / dockerfile
    for index, mount in enumerate(group.mounts):
        if dockerfile.is_relative_to(mount.target):
            return WARM_MOUNTS / str(index) / dockerfile.relative_to(mount.target)
    return None


def _warm_script(group: SandboxGroup) -> str:
    """The shell the warmer runs: each Dockerfile's base images into the cache, before any Dockerfile runs.

    A base it can't fetch in time is left for kaniko to pull, so it never fails the sandbox.
    """
    lines = ["set -u", f"end=$(( $({BUSYBOX}/date +%s) + {_WARM_BUDGET_SECONDS} ))"]
    for image in group.images:
        skipped = shlex.quote(f"{image.image}: base images not cached")
        dockerfile = _warm_dockerfile(group, image)
        if dockerfile is None:
            lines.append(f"echo {skipped}")
            continue
        args = [
            KANIKO_WARMER,
            f"--cache-dir={CACHE_BASES}",
            f"--dockerfile={dockerfile}",
            f"--customPlatform={image.platform}",
            "--verbosity=info",
        ]
        lines += [
            f"left=$(( end - $({BUSYBOX}/date +%s) ))",
            'if [ "$left" -gt 0 ]; then',
            f'  {BUSYBOX}/timeout "$left" ' + " ".join(shlex.quote(a) for a in args) + f" || echo {skipped}",
            "else",
            f"  echo {skipped}': no time left to warm them'",
            "fi",
        ]
    lines.append("exit 0")
    return "\n".join(lines)


def _prune_command(cache: SandboxCache) -> list[str]:
    return [
        "nhx-build",
        "cache-prune",
        f"--bases={CACHE_BASES}",
        f"--ttl-hours={cache.ttl_hours}",
        f"--reader-seconds={_READER_SECONDS}",
    ]


def _context_mounts(group: SandboxGroup, volume: WorkLayout) -> list[k8s.V1VolumeMount]:
    view = WorkLayout(SANDBOX_ROOT)
    return [
        k8s.V1VolumeMount(
            name="work",
            sub_path=str(volume.context(group.source)),
            mount_path=str(view.context(group.source)),
            read_only=True,
        ),
        *(
            k8s.V1VolumeMount(
                name="work", sub_path=str(volume.context(mount.source)), mount_path=mount.target, read_only=True
            )
            for mount in group.mounts
        ),
    ]


def _warm_mounts(group: SandboxGroup, volume: WorkLayout) -> list[k8s.V1VolumeMount]:
    """The group's context where the build sees it, and its mounts under `WARM_MOUNTS`, all read-only."""
    context, *mounts = _context_mounts(group, volume)
    for index, mount in enumerate(mounts):
        mount.mount_path = str(WARM_MOUNTS / str(index))
    return [context, *mounts]


def _bases_mount(cache: SandboxCache, *, read_only: bool) -> k8s.V1VolumeMount:
    return k8s.V1VolumeMount(name="work", sub_path=cache.bases, mount_path=str(CACHE_BASES), read_only=read_only)


def _init_containers(
    group: SandboxGroup, sandbox: SandboxSpec, cache: SandboxCache, job_sub_path: str
) -> list[k8s.V1Container]:
    """Before any Dockerfile runs: evict expired base images, then fetch this sandbox's into the cache.

    These two are the cache's only writers, and run no caller code. Each exits 0 whatever happens to it.
    """
    resources = k8s.V1ResourceRequirements(requests=_resources(sandbox), limits=_resources(sandbox))
    return [
        k8s.V1Container(
            name="cache-prune",
            image=cache.pruner_image,
            command=_prune_command(cache),
            # Root, as the warmer is, owns the cache.
            security_context=_security_context([]),
            volume_mounts=[_bases_mount(cache, read_only=False)],
            resources=resources,
        ),
        k8s.V1Container(
            name="cache-warm",
            image=sandbox.image,
            command=["/busybox/sh", "-c", _warm_script(group)],
            security_context=_security_context(KANIKO_CAPABILITIES),
            volume_mounts=[
                *_warm_mounts(group, WorkLayout(PurePosixPath(job_sub_path))),
                _bases_mount(cache, read_only=False),
            ],
            resources=resources,
        ),
    ]


def _security_context(capabilities: list[str]) -> k8s.V1SecurityContext:
    return k8s.V1SecurityContext(
        # kaniko needs root to unpack layers whose files belong to many uids.
        run_as_user=0,
        allow_privilege_escalation=False,
        # Not `Unconfined`, which the namespace's `baseline` standard refuses.
        seccomp_profile=k8s.V1SeccompProfile(type="RuntimeDefault"),
        capabilities=k8s.V1Capabilities(drop=["ALL"], add=capabilities),
    )


def _volume_mounts(group: SandboxGroup, job_sub_path: str) -> list[k8s.V1VolumeMount]:
    """The group's own context and mounts, read-only, and an output directory for each of its images.

    kaniko leaves every mount point out of its snapshots, so a mount's files reach a ``RUN`` but never the image.

    Never the whole output directory, where a later group's ``RUN`` could rewrite an earlier group's layout.
    """
    volume, view = WorkLayout(PurePosixPath(job_sub_path)), WorkLayout(SANDBOX_ROOT)
    return [
        *_context_mounts(group, volume),
        *(
            k8s.V1VolumeMount(
                name="work", sub_path=str(volume.output(image.image)), mount_path=str(view.output(image.image))
            )
            for image in group.images
        ),
    ]


def sandbox_pod_name(workspace: str, job_id: str, index: int) -> str:
    """A legal pod name, unique across workspaces: job names are unique only within one."""
    suffix = hashlib.sha256(f"{workspace}/{job_id}".encode()).hexdigest()[:10]
    return f"nhx-sbx-{job_id[:36].rstrip('-')}-{suffix}-g{index}"


def _resources(sandbox: SandboxSpec) -> dict[str, str]:
    """The sandbox's requests, which are also its limits."""
    resources = {"cpu": sandbox.cpu, "memory": sandbox.memory}
    if sandbox.ephemeral_storage:
        resources["ephemeral-storage"] = sandbox.ephemeral_storage
    return resources


def _pod_manifest(
    *,
    name: str,
    namespace: str,
    group: SandboxGroup,
    sandbox: SandboxSpec,
    pvc: str,
    job_sub_path: str,
) -> k8s.V1Pod:
    """The sandbox pod. It runs caller code, so it gets no ServiceAccount token, no secret, and no credential in its env."""
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(
            name=name,
            namespace=namespace,
            # What a NetworkPolicy selects the sandbox on.
            labels={"nhx.nvidia.com/sandbox": "true", "app.kubernetes.io/managed-by": "nemo-builder"},
        ),
        spec=k8s.V1PodSpec(
            restart_policy="Never",
            active_deadline_seconds=_POD_DEADLINE_SECONDS,
            automount_service_account_token=False,
            # Otherwise the kubelet injects env vars naming every Service in the namespace.
            enable_service_links=False,
            node_selector=sandbox.node_selector or None,
            image_pull_secrets=[k8s.V1LocalObjectReference(name=name) for name in sandbox.image_pull_secrets] or None,
            # Public resolvers, not cluster DNS, so a NetworkPolicy can block every cluster address.
            dns_policy="None",
            dns_config=k8s.V1PodDNSConfig(nameservers=list(sandbox.dns_nameservers)),
            init_containers=_init_containers(group, sandbox, sandbox.cache, job_sub_path) if sandbox.cache else None,
            containers=[
                k8s.V1Container(
                    name=BUILD_CONTAINER,
                    image=sandbox.image,
                    command=["/busybox/sh", "-c", _build_script(group, sandbox)],
                    security_context=_security_context(KANIKO_CAPABILITIES),
                    volume_mounts=[
                        *_volume_mounts(group, job_sub_path),
                        *([_bases_mount(sandbox.cache, read_only=True)] if sandbox.cache else []),
                    ],
                    # Bounded, so one Dockerfile can't take the node, and requested in full, so the node has room for it.
                    resources=k8s.V1ResourceRequirements(requests=_resources(sandbox), limits=_resources(sandbox)),
                )
            ],
            volumes=[
                k8s.V1Volume(
                    name="work",
                    persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name=pvc),
                )
            ],
        ),
    )


def _await_pod(api: k8s.CoreV1Api, *, name: str, namespace: str) -> str:
    """The sandbox's final phase, or ``Unknown`` once the deadline passes.

    The API server closes watches early as a matter of course, so a watch that ends, or fails, is opened
    again. Each new watch starts by listing the pod, so a sandbox that ended in between is still seen.
    """
    deadline = monotonic() + _POD_TIMEOUT_SECONDS
    while (remaining := deadline - monotonic()) > 0:
        watcher = Watch()
        try:
            for event in watcher.stream(
                api.list_namespaced_pod,
                namespace=namespace,
                field_selector=f"metadata.name={name}",
                # Short, so the read timeout below notices a dead connection within minutes: a live watch on a
                # running pod sends nothing either, and the server closes it at `timeout_seconds`.
                timeout_seconds=(window := max(min(int(remaining), _WATCH_WINDOW_SECONDS), 1)),
                _request_timeout=(
                    min(_CREATE_TIMEOUT_SECONDS, max(remaining, 1.0)),
                    window + _WATCH_READ_SLACK_SECONDS,
                ),
            ):
                phase = event["object"].status.phase
                logger.info("sandbox %s: %s", sanitize_for_log(name), sanitize_for_log(phase))
                if phase in ("Succeeded", "Failed"):
                    return phase + _terminations(event["object"])
                if monotonic() > deadline:
                    break
        except ApiException as exc:
            if not _retryable(exc):
                raise
            logger.warning("watch on sandbox %s failed (%s); watching again", sanitize_for_log(name), exc)
        except HTTPError as exc:
            logger.warning("watch on sandbox %s failed (%s); watching again", sanitize_for_log(name), exc)
        finally:
            watcher.stop()
        # Not straight back: a watch that keeps closing at once would otherwise spin.
        sleep(min(_REWATCH_DELAY_SECONDS, max(deadline - monotonic(), 0)))
    return "Unknown"


def _retryable(exc: ApiException) -> bool:
    """Whether a watch the API server refused may succeed if opened again: an expired version, throttling, or the
    server's own error. Anything else, such as a watch RBAC denies, would fail the same way for the whole hour."""
    return exc.status in (410, 429) or (exc.status or 0) >= 500


def _terminations(pod: k8s.V1Pod) -> str:
    """How each ended container ended, such as ``: sandbox OOMKilled (exit 137)``; read here because the sandbox
    is deleted as soon as it ends."""
    status = pod.status or k8s.V1PodStatus()
    # An init container that ended badly, first: it is why the build never ran. One that ended well says nothing.
    statuses = [
        *(
            s
            for s in status.init_container_statuses or []
            if s.state and s.state.terminated and s.state.terminated.exit_code
        ),
        *(status.container_statuses or []),
    ]
    ended = [
        f"{s.name} {s.state.terminated.reason} (exit {s.state.terminated.exit_code})"
        for s in statuses
        if s.state and s.state.terminated
    ]
    return f": {', '.join(ended)}" if ended else ""


def _read_pod_log(api: k8s.CoreV1Api, *, name: str, namespace: str, container: str = BUILD_CONTAINER) -> str:
    """A container's log, decoded here: with ``_preload_content`` on, the client can return the repr of its bytes.

    Named, since a sandbox with init containers has more than one.
    """
    response = api.read_namespaced_pod_log(name=name, namespace=namespace, container=container, _preload_content=False)
    return response.data.decode("utf-8", errors="replace")


def _log_init_containers(api: k8s.CoreV1Api, *, name: str, manifest: k8s.V1Pod, namespace: str) -> None:
    """Log what the cache's init containers did. Theirs is no image's result, so a log that can't be read is skipped."""
    for container in manifest.spec.init_containers or []:
        try:
            log = _read_pod_log(api, name=name, namespace=namespace, container=container.name)
        except Exception as exc:
            logger.warning("sandbox %s: no log from %s (%s)", sanitize_for_log(name), container.name, exc)
            continue
        logger.info("sandbox %s %s log:", sanitize_for_log(name), container.name)
        for line in log.splitlines():
            logger.info("  %s", sanitize_for_log(line))


def _delete_pod(api: k8s.CoreV1Api, *, name: str, namespace: str) -> None:
    """Delete a sandbox, logging rather than raising if that fails: an error here would replace the one being
    handled, or cost the images a sandbox has already built."""
    try:
        api.delete_namespaced_pod(name=name, namespace=namespace, grace_period_seconds=0)
    except Exception:
        logger.warning("sandbox %s could not be deleted", sanitize_for_log(name), exc_info=True)


def _create_pod(api: k8s.CoreV1Api, *, name: str, manifest: k8s.V1Pod, namespace: str) -> None:
    """Create a sandbox, retrying `_RETRYABLE_ERRORS` with backoff until the attempts or the deadline run out.

    ponytail: a waiting step keeps its pod's share of the quota; capping concurrent builds removes that.
    """
    deadline = monotonic() + _RETRY_DEADLINE_SECONDS
    for attempt in range(1, _RETRY_ATTEMPTS + 1):
        timeout = min(_CREATE_TIMEOUT_SECONDS, max(deadline - monotonic(), 1.0))
        try:
            # A (connect, read) tuple: kubernetes 29.x ignores a float timeout.
            api.create_namespaced_pod(namespace=namespace, body=manifest, _request_timeout=(timeout, timeout))
            return
        except ApiException as exc:
            remaining = deadline - monotonic()
            retryable = any(exc.status == status and text in str(exc.body) for status, text in _RETRYABLE_ERRORS)
            if not retryable or attempt == _RETRY_ATTEMPTS or remaining <= 0:
                raise
            delay = min(5.0 * 2 ** (attempt - 1), _RETRY_MAX_DELAY_SECONDS, remaining)
            logger.warning(
                "sandbox %s: %s; retrying in %.0fs", sanitize_for_log(name), sanitize_for_log(exc.reason), delay
            )
        sleep(delay)


def _run_sandbox(api: k8s.CoreV1Api, *, name: str, manifest: k8s.V1Pod, namespace: str) -> tuple[str, str]:
    """Run one sandbox to its end, deleting it whatever happens. Returns its phase and its log."""
    _create_pod(api, name=name, manifest=manifest, namespace=namespace)
    try:
        phase = _await_pod(api, name=name, namespace=namespace)
        _log_init_containers(api, name=name, manifest=manifest, namespace=namespace)
        return phase, _read_pod_log(api, name=name, namespace=namespace)
    finally:
        _delete_pod(api, name=name, namespace=namespace)


def _build_group(api: k8s.CoreV1Api, *, name: str, manifest: k8s.V1Pod, group: SandboxGroup, namespace: str) -> int:
    """Build one group in its own sandbox, and return how many of its images failed.

    Never raises: a sandbox that can't be created, watched or read fails its own images, not the images other
    sandboxes have built.
    """
    logger.info("creating sandbox %s for %d image(s)", sanitize_for_log(name), len(group.images))
    try:
        phase, log = _run_sandbox(api, name=name, manifest=manifest, namespace=namespace)
    except Exception:
        logger.exception("sandbox %s failed; none of its %d image(s) built", sanitize_for_log(name), len(group.images))
        return len(group.images)

    # Line by line: sanitizing the whole log at once would run it into one line.
    logger.info("sandbox %s log:", sanitize_for_log(name))
    for line in log.splitlines():
        logger.info("  %s", sanitize_for_log(line))
    results = _results_from_log(log)

    failures = 0
    for image in group.images:
        code = results.get(image.image)
        if code is None:
            logger.error(
                "image %s: no result recorded (sandbox phase %s)",
                sanitize_for_log(image.image),
                sanitize_for_log(phase),
            )
            failures += 1
        elif code != 0:
            logger.error("image %s: kaniko exited %d", sanitize_for_log(image.image), code)
            failures += 1
        else:
            logger.info("image %s: built", sanitize_for_log(image.image))
    return failures


def _results_from_log(log: str | bytes) -> dict[str, int]:
    """Each image's kaniko exit code, from the marker lines in the sandbox's log."""
    if isinstance(log, bytes):
        log = log.decode("utf-8", errors="replace")

    results: dict[str, int] = {}
    for line in log.splitlines():
        if not line.startswith(RESULT_MARKER):
            continue
        parts = line.split()
        # ASCII only: `str.isdigit` also accepts digits such as "²", which `int` refuses.
        if len(parts) == 3 and parts[2].isascii() and parts[2].isdigit():
            results[parts[1]] = int(parts[2])
    return results


def _exit_code(*, failures: int, total: int) -> int:
    """Non-zero only if no image built, since Jobs runs ``push`` only after this step succeeds.

    A partial failure still fails the job: ``push`` counts each missing layout as a failure.
    """
    if total and failures >= total:
        return 1
    return 0


def main() -> int:
    config = SuperviseStepConfig.model_validate(read_step_config())
    workspace, job_id = job_identity()
    job_sub_path = job_storage_subpath(workspace, job_id)

    k8s_config.load_incluster_config()
    api = k8s.CoreV1Api()
    # Where the work volume is: the backend refuses profiles that put this step and `fetch` in different namespaces.
    namespace = _NAMESPACE_FILE.read_text().strip()

    total = sum(len(group.images) for group in config.groups)
    failures = 0
    for index, group in enumerate(config.groups):
        name = sandbox_pod_name(workspace, job_id, index)
        manifest = _pod_manifest(
            name=name,
            namespace=namespace,
            group=group,
            sandbox=config.sandbox,
            pvc=config.sandbox.work_pvc,
            job_sub_path=job_sub_path,
        )
        failures += _build_group(api, name=name, manifest=manifest, group=group, namespace=namespace)

    if failures:
        logger.error("%d of %d image(s) failed to build", failures, total)
    return _exit_code(failures=failures, total=total)
