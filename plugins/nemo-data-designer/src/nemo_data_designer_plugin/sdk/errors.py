# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from contextlib import suppress

import httpx
from data_designer.errors import DataDesignerError

logger = logging.getLogger(__name__)


class DataDesignerClientError(DataDesignerError):
    """Base exception for Data Designer client errors.

    When the error originated from an HTTP response, the underlying status code
    is exposed as :attr:`status_code` so callers can branch on it cleanly
    instead of pattern-matching the message string.
    """

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class DataDesignerConfigValidationError(DataDesignerClientError):
    """Exception raised when the Data Designer configuration is invalid."""


class DataDesignerPreviewError(DataDesignerClientError):
    """Raised for errors related to a Data Designer preview request."""


class DataDesignerJobError(DataDesignerClientError):
    """Raised for errors related to a Data Designer job."""


def extract_http_error_info(exc: httpx.HTTPStatusError) -> tuple[int, str]:
    """Pull the status code and a human-readable detail string out of an httpx error.

    Tries to parse the response body as JSON and use its ``detail`` field (the
    convention used by FastAPI / NeMo Helix); falls back to the raw body
    text if that isn't available. If the body can't be read (for example, the
    connection closed partway through), falls back to the reason phrase.
    """
    response = exc.response
    try:
        response.read()
    except Exception:
        # Broad on purpose: reading an async-stream response synchronously raises
        # RuntimeError rather than an httpx error.
        logger.debug("Failed to read Data Designer error response body.", exc_info=True)

    try:
        detail = response.text
    except httpx.ResponseNotRead:
        return response.status_code, response.reason_phrase or f"HTTP {response.status_code}"
    body = None
    with suppress(Exception):
        body = response.json()
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        detail = body["detail"]

    return response.status_code, detail
