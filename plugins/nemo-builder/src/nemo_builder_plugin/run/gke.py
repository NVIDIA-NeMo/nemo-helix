# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build remote-gke``: a :class:`~nemo_builder_plugin.run.remote.RemoteBuildService` on Google Cloud Build.

``upload_context`` stores the driver's tar in Cloud Storage under its own hash; ``start`` creates a Cloud Build
build that runs ``docker build`` on it and pushes to the target, in Artifact Registry; ``status`` reads the build,
and the digest it pushed; ``cancel`` cancels it. Labels are ignored: Cloud Build runs no checks a helper image would
skip.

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
from typing import Any

import httpx
from nemo_builder_plugin.run.gke_api import CloudBuild, HttpError, MetadataToken, Storage, Token
from nemo_builder_plugin.run.remote import (
    Failed,
    PermanentError,
    RemoteBuild,
    Running,
    Status,
    Succeeded,
    step_main,
)
from nemo_builder_plugin.steps import RemoteBuildStepConfig

logger = logging.getLogger(__name__)

#: Pinned: Docker 23 and later build with BuildKit, which `RUN --mount` and heredocs need.
DOCKER = "gcr.io/cloud-builders/docker:24.0.9"
#: The statuses a build ends in without success. Any other, STATUS_UNKNOWN or none included, may still run.
ENDED = ("FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED")
#: The only platform built: Cloud Build's workers are amd64, and the build sets up no emulation.
PLATFORM = "linux/amd64"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
PREFIX = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
#: An account of its own, `<name>@<project>.iam`, or Compute Engine's default one. Not the legacy Cloud Build
#: account: Cloud Build refuses a build that names it.
SERVICE_ACCOUNT = re.compile(
    r"[a-z0-9][a-z0-9-]*@(?:(?P<project>[a-z][a-z0-9-]*)\.iam|developer)\.gserviceaccount\.com"
)
REGION = re.compile(r"[a-z]+(-[a-z]+)+[0-9]+")
MACHINE_TYPE = re.compile(r"[A-Z0-9_]+")
#: Cloud Build's own bounds on a build's disk and its timeout.
MAX_DISK_GB = 4000
MAX_TIMEOUT_SECONDS = 24 * 60 * 60
KNOWN = {"project", "bucket", "prefix", "service_account", "region", "machine_type", "disk_size_gb"}


class SettingsError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Settings:
    """What the client reads from ``builder.remote.settings``."""

    #: The Google Cloud project that runs the builds.
    project: str
    #: Where contexts are uploaded, as ``gs://<bucket>/<prefix>/<sha256>.tar.gz``.
    bucket: str
    prefix: str = "nhx-build-contexts"
    #: The Google service account email builds run as, from this project or another. Unset: the project's default
    #: Cloud Build account.
    service_account: str | None = None
    #: Cloud Build's regional endpoint, as ``us-central1``. Unset: the global one.
    region: str | None = None
    #: Cloud Build's ``options.machineType``, as ``E2_HIGHCPU_8``, and ``options.diskSizeGb``.
    machine_type: str | None = None
    disk_size_gb: int | None = None

    @classmethod
    def from_settings(cls, settings: Mapping[str, str]) -> Settings:
        unknown = sorted(set(settings) - KNOWN)
        if unknown:
            raise SettingsError(f"unknown builder.remote.settings: {', '.join(unknown)}")
        values = {name: value.strip() for name, value in settings.items() if value.strip()}

        def checked(name: str, pattern: re.Pattern[str], what: str) -> str | None:
            value = values.get(name)
            if value is not None and not pattern.fullmatch(value):
                raise SettingsError(f"settings.{name} must be {what}")
            return value

        def required(name: str, pattern: re.Pattern[str], what: str) -> str:
            value = checked(name, pattern, what)
            if value is None:
                raise SettingsError(f"settings.{name} is not set")
            return value

        optional: dict[str, Any] = {}
        if "prefix" in values:
            optional["prefix"] = values["prefix"].strip("/")
            if not PREFIX.fullmatch(optional["prefix"]) or {".", ".."} & set(optional["prefix"].split("/")):
                raise SettingsError("settings.prefix must be a plain object path, such as nhx-build-contexts")
        if "disk_size_gb" in values:
            disk = values["disk_size_gb"]
            if not re.fullmatch(r"[0-9]+", disk) or not 0 < int(disk) <= MAX_DISK_GB:
                raise SettingsError(f"settings.disk_size_gb must be a whole number from 1 to {MAX_DISK_GB}")
            optional["disk_size_gb"] = int(disk)
        if values.get("service_account", "").endswith("@cloudbuild.gserviceaccount.com"):
            raise SettingsError(
                "settings.service_account must not be the legacy Cloud Build account, which a build can't name: "
                "leave it unset to build as the project's default account"
            )
        return cls(
            project=required("project", PROJECT, "a Google Cloud project ID"),
            bucket=required("bucket", BUCKET, "a Cloud Storage bucket name"),
            service_account=checked(
                "service_account", SERVICE_ACCOUNT, "a service account email, ending in .gserviceaccount.com"
            ),
            region=checked("region", REGION, "a Cloud Build region, such as us-central1"),
            machine_type=checked("machine_type", MACHINE_TYPE, "a Cloud Build machine type, such as E2_HIGHCPU_8"),
            **optional,
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _account_project(settings: Settings) -> str:
    """The project that owns the build's account: named in its email, which may be another project's. A default
    account's email names a project number instead, so it is taken as the build project's own."""
    match = SERVICE_ACCOUNT.fullmatch(settings.service_account or "")
    return match["project"] if match and match["project"] else settings.project


def build_tag(key: str) -> str:
    """The tag that finds a build again. A tag is short and lowercase, and the driver's key need not be: so a hash."""
    return "nhx-" + hashlib.sha256(key.encode()).hexdigest()[:40]


def _outcome(found: dict[str, Any]) -> Status:
    """How a build stands. ``start`` and ``status`` both judge a build by this."""
    state = found.get("status")
    if state in ENDED:
        # A failed step is described in failureInfo, with statusDetail unset.
        failure = found.get("failureInfo")
        detail = found.get("statusDetail") or (failure.get("detail") if isinstance(failure, dict) else None)
        return Failed(": ".join(str(part) for part in (state, detail) if part)[:300])
    if state != "SUCCESS":
        # Unknown is not ended: the driver's deadline bounds a build that never reports more.
        return Running(str(state) if state else "STATUS_UNKNOWN")
    targets = found.get("images")
    if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], str):
        return Failed("the build names no single image")
    [target] = targets
    results = found.get("results")
    pushed = results.get("images") if isinstance(results, dict) else None
    if not isinstance(pushed, list):
        pushed = []
    digests = {image.get("digest") for image in pushed if isinstance(image, dict) and image.get("name") == target}
    digest = digests.pop() if len(digests) == 1 else None
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        return Failed(f"the build succeeded without reporting a digest for {target}")
    repository = target.rpartition(":")[0]
    return Succeeded(reference=f"{repository}@{digest}", attributes={"build": str(found.get("id"))})


class GkeBuildService:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        cloud_build: CloudBuild,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings, self._storage, self._cloud_build, self._clock = settings, storage, cloud_build, clock
        #: When each build's first upload began: a retry gets only the time left, not a new window.
        self._upload_started: dict[str, float] = {}

    def upload_context(self, build: RemoteBuild) -> str:
        if build.platform != PLATFORM:
            raise PermanentError(f"only {PLATFORM} is built, not {build.platform}")
        # Named by content: a repeat, or a rerun with the same context, finds the object already there.
        name = f"{self._settings.prefix}/{_sha256(build.context)}.tar.gz"
        # No longer than the build may take: the driver starts no build after that.
        deadline = self._upload_started.setdefault(build.key, self._clock()) + build.timeout_seconds
        if self._clock() >= deadline:
            raise PermanentError(f"uploading the context: not done within {build.timeout_seconds}s")
        self._storage.create(self._settings.bucket, name, build.context, deadline=deadline, clock=self._clock)
        return f"gs://{self._settings.bucket}/{name}"

    def start(self, build: RemoteBuild, context: str) -> str:
        root = f"gs://{self._settings.bucket}/"
        if not context.startswith(f"{root}{self._settings.prefix}/"):
            raise PermanentError("the context is not in the configured bucket and prefix")
        tag = build_tag(build.key)
        # A build whose create answer was lost is found here when the driver retries start, a few seconds later.
        # That assumes Cloud Build lists it by then: create takes no request ID. If it does not, a second build
        # runs too, of the same context to the same tag, and only the second is followed and cancelled.
        for found in self._cloud_build.list_tagged(tag):
            build_id = found.get("id")
            if isinstance(build_id, str) and found.get("images") == [build.target]:
                if not isinstance(_outcome(found), Failed):
                    return build_id
        # None, or each failed, was cancelled, timed out or expired: a rerun builds again.
        build_id = self._cloud_build.create(self._body(build, tag, context.removeprefix(root)))
        logger.info("created build %s for %s", build_id, build.target)
        return build_id

    def _body(self, build: RemoteBuild, tag: str, context: str) -> dict[str, Any]:
        options: dict[str, Any] = {"logging": "CLOUD_LOGGING_ONLY"}
        if self._settings.machine_type:
            options["machineType"] = self._settings.machine_type
        if self._settings.disk_size_gb:
            options["diskSizeGb"] = str(self._settings.disk_size_gb)
        body: dict[str, Any] = {
            "source": {"storageSource": {"bucket": self._settings.bucket, "object": context}},
            "steps": [{"name": DOCKER, "args": ["build", "--platform", build.platform, "-t", build.target, "."]}],
            "images": [build.target],
            "timeout": f"{build.timeout_seconds}s",
            "tags": [tag],
            "options": options,
        }
        if self._settings.service_account:
            body["serviceAccount"] = (
                f"projects/{_account_project(self._settings)}/serviceAccounts/{self._settings.service_account}"
            )
        return body

    def status(self, build_id: str) -> Status:
        try:
            found = self._cloud_build.get(build_id)
        except HttpError as exc:
            if exc.status == 404:
                return Failed(f"build {build_id} is not found")
            raise
        return _outcome(found)

    def cancel(self, build_id: str) -> None:
        try:
            self._cloud_build.cancel(build_id)
        except HttpError as exc:
            # Cloud Build refuses to cancel a build that has ended, but a malformed request is refused alike: done
            # only if the build is found, ended.
            if exc.status != 400 or isinstance(_outcome(self._cloud_build.get(build_id)), Running):
                raise


def build_service(
    config: RemoteBuildStepConfig,
    credential: str | None,
    *,
    token: Token | None = None,
    transport: httpx.BaseTransport | None = None,
) -> GkeBuildService:
    if config.uses_credential or credential is not None:
        raise SettingsError("set builder.remote.credential_secret to null: the client uses Workload Identity")
    if config.build_timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise SettingsError(
            f"builder.remote.build_timeout_seconds is {config.build_timeout_seconds}; Cloud Build allows at most "
            f"{MAX_TIMEOUT_SECONDS}"
        )
    settings = Settings.from_settings(config.settings)
    google = token if token is not None else MetadataToken(transport)
    return GkeBuildService(
        settings, Storage(google, transport), CloudBuild(settings.project, settings.region, google, transport)
    )


def main() -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return step_main(build_service)
