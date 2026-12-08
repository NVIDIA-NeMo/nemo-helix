# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve fileset image and audio references in chat requests to inline ``data:`` URLs.

A chat completions image or audio part may name a file in a fileset instead of inlining it::

    {"type": "image_url", "image_url": {"url": "fileset://my-ws/my-images#cats/1.png"}}
    {"type": "audio_url", "audio_url": {"url": "fileset://my-ws/my-clips#speaker/1.wav"}}

The gateway downloads the file with the caller's own client (so Files enforces the
caller's permissions) and replaces the URL with a base64 ``data:`` URL before any
middleware or the model sees the request. The gateway never reads a host path.
"""

import asyncio
import base64
import logging
import re
from typing import Any, NamedTuple, NoReturn
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi import status as http_status
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    AuthenticationError,
    NemoClientError,
    NotFoundError,
    PermissionDeniedError,
)
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.refs import FILESET_REF_PATTERN

logger = logging.getLogger(__name__)

FILESET_URL_PREFIX = "fileset://"
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_AUDIO_BYTES = 50 * 1024 * 1024
MAX_CONCURRENT_DOWNLOADS = 4
IMAGE_MIME_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}
AUDIO_MIME_TYPES = {
    "wav": "audio/wav",
    "flac": "audio/flac",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
}


class _MediaKind(NamedTuple):
    """A content-part type whose ``fileset://`` URLs the gateway inlines."""

    part_type: str  # The content part's ``type``, which also names the key that holds its ``url``.
    label: str
    mime_types: dict[str, str]
    max_bytes: int
    accepted_forms: str


def _accepted_forms(label: str) -> str:
    return (
        f"{label} URLs must be a data: URL, an http(s) URL, or a fileset reference "
        "'fileset://<workspace>/<fileset>#<path>' (the workspace defaults to the request's)."
    )


_IMAGE = _MediaKind("image_url", "Image", IMAGE_MIME_TYPES, MAX_IMAGE_BYTES, _accepted_forms("Image"))
_AUDIO = _MediaKind("audio_url", "Audio", AUDIO_MIME_TYPES, MAX_AUDIO_BYTES, _accepted_forms("Audio"))
_MEDIA_KINDS = (_IMAGE, _AUDIO)

_FILESET_REF = re.compile(FILESET_REF_PATTERN)
_CHUNK_BYTES = 1024 * 1024


def _media_parts(body: dict[str, Any]) -> list[tuple[_MediaKind, dict[str, Any]]]:
    """The URL object of every image and audio content part in ``body["messages"]``."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    parts = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            for kind in _MEDIA_KINDS:
                if part.get("type") != kind.part_type:
                    continue
                url_object = part.get(kind.part_type)
                if isinstance(url_object, dict) and isinstance(url_object.get("url"), str):
                    parts.append((kind, url_object))
    return parts


def _is_host_path(url: str) -> bool:
    # ``C:\...`` parses with a one-letter scheme, so treat that as a path too.
    scheme = urlsplit(url).scheme
    return scheme in ("", "file") or len(scheme) == 1


def _parse_fileset_url(url: str, request_workspace: str, kind: _MediaKind) -> tuple[str, str, str, str]:
    """Split ``fileset://[workspace/]fileset#path`` into ``(workspace, fileset, path, mime)``."""
    ref = url.removeprefix(FILESET_URL_PREFIX)
    location = ref.partition("#")[0]
    if "/" not in location:
        ref = f"{request_workspace}/{ref}"
    if not _FILESET_REF.fullmatch(ref):
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid fileset {kind.label.lower()} reference {url!r}. {kind.accepted_forms}",
        )
    location, _, path = ref.partition("#")
    workspace, _, fileset = location.partition("/")
    basename = path.rpartition("/")[2]
    mime = kind.mime_types.get(basename.rpartition(".")[2].lower()) if "." in basename else None
    if mime is None:
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported {kind.label.lower()} file type for {url!r}. "
                f"Supported extensions: {', '.join(sorted(kind.mime_types))}."
            ),
        )
    return workspace, fileset, path, mime


def _raise_download_error(source: str, exc: NemoClientError, kind: _MediaKind) -> NoReturn:
    label = kind.label.lower()
    if isinstance(exc, NotFoundError):
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail=f"{kind.label} file {source} not found.") from exc
    if isinstance(exc, (PermissionDeniedError, AuthenticationError)):
        raise HTTPException(
            exc.status_code, detail=f"Not permitted to read {label} file {source}: {exc.detail}"
        ) from exc
    raise HTTPException(
        http_status.HTTP_502_BAD_GATEWAY, detail=f"Could not download {label} file {source} from the Files service."
    ) from exc


async def _download_media(
    files_client: AsyncFilesClient, workspace: str, fileset: str, path: str, kind: _MediaKind
) -> bytes:
    source = f"{workspace}/{fileset}#{path}"
    data = bytearray()
    try:
        response = await files_client.download_file(workspace=workspace, name=fileset, path=path)
        async with response.stream(_CHUNK_BYTES) as chunks:
            async for chunk in chunks:
                data += chunk
                if len(data) > kind.max_bytes:
                    raise HTTPException(
                        http_status.HTTP_413_CONTENT_TOO_LARGE,
                        detail=f"{kind.label} file {source} is larger than {kind.max_bytes // (1024 * 1024)} MiB.",
                    )
    except NemoClientError as exc:
        logger.warning("Fileset %s download failed for %s: %s", kind.label.lower(), source, exc)
        _raise_download_error(source, exc, kind)
    return bytes(data)


async def resolve_fileset_media(
    body: dict[str, Any], *, workspace: str, request_nemo_client: AsyncNemoClient | None
) -> None:
    """Replace every ``fileset://`` image and audio URL in ``body`` with a base64 ``data:`` URL, in place.

    ``data:`` and ``http(s)`` URLs are left as they are; ``file://`` URLs and bare paths
    are rejected. Files are downloaded with ``request_nemo_client`` so the caller's
    permissions apply.
    """
    pending: list[tuple[dict[str, Any], _MediaKind, str, str, str, str]] = []
    for kind, url_object in _media_parts(body):
        url = url_object["url"]
        if url.startswith(FILESET_URL_PREFIX):
            pending.append((url_object, kind, *_parse_fileset_url(url, workspace, kind)))
        elif not url.startswith("data:") and _is_host_path(url):
            raise HTTPException(
                http_status.HTTP_400_BAD_REQUEST, detail=f"Unsupported {kind.label.lower()} URL. {kind.accepted_forms}"
            )
    if not pending:
        return
    if request_nemo_client is None:
        # Never fall back to the gateway's own credentials: that would bypass the caller's permissions.
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Fileset references cannot be resolved: no caller-scoped client for this request.",
        )

    files_client = AsyncFilesClient.from_client(request_nemo_client)
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

    async def resolve(
        url_object: dict[str, Any], kind: _MediaKind, file_workspace: str, fileset: str, path: str, mime: str
    ) -> None:
        async with semaphore:
            data = await _download_media(files_client, file_workspace, fileset, path, kind)
        url_object["url"] = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    try:
        async with asyncio.TaskGroup() as task_group:
            for item in pending:
                task_group.create_task(resolve(*item))
    except ExceptionGroup as group:
        # Surface the first failure as the response; the rest were cancelled or failed the same way.
        raise group.exceptions[0]
