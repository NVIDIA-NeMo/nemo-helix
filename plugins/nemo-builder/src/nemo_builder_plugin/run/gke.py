# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build remote-gke``: a :class:`~nemo_builder_plugin.run.remote.RemoteBuildService` on GKE.

``upload_context`` stores the driver's tar in Cloud Storage under its own hash; ``start`` creates a Kubernetes Job
that runs Kaniko on it and pushes to the target; ``status`` reads the Job, and the digest Kaniko writes to its
termination message; ``cancel`` deletes the Job. Labels are ignored: GKE runs no checks a helper image would skip.

The client uses the step pod's own Google identity (Workload Identity) and never a key:
``builder.remote.credential_secret`` must be null.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from ssl import create_default_context
from typing import Any
from urllib.parse import urlsplit

import httpx
from nemo_builder_plugin.run.gke_api import HttpError, Kubernetes, MetadataToken, Storage, Token, file_token
from nemo_builder_plugin.run.remote import (
    Failed,
    PermanentError,
    RemoteBuild,
    RetryableError,
    Running,
    Status,
    Succeeded,
    step_main,
)
from nemo_builder_plugin.steps import RemoteBuildStepConfig

logger = logging.getLogger(__name__)

#: Kaniko v1.24.0 by digest. Kaniko is archived upstream: point ``builder_image`` at a fork that takes its flags.
BUILDER_IMAGE = (
    "gcr.io/kaniko-project/executor:v1.24.0@sha256:4e7a52dd1f14872430652bb3b027405b8dfd17c4538751c620ac005741ef9698"
)
#: Where Kubernetes mounts the pod's own service account token, rotated in place, and the cluster's CA.
IN_CLUSTER = Path("/var/run/secrets/kubernetes.io/serviceaccount")
IN_CLUSTER_URL = "https://kubernetes.default.svc"
KEY_LABEL = "nhx-build/key"
TARGET_ANNOTATION = "nhx-build/target"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PINNED_IMAGE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
#: A Kubernetes service account name; at most 253 characters, which ``from_settings`` checks.
DNS_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
#: A host under .gke.goog, with at least one label before it.
GKE_HOST = re.compile(r"([a-z0-9]([-a-z0-9]*[a-z0-9])?\.)+gke\.goog")
BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
PREFIX = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
CPU = re.compile(r"[0-9]+m|[0-9]+(\.[0-9]+)?")
#: A unit is required: a bare number is bytes, never what was meant.
SIZE = re.compile(r"[0-9]+(Ki|Mi|Gi|Ti)")
#: What Kaniko needs of the container runtime's default capabilities: the list ``supervise.py`` gives its Kaniko
#: pod, copied so this client doesn't import the ``kubernetes`` package.
KANIKO_CAPABILITIES = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"]
KNOWN = {
    "bucket",
    "prefix",
    "namespace",
    "service_account",
    "cluster_endpoint",
    "builder_image",
    "cpu",
    "memory",
    "ephemeral_storage",
}


class SettingsError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Settings:
    """What the client reads from ``builder.remote.settings``."""

    #: Where contexts are uploaded, as ``gs://<bucket>/<prefix>/<sha256>.tar.gz``.
    bucket: str
    #: Where build Jobs run, and the Kubernetes service account they run as: bound by Workload Identity to a
    #: Google service account that may read the bucket and push to the repository.
    namespace: str
    service_account: str
    prefix: str = "nhx-build-contexts"
    #: ``https://<host>`` of the cluster's DNS endpoint, under ``.gke.goog``. Unset: the cluster the step runs in.
    cluster_endpoint: str | None = None
    builder_image: str = BUILDER_IMAGE
    #: The build pod's requests, and its limits too. Kaniko unpacks the base image and its layers onto ephemeral
    #: storage.
    cpu: str = "1"
    memory: str = "2Gi"
    ephemeral_storage: str = "20Gi"

    @classmethod
    def from_settings(cls, settings: Mapping[str, str]) -> Settings:
        unknown = sorted(set(settings) - KNOWN)
        if unknown:
            raise SettingsError(f"unknown builder.remote.settings: {', '.join(unknown)}")
        values = {name: value.strip() for name, value in settings.items() if value.strip()}

        def required(name: str, pattern: re.Pattern[str], what: str) -> str:
            value = values.get(name)
            if value is None:
                raise SettingsError(f"settings.{name} is not set")
            if not pattern.fullmatch(value):
                raise SettingsError(f"settings.{name} must be {what}")
            return value

        endpoint = values.get("cluster_endpoint")
        if endpoint is not None:
            endpoint = endpoint.rstrip("/")
            parts = urlsplit(endpoint)
            try:
                parts.port
            except ValueError:
                raise SettingsError("settings.cluster_endpoint has an invalid port") from None
            if (
                parts.scheme != "https"
                or not parts.hostname
                or "@" in parts.netloc
                or parts.path
                or parts.query
                or parts.fragment
            ):
                raise SettingsError("settings.cluster_endpoint must be https://<host>[:<port>], with nothing after it")
            # The client sends it a Google token: only a GKE DNS endpoint may have one.
            if not GKE_HOST.fullmatch(parts.hostname):
                raise SettingsError("settings.cluster_endpoint must be a GKE DNS endpoint, under .gke.goog")
        optional: dict[str, str] = {}
        if "prefix" in values:
            optional["prefix"] = values["prefix"].strip("/")
            if not PREFIX.fullmatch(optional["prefix"]) or {".", ".."} & set(optional["prefix"].split("/")):
                raise SettingsError("settings.prefix must be a plain object path, such as nhx-build-contexts")
        for name, pattern, example in [
            ("cpu", CPU, "2 or 500m"),
            ("memory", SIZE, "4Gi"),
            ("ephemeral_storage", SIZE, "20Gi"),
        ]:
            if name in values:
                if not pattern.fullmatch(values[name]) or not re.search(r"[1-9]", values[name]):
                    raise SettingsError(f"settings.{name} must be a quantity above zero, such as {example}")
                optional[name] = values[name]
        if "builder_image" in values:
            if not PINNED_IMAGE.fullmatch(values["builder_image"]):
                raise SettingsError("settings.builder_image must be pinned by digest: <image>@sha256:<hex>")
            optional["builder_image"] = values["builder_image"]
        service_account = required("service_account", DNS_SUBDOMAIN, "a Kubernetes service account name")
        if len(service_account) > 253:
            raise SettingsError("settings.service_account must be a Kubernetes service account name")
        return cls(
            bucket=required("bucket", BUCKET, "a Cloud Storage bucket name"),
            namespace=required("namespace", DNS_LABEL, "a Kubernetes namespace"),
            service_account=service_account,
            cluster_endpoint=endpoint,
            **optional,
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _condition(job: dict[str, Any], kind: str) -> dict[str, Any] | None:
    for condition in job.get("status", {}).get("conditions") or []:
        if condition.get("type") == kind and condition.get("status") == "True":
            return condition
    return None


def _terminated(pod: dict[str, Any]) -> dict[str, Any]:
    for status in pod.get("status", {}).get("containerStatuses") or []:
        if status.get("name") == "build":
            return status.get("state", {}).get("terminated") or {}
    return {}


def _newest(pods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # A disrupted pod's replacement is the one that counts.
    return sorted(pods, key=lambda p: p.get("metadata", {}).get("creationTimestamp", ""), reverse=True)


def _same_build(job: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Whether ``job`` builds what ``expected`` would: same target, service account, image and arguments, and no
    command or init container that could change what runs."""
    pod, want = job.get("spec", {}).get("template", {}).get("spec", {}), expected["spec"]["template"]["spec"]
    return (
        (job["metadata"].get("annotations") or {}).get(TARGET_ANNOTATION)
        == expected["metadata"]["annotations"][TARGET_ANNOTATION]
        and pod.get("serviceAccountName") == want["serviceAccountName"]
        and not pod.get("initContainers")
        and [(c.get("image"), c.get("args"), c.get("command") or None) for c in pod.get("containers") or []]
        == [(c["image"], c["args"], None) for c in want["containers"]]
    )


def _failure(failed: dict[str, Any], terminated: dict[str, Any]) -> str:
    """Why a job failed: its Failed condition, and what its newest pod said. A disrupted pod's replacement is the
    one that counts."""
    message = (terminated.get("message") or "").strip()
    if DIGEST.fullmatch(message):
        said = f"the push failed after the build ({message}); see the build pod's log"
    elif message:
        said = message.splitlines()[-1][:200]
    elif terminated.get("reason"):
        # Such as OOMKilled, which leaves no message.
        said = str(terminated["reason"])
    elif terminated.get("exitCode") is not None:
        said = f"exit code {terminated['exitCode']}"
    else:
        said = ""
    condition = ": ".join(str(failed[k]) for k in ("reason", "message") if failed.get(k))
    return "; ".join(part for part in (condition, said) if part)[:300] or "the build job failed"


class GkeBuildService:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        kubernetes: Kubernetes,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings, self._storage, self._kubernetes, self._clock = settings, storage, kubernetes, clock
        #: When each build's first upload began: a retry gets only the time left, not a new window.
        self._upload_started: dict[str, float] = {}

    def upload_context(self, build: RemoteBuild) -> str:
        # Named by content: a repeat, or a rerun with the same context, finds the object already there.
        name = f"{self._settings.prefix}/{_sha256(build.context)}.tar.gz"
        # No longer than the build may take: the driver starts no build after that.
        deadline = self._upload_started.setdefault(build.key, self._clock()) + build.timeout_seconds
        if self._clock() >= deadline:
            raise PermanentError(f"uploading the context: not done within {build.timeout_seconds}s")
        self._storage.create(self._settings.bucket, name, build.context, deadline=deadline, clock=self._clock)
        return f"gs://{self._settings.bucket}/{name}"

    def start(self, build: RemoteBuild, context: str) -> str:
        if not context.startswith(f"gs://{self._settings.bucket}/{self._settings.prefix}/"):
            raise PermanentError("the context is not in the configured bucket and prefix")
        # A label value holds at most 63 characters, and the driver's key need not be one: so a hash of it.
        key = hashlib.sha256(build.key.encode()).hexdigest()[:40]
        jobs = self._kubernetes.list_jobs(f"{KEY_LABEL}={key}")
        # Only a job this client would have made for this build is rejoined: not one that merely has the label.
        expected = self._job("", key, build, context)
        for job in sorted(jobs, key=lambda j: j["metadata"].get("creationTimestamp", "")):
            if (
                job["metadata"].get("deletionTimestamp") is None
                and _same_build(job, expected)
                # A failed job is not rejoined: no need to read its pods to say why.
                and _condition(job, "Failed") is None
                and not isinstance(self._outcome(job), Failed)
            ):
                return job["metadata"]["name"]
        # Every earlier job with this key failed, was cancelled or is not this build's: a rerun builds again, under
        # the next name.
        attempts = [int(n) for j in jobs if (n := j["metadata"]["name"].rpartition("-")[2]).isdigit()]
        name = f"nhx-build-{key[:32]}-{max(attempts, default=-1) + 1}"
        try:
            self._kubernetes.create_job(self._job(name, key, build, context))
        except HttpError as exc:
            if exc.status == 409:
                # Another start made it first; a retry lists it.
                raise RetryableError(f"build job {name} already exists") from None
            raise
        logger.info("created build job %s for %s", name, build.target)
        return name

    def _job(self, name: str, key: str, build: RemoteBuild, context: str) -> dict[str, Any]:
        # The variant, as in linux/arm64/v8, is no node label: Kaniko alone is given it.
        operating_system, architecture, *_ = build.platform.split("/")
        resources = {
            "cpu": self._settings.cpu,
            "memory": self._settings.memory,
            "ephemeral-storage": self._settings.ephemeral_storage,
        }
        labels = {KEY_LABEL: key, "app.kubernetes.io/managed-by": "nhx-build"}
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "labels": labels, "annotations": {TARGET_ANNOTATION: build.target}},
            "spec": {
                "backoffLimit": 0,
                # A pod lost to a node drain or preemption is replaced; the deadline still bounds the build.
                "podFailurePolicy": {
                    "rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]
                },
                "activeDeadlineSeconds": build.timeout_seconds,
                # Long enough for the driver's last read; Kubernetes then deletes it and its pod. A rerun after
                # that no longer finds a succeeded build, and builds again.
                "ttlSecondsAfterFinished": 3600,
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "restartPolicy": "Never",
                        "serviceAccountName": self._settings.service_account,
                        # Workload Identity serves Google tokens from the metadata server: no Kubernetes token needed.
                        "automountServiceAccountToken": False,
                        # Otherwise the kubelet injects env vars naming every Service in the namespace.
                        "enableServiceLinks": False,
                        # Kaniko builds for the node it runs on.
                        "nodeSelector": {"kubernetes.io/os": operating_system, "kubernetes.io/arch": architecture},
                        "containers": [
                            {
                                "name": "build",
                                "image": self._settings.builder_image,
                                "args": [
                                    f"--context={context}",
                                    "--dockerfile=Dockerfile",
                                    f"--destination={build.target}",
                                    f"--custom-platform={build.platform}",
                                    "--digest-file=/dev/termination-log",
                                ],
                                # A failed build's message is the end of its log; but Kaniko writes the digest
                                # before it pushes, so a failed push's message is the digest.
                                "terminationMessagePolicy": "FallbackToLogsOnError",
                                # As the in-cluster Kaniko pod: root, but no escalation and only the capabilities
                                # Kaniko needs.
                                "securityContext": {
                                    # Kaniko unpacks layers owned by many users, even with a non-root builder_image.
                                    "runAsUser": 0,
                                    "allowPrivilegeEscalation": False,
                                    "seccompProfile": {"type": "RuntimeDefault"},
                                    "capabilities": {"drop": ["ALL"], "add": KANIKO_CAPABILITIES},
                                },
                                "resources": {"requests": resources, "limits": resources},
                            }
                        ],
                    },
                },
            },
        }

    def status(self, build_id: str) -> Status:
        try:
            job = self._kubernetes.get_job(build_id)
        except HttpError as exc:
            if exc.status == 404:
                return Failed(f"build job {build_id} is gone")
            raise
        return self._outcome(job) or Running(self._pod_detail(job))

    def _outcome(self, job: dict[str, Any]) -> Failed | Succeeded | None:
        """How the job ended, or None while it runs. ``start`` and ``status`` both judge a job by this."""
        failed = _condition(job, "Failed")
        if _condition(job, "Complete") is None and failed is None:
            return None
        pods = _newest(self._kubernetes.job_pods(job["metadata"]["uid"]))
        if failed is not None:
            return Failed(_failure(failed, _terminated(pods[0]) if pods else {}))
        # Only the pod that succeeded pushed; a disrupted one may have written a digest it never pushed.
        pods = [p for p in pods if _terminated(p).get("exitCode") == 0]
        message = next((m for p in pods if (m := (_terminated(p).get("message") or "").strip())), "")
        if not DIGEST.fullmatch(message):
            return Failed("the build job completed without writing a digest")
        target = (job["metadata"].get("annotations") or {}).get(TARGET_ANNOTATION)
        if not isinstance(target, str):
            return Failed("the build job is missing its target annotation")
        repository = target.rpartition(":")[0]
        return Succeeded(reference=f"{repository}@{message}", attributes={"job": job["metadata"]["name"]})

    def _pod_detail(self, job: dict[str, Any]) -> str:
        pods = _newest(self._kubernetes.job_pods(job["metadata"]["uid"]))
        if not pods:
            return "no pod yet"
        pod = pods[0]
        for status in pod.get("status", {}).get("containerStatuses") or []:
            if waiting := status.get("state", {}).get("waiting"):
                return str(waiting.get("reason"))
        return str(pod.get("status", {}).get("phase"))

    def cancel(self, build_id: str) -> None:
        self._kubernetes.delete_job(build_id)


def build_service(
    config: RemoteBuildStepConfig,
    credential: str | None,
    *,
    token: Token | None = None,
    in_cluster: Path = IN_CLUSTER,
    transport: httpx.BaseTransport | None = None,
) -> GkeBuildService:
    if config.uses_credential or credential is not None:
        raise SettingsError("set builder.remote.credential_secret to null: the client uses Workload Identity")
    settings = Settings.from_settings(config.settings)
    google = token if token is not None else MetadataToken(transport)
    if settings.cluster_endpoint is not None:
        # GKE takes a Google token; a DNS endpoint's certificate is publicly trusted.
        kubernetes = Kubernetes(settings.cluster_endpoint, settings.namespace, google, transport=transport)
    else:
        kubernetes = Kubernetes(
            IN_CLUSTER_URL,
            settings.namespace,
            file_token(in_cluster / "token"),
            verify=create_default_context(cafile=in_cluster / "ca.crt"),
            transport=transport,
        )
    return GkeBuildService(settings, Storage(google, transport), kubernetes)


def main() -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return step_main(build_service)
