# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import os
import tarfile
from dataclasses import dataclass
from pathlib import Path

from filesets import AsyncFilesetFileSystem, FilesetFileSystem, parse_fileset_ref
from nemo_helix_plugin.client.errors import ConflictError as ClientConflictError
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.files.client import AsyncFilesClient, FilesClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient, JobsClient
from nemo_helix_plugin.jobs.file_manager import AsyncFilesetFileManager, FilesetFileManager, TmpDirPath
from nemo_helix_plugin.jobs.schemas import HelixJobResultCreateRequest, HelixJobResultResponse

logger = logging.getLogger(__name__)


class CreateJobResultError(Exception): ...


class FileDoesNotExist(Exception): ...


async def download_artifact_from_url(
    artifact_url: str,
    *,
    workspace: str | None = None,
    files_client: AsyncFilesClient,
    local_dir: str | Path | None = None,
) -> TmpDirPath:
    """Download an artifact without requiring job execution metadata."""
    resolved_workspace = files_client.resolve_workspace(workspace)
    _, fileset_name, _ = parse_fileset_ref(artifact_url, workspace_fallback=resolved_workspace)
    if fileset_name is None:
        raise ValueError(f"Could not extract fileset name from URL: {artifact_url}")
    file_manager = AsyncFilesetFileManager(
        workspace=resolved_workspace,
        fileset_name=fileset_name,
        filesystem=AsyncFilesetFileSystem(client=files_client),
    )
    return await file_manager.download_from_url(url=artifact_url, local_dir=local_dir)


class BaseResultManager:
    """
    Base class for sync and async versions of the ResultManager. If there is any common code that can be used across
    both versions of the ResultManager, try to lift it up into this class to reduce duplication.
    """

    def _validate_local_path(self, artifact_local_path: str | Path) -> Path:
        if isinstance(artifact_local_path, str):
            artifact_local_path = Path(artifact_local_path)

        if not artifact_local_path.exists():
            raise FileDoesNotExist(f"No file exists at: {artifact_local_path}")

        return artifact_local_path

    def _result_remote_path(self, attempt_id: str, result_name: str, base: str | None = None) -> str:
        """Build the remote path for a result artifact, optionally nested under a per-job base folder."""
        prefix = f"{base}/" if base else ""
        return f"{prefix}results/{attempt_id}/{result_name}"


@dataclass(frozen=True)
class ResultManager(BaseResultManager):
    job_id: str
    workspace: str
    files_client: FilesClient
    jobs_client: JobsClient
    attempt_id: str
    fileset_name: str
    artifact_base_path: str | None = None

    def _create_file_manager(self, fileset_name: str) -> FilesetFileManager:
        """Create a file manager for the given fileset."""
        return FilesetFileManager(
            workspace=self.workspace,
            fileset_name=fileset_name,
            filesystem=FilesetFileSystem(client=self.files_client),
        )

    def create_result(
        self,
        result_name: str,
        artifact_local_path: str | Path,
        ignore_patterns: list[str] | str | None = None,
        *,
        stage: bool = False,
        require_new: bool = False,
    ) -> HelixJobResultResponse:
        attempt_id = self.attempt_id
        file_manager = self._create_file_manager(self.fileset_name)
        # Single-write checkpoints use a preallocated FileSet. A PUT already fails if
        # it is absent, so avoid listing every previous result for each new row.
        if not require_new:
            file_manager.validate_storage()
        artifact_local_path = self._validate_local_path(artifact_local_path)
        remote_path = self._result_remote_path(attempt_id, result_name, base=self.artifact_base_path)
        artifact_url = file_manager.upload(
            local_path=artifact_local_path, remote_path=remote_path, ignore_patterns=ignore_patterns, stage=stage
        )
        try:
            job_result = self.jobs_client.create_job_result(
                name=result_name,
                job=self.job_id,
                workspace=self.workspace,
                body=HelixJobResultCreateRequest(
                    attempt_id=attempt_id,
                    artifact_url=artifact_url,
                    artifact_storage_type=file_manager.storage_type(),
                ),
            ).data()
        except ClientConflictError:
            if require_new:
                raise
            # Result already exists - fetch and return the existing one
            # This supports the use case of saving partial results across multiple batches
            job_result = self.jobs_client.get_job_result(
                name=result_name,
                job=self.job_id,
                workspace=self.workspace,
            ).data()
        except NemoClientError as e:
            if require_new:
                raise
            msg = f"Error creating job result: {str(e)}"
            logger.exception(msg)
            raise CreateJobResultError(msg) from e

        return job_result

    def download_artifact(self, artifact_url: str, local_dir: str | Path | None = None) -> TmpDirPath:
        _, fileset_name, _ = parse_fileset_ref(artifact_url, workspace_fallback=self.workspace)
        if fileset_name is None:
            raise ValueError(f"Could not extract fileset name from URL: {artifact_url}")
        file_manager = self._create_file_manager(fileset_name)
        return file_manager.download_from_url(url=artifact_url, local_dir=local_dir)


@dataclass(frozen=True)
class AsyncResultManager(BaseResultManager):
    job_id: str
    workspace: str
    files_client: AsyncFilesClient
    jobs_client: AsyncJobsClient
    attempt_id: str
    fileset_name: str
    artifact_base_path: str | None = None

    def _create_file_manager(self, fileset_name: str) -> AsyncFilesetFileManager:
        """Create a file manager for the given fileset."""
        return AsyncFilesetFileManager(
            workspace=self.workspace,
            fileset_name=fileset_name,
            filesystem=AsyncFilesetFileSystem(client=self.files_client),
        )

    async def create_result(
        self,
        result_name: str,
        artifact_local_path: str | Path,
        ignore_patterns: list[str] | str | None = None,
        *,
        stage: bool = False,
    ) -> HelixJobResultResponse:
        attempt_id = self.attempt_id
        file_manager = self._create_file_manager(self.fileset_name)
        await file_manager.validate_storage()
        artifact_local_path = self._validate_local_path(artifact_local_path)
        remote_path = self._result_remote_path(attempt_id, result_name, base=self.artifact_base_path)
        artifact_url = await file_manager.upload(
            local_path=artifact_local_path, remote_path=remote_path, ignore_patterns=ignore_patterns, stage=stage
        )
        try:
            job_result = (
                await self.jobs_client.create_job_result(
                    name=result_name,
                    job=self.job_id,
                    workspace=self.workspace,
                    body=HelixJobResultCreateRequest(
                        attempt_id=attempt_id,
                        artifact_url=artifact_url,
                        artifact_storage_type=file_manager.storage_type(),
                    ),
                )
            ).data()
        except ClientConflictError:
            # Result already exists - fetch and return the existing one
            # This supports the use case of saving partial results across multiple batches
            job_result = (
                await self.jobs_client.get_job_result(
                    name=result_name,
                    job=self.job_id,
                    workspace=self.workspace,
                )
            ).data()
        except NemoClientError as e:
            msg = f"Error creating job result: {str(e)}"
            logger.exception(msg)
            raise CreateJobResultError(msg) from e

        return job_result

    async def download_artifact(self, artifact_url: str, local_dir: str | Path | None = None) -> TmpDirPath:
        return await download_artifact_from_url(
            artifact_url,
            workspace=self.workspace,
            files_client=self.files_client,
            local_dir=local_dir,
        )


def result_manager_factory(
    job_id: str,
    *,
    attempt_id: str,
    workspace: str | None = None,
    files_client: FilesClient,
    fileset_name: str,
    jobs_client: JobsClient | None = None,
    artifact_base_path: str | None = None,
) -> ResultManager:
    """Create a sync ResultManager for uploading job results.

    Args:
        job_id: Job identifier supplied by the caller, forwarded unchanged for result registration.
        attempt_id: Concrete attempt ID that produces uploaded results.
        workspace: Job workspace. If not provided, falls back to the client workspace resolution.
        files_client: Files service client.
        fileset_name: Fileset holding the job's artifacts.
        jobs_client: Jobs service client. If not provided, one is created from
            files_client's shared transport.
        artifact_base_path: Folder inside ``fileset_name`` the job's artifacts nest under;
            ``None`` means the job owns the whole fileset.
    """
    resolved_workspace = files_client.resolve_workspace(workspace)
    return ResultManager(
        job_id=job_id,
        workspace=resolved_workspace,
        attempt_id=attempt_id,
        files_client=files_client,
        jobs_client=jobs_client or JobsClient.from_client(files_client),
        fileset_name=fileset_name,
        artifact_base_path=artifact_base_path,
    )


def async_result_manager_factory(
    job_id: str,
    *,
    attempt_id: str,
    workspace: str | None = None,
    files_client: AsyncFilesClient,
    fileset_name: str,
    jobs_client: AsyncJobsClient | None = None,
    artifact_base_path: str | None = None,
) -> AsyncResultManager:
    """Create a ResultManager for uploading job results.

    Args:
        job_id: Job identifier supplied by the caller, forwarded unchanged for result registration.
        attempt_id: Concrete attempt ID that produces uploaded results.
        workspace: Job workspace. If not provided, falls back to the client workspace resolution.
        files_client: Files service client.
        fileset_name: Fileset holding the job's artifacts.
        jobs_client: Jobs service client. If not provided, one is created from
            files_client's shared transport.
        artifact_base_path: Folder inside ``fileset_name`` the job's artifacts nest under;
            ``None`` means the job owns the whole fileset.
    """
    resolved_workspace = files_client.resolve_workspace(workspace)
    return AsyncResultManager(
        job_id=job_id,
        workspace=resolved_workspace,
        attempt_id=attempt_id,
        files_client=files_client,
        jobs_client=jobs_client or AsyncJobsClient.from_client(files_client),
        fileset_name=fileset_name,
        artifact_base_path=artifact_base_path,
    )


async def download_from_result_info(
    result_name: str,
    job_name: str,
    *,
    artifact_url: str,
    workspace: str | None = None,
    files_client: AsyncFilesClient,
) -> tuple[str, TmpDirPath]:
    """
    Download and prepare a result artifact for an HTTP response.

    ``job_name`` remains part of this public helper's signature for compatibility;
    downloads are resolved entirely from the artifact URL.

    Returns:
        A tuple containing:
          - filename (str): The final filename of the artifact (may include .tar.gz extension if compressed)
          - tmp_dir_path (TmpDirPath): Path object pointing to the downloaded artifact
    """
    del job_name
    tmp_dir_path = await download_artifact_from_url(
        artifact_url,
        workspace=workspace,
        files_client=files_client,
    )
    filename = result_name

    if tmp_dir_path.path.is_dir():
        filename = f"{filename}.tar.gz"
        tar_path = tmp_dir_path.tmp_dir / filename
        with tarfile.open(tar_path, "w:gz") as tar:
            tar.add(tmp_dir_path.path, arcname=os.path.basename(tmp_dir_path.path))

        tmp_dir_path.path = tar_path

    return filename, tmp_dir_path
