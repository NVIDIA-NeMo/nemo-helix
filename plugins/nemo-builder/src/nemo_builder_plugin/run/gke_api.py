# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The few metadata server, Cloud Storage and Cloud Build calls the GKE client makes, and how their failures map
onto the driver's.

Transport errors, 429 and 5xx are retryable; other 4xx, and a body that is not what the call expects, are
permanent. A message holds the call and the status, never a token.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from nemo_builder_plugin.run.remote import PermanentError, RetryableError

STORAGE = "https://storage.googleapis.com"
CLOUD_BUILD = "https://cloudbuild.googleapis.com"
METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
#: A cached Google token is refreshed this long before it expires.
REFRESH_MARGIN_SECONDS = 300.0
#: Each call returns within this; an upload that stalls this long fails, and one that keeps going stops at its
#: deadline.
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
UPLOAD_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
UPLOAD_CHUNK = 1 << 20
#: A tag names one image's builds, so a few at most: this many pages bounds the lookup, not the builds.
MAX_LIST_PAGES = 10

#: Returns a bearer token, refreshing it as needed. Raises RemoteBuildError when it cannot.
Token = Callable[[], str]


class HttpError(PermanentError):
    def __init__(self, what: str, status: int) -> None:
        super().__init__(f"{what}: HTTP {status}")
        self.status = status


def _send(client: httpx.Client, what: str, request: httpx.Request, ok: tuple[int, ...]) -> httpx.Response:
    try:
        response = client.send(request)
    except httpx.TransportError as exc:
        raise RetryableError(f"{what}: {type(exc).__name__}") from None
    if response.status_code in ok:
        return response
    if response.status_code == 429 or response.status_code >= 500:
        raise RetryableError(f"{what}: HTTP {response.status_code}")
    raise HttpError(what, response.status_code)


def _json(response: httpx.Response, what: str) -> dict[str, Any]:
    """The body, which must be a JSON object."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise PermanentError(f"{what}: unexpected response")
    return body


def _authorized(
    client: httpx.Client, token: Token, what: str, request: httpx.Request, ok: tuple[int, ...]
) -> httpx.Response:
    request.headers["Authorization"] = f"Bearer {token()}"
    return _send(client, what, request, ok)


class MetadataToken:
    """The pod's Google access token from the GKE metadata server (Workload Identity), cached until shortly before
    it expires."""

    def __init__(
        self, transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        # Link-local and plain HTTP: never through a proxy.
        self._client = httpx.Client(timeout=TIMEOUT, transport=transport, trust_env=False)
        self._clock = clock
        self._token = ""
        self._refresh_at = 0.0

    def __call__(self) -> str:
        if self._token and self._clock() < self._refresh_at:
            return self._token
        what = "reading the Google token from the metadata server"
        request = self._client.build_request("GET", METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
        body = _json(_send(self._client, what, request, (200,)), what)
        try:
            token, expires_in = body["access_token"], float(body["expires_in"])
        except (ValueError, KeyError, TypeError):
            raise PermanentError(f"{what}: unexpected response") from None
        if not isinstance(token, str) or not token:
            raise PermanentError(f"{what}: unexpected response")
        # A token that lives less than twice the margin is still cached, for half its life.
        margin = min(REFRESH_MARGIN_SECONDS, expires_in / 2)
        self._token, self._refresh_at = token, self._clock() + expires_in - margin
        return token


class Storage:
    def __init__(self, token: Token, transport: httpx.BaseTransport | None = None) -> None:
        self._token = token
        self._client = httpx.Client(base_url=STORAGE, timeout=UPLOAD_TIMEOUT, transport=transport)

    def create(self, bucket: str, name: str, path: Path, *, deadline: float, clock: Callable[[], float]) -> None:
        """Upload ``path`` as ``name`` unless an object of that name exists already. Gives up, for good, when
        ``clock()`` reaches ``deadline``."""
        # Looked up first: writing over an existing name needs more than objectCreator, even when the precondition
        # below would refuse it.
        what = "looking up the context"
        url = f"/storage/v1/b/{quote(bucket, safe='')}/o/{quote(name, safe='')}"
        lookup = self._client.build_request("GET", url, params={"fields": "name"})
        if _authorized(self._client, self._token, what, lookup, (200, 404)).status_code == 200:
            return

        def chunks(body: Any) -> Iterator[bytes]:
            while chunk := body.read(UPLOAD_CHUNK):
                if clock() >= deadline:
                    raise PermanentError("uploading the context: not done by the build's deadline")
                yield chunk

        # 412: another upload stored it since the lookup.
        with path.open("rb") as body:
            request = self._client.build_request(
                "POST",
                f"/upload/storage/v1/b/{quote(bucket, safe='')}/o",
                params={"uploadType": "media", "name": name, "ifGenerationMatch": "0"},
                headers={"Content-Type": "application/gzip", "Content-Length": str(path.stat().st_size)},
                content=chunks(body),
            )
            _authorized(self._client, self._token, "uploading the context", request, (200, 412))


class CloudBuild:
    """Builds in one project, through the global endpoint or, with ``region``, that region's."""

    def __init__(self, project: str, region: str | None, token: Token, transport: httpx.BaseTransport | None = None):
        self._token = token
        location = f"/locations/{region}" if region else ""
        self._builds = f"/v1/projects/{project}{location}/builds"
        self._client = httpx.Client(base_url=CLOUD_BUILD, timeout=TIMEOUT, transport=transport)

    def _call(self, what: str, method: str, url: str, ok: tuple[int, ...] = (200,), **kwargs: Any) -> httpx.Response:
        return _authorized(self._client, self._token, what, self._client.build_request(method, url, **kwargs), ok)

    def list_tagged(self, tag: str) -> list[dict[str, Any]]:
        """The builds with this tag, newest first: none when the API leaves them out.

        Every page is read: a page may be empty and still not be the last.
        """
        what = "listing builds"
        params = {"filter": f'tags="{tag}"', "pageSize": "50"}
        builds: list[dict[str, Any]] = []
        for _ in range(MAX_LIST_PAGES):
            page = _json(self._call(what, "GET", self._builds, params=params), what)
            found = page.get("builds") or []
            if not isinstance(found, list) or not all(isinstance(build, dict) for build in found):
                raise PermanentError(f"{what}: unexpected response")
            builds.extend(found)
            token = page.get("nextPageToken")
            if not token:
                return builds
            if not isinstance(token, str):
                raise PermanentError(f"{what}: unexpected response")
            params = {**params, "pageToken": token}
        raise PermanentError(f"{what}: more than {MAX_LIST_PAGES} pages")

    def create(self, body: dict[str, Any]) -> str:
        """The new build's ID, from the operation the API returns."""
        what = "creating the build"
        operation = _json(self._call(what, "POST", self._builds, json=body), what)
        metadata = operation.get("metadata")
        build = metadata.get("build") if isinstance(metadata, dict) else None
        build_id = build.get("id") if isinstance(build, dict) else None
        if not isinstance(build_id, str) or not build_id:
            raise PermanentError(f"{what}: unexpected response")
        return build_id

    def get(self, build_id: str) -> dict[str, Any]:
        what = "reading the build"
        return _json(self._call(what, "GET", f"{self._builds}/{quote(build_id, safe='')}"), what)

    def cancel(self, build_id: str) -> None:
        """A build that already ended answers 400: :class:`HttpError`, for the caller to look the build up."""
        self._call("cancelling the build", "POST", f"{self._builds}/{quote(build_id, safe='')}:cancel")
