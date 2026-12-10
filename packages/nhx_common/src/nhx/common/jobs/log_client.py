# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Client for querying job logs via Files service.

This is a thin wrapper that delegates log queries to the Files service's
OTLP query endpoint using the typed FilesClient.
"""

import logging

from fastapi import Depends
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError, NotFoundError
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import OtlpLogQueryRequest
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.jobs.schemas import HelixJobLogPage, InvalidPageCursorError

logger = logging.getLogger(__name__)

_INVALID_PAGE_CURSOR_DETAILS = {
    "Invalid page cursor",
    "page_cursor does not match the current log filters.",
}
_INVALID_PAGE_CURSOR_STATUS_CODES = {400, 422}


def _is_invalid_page_cursor_error(exc: NemoHTTPError) -> bool:
    return exc.status_code in _INVALID_PAGE_CURSOR_STATUS_CODES and exc.detail in _INVALID_PAGE_CURSOR_DETAILS


class JobLogsClient:
    """Client for job logs - delegates to Files service via typed FilesClient.

    This client uses the FilesClient to call the Files service's OTLP query
    endpoint, which runs DuckDB queries with direct storage access.
    """

    def __init__(self, client: AsyncNemoClient | None = None):
        """Initialize the log client.

        Args:
            client: Platform client. If not provided, creates one using platform config.
        """
        self._files_client = AsyncFilesClient.from_client(client or get_async_nemo_client())

    async def query_logs(
        self,
        fileset: str,
        workspace: str,
        filters: dict[str, str] | None = None,
        page_size: int = 100,
        page_cursor: str | None = None,
        artifact_base_path: str | None = None,
        tail: int | None = None,
    ) -> HelixJobLogPage:
        """Query job logs via Files service OTLP endpoint.

        Args:
            fileset: Fileset containing the parquet logs
            workspace: Workspace name
            filters: Dictionary of filters (job, job_attempt, job_step, job_task)
            page_size: Number of results per page
            page_cursor: Encoded cursor for pagination
            artifact_base_path: Folder inside the fileset the logs were nested under
            tail: Number of newest log lines to return

        Returns:
            HelixJobLogPage with data, total count, and pagination cursors
        """
        try:
            body = OtlpLogQueryRequest(
                filters=filters or {},
                limit=None if tail is not None else page_size,
                page_cursor=page_cursor,
                tail=tail,
                artifact_base_path=artifact_base_path,
            )
            resp = await self._files_client.query_otlp_logs(
                name=fileset,
                workspace=workspace,
                body=body,
            )
            return resp.data()
        except NotFoundError:
            logger.debug(f"Fileset '{fileset}' not found, returning empty page")
            return HelixJobLogPage(data=[], total=0, next_page=None, prev_page=None)
        except NemoHTTPError as e:
            if _is_invalid_page_cursor_error(e):
                raise InvalidPageCursorError(e.detail) from e
            logger.error(f"Error querying logs: {e}")
            raise
        except Exception as e:
            logger.error(f"Error querying logs: {e}")
            raise


def dep_job_logs_client(client: AsyncNemoClient = Depends(get_nemo_client)) -> JobLogsClient:
    """FastAPI dependency for JobLogsClient, on the service's pooled request-scoped client."""
    return JobLogsClient(client)
