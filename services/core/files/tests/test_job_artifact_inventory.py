# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entities.types import Entity
from nhx.common.entities.client import EntityClient
from nhx.common.files.storage_config import LocalStorageConfig, S3StorageConfig
from nhx.core.files.app.backends.base import FileInfo
from nhx.core.files.app.backends.factory import StorageConfig
from nhx.core.files.app.job_artifact_inventory import build_job_artifact_inventory

_NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _entity(entity_type: str, entity_id: str, workspace: str, name: str, data: dict[str, object]) -> Entity:
    return Entity(
        entity_type=entity_type,
        id=entity_id,
        workspace=workspace,
        name=name,
        data=data,
        created_at=_NOW,
        updated_at=_NOW,
        db_version=1,
    )


def _fileset(fileset_id: str, workspace: str, name: str, storage: StorageConfig) -> Entity:
    return _entity(
        "fileset", fileset_id, workspace, name, {"purpose": "generic", "storage": storage.model_dump(mode="json")}
    )


def _job(
    job_id: str,
    workspace: str,
    name: str,
    fileset: str,
    *,
    fileset_id: str | None = None,
    output_location: str | None = None,
) -> Entity:
    return _entity(
        "platform_job",
        job_id,
        workspace,
        name,
        {"fileset": fileset, "fileset_id": fileset_id, "output_location": output_location},
    )


@asynccontextmanager
async def _entities_client(filesets: list[Entity], jobs: list[Entity]) -> AsyncIterator[EntityClient]:
    rows = {"fileset": filesets, "platform_job": jobs}

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = "/apis/entities/v2/workspaces/-/entities/"
        assert request.url.path.startswith(path)
        records = rows[request.url.path.removeprefix(path)]
        page = int(request.url.params["page"])
        page_size = 2
        page_records = records[(page - 1) * page_size : page * page_size]
        return httpx.Response(
            200,
            json={
                "data": [entity.model_dump(mode="json") for entity in page_records],
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "current_page_size": len(page_records),
                    "total_pages": (len(records) + page_size - 1) // page_size,
                    "total_results": len(records),
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        yield EntityClient(AsyncEntitiesClient(base_url="http://test", http_client=http))


async def test_managed_job_totals_across_pages_use_exact_scopes_and_job_ids(tmp_path: Path) -> None:
    storage = LocalStorageConfig(path=str(tmp_path))
    filesets = [
        _fileset(
            "fs-one-output",
            "one",
            "output",
            storage.copy_config("filesets/one/output").model_copy(update={"write_buffer_size": 4096}),
        ),
        _fileset("fs-two-output", "two", "output", storage.copy_config("filesets/two/output")),
        _fileset("fs-two-empty", "two", "empty", storage.copy_config("filesets/two/empty")),
    ]
    jobs = [
        _job("job-one-dedicated", "one", "dedicated", "output", fileset_id="fs-one-output"),
        _job("job-one-run", "one", "run", "output", output_location="output"),
        _job("job-two-run", "two", "run", "output", output_location="output"),
        _job("job-two-empty", "two", "empty", "empty", fileset_id="fs-two-empty"),
    ]
    async with _entities_client(filesets, jobs) as entities:
        inventory = await build_job_artifact_inventory(entities, storage)

    for path, size in (
        ("one/output/results/model.bin", 7),
        ("one/output/jobs/run/results/data.bin", 11),
        ("one/output/jobs/run/logs/run.parquet", 3),
        ("one/output/jobs/run-older/model.bin", 13),
        ("two/output/jobs/run/results/report.bin", 19),
        ("two/output/jobs/run-other/data.bin", 23),
        ("two/output/readme.txt", 29),
    ):
        inventory.add_file(FileInfo(path=path, size=size))

    assert {(sample.workspace, sample.job_id): sample.retained_bytes for sample in inventory.samples()} == {
        ("one", "job-one-dedicated"): 20,
        ("one", "job-one-run"): 14,
        ("two", "job-two-run"): 19,
        ("two", "job-two-empty"): 0,
    }


async def test_unverified_job_scopes_are_absent_even_if_managed_paths_still_contain_files(tmp_path: Path) -> None:
    storage = LocalStorageConfig(path=str(tmp_path))
    filesets = [
        _fileset("fs-current", "one", "replaced", storage.copy_config("filesets/one/replaced")),
        _fileset("fs-legacy", "one", "legacy", storage.copy_config("filesets/one/legacy")),
        _fileset("fs-other-workspace", "two", "replaced", storage.copy_config("filesets/two/replaced")),
        _fileset(
            "fs-external", "one", "external", S3StorageConfig(bucket="external", region="us-east-1", use_sdk_auth=True)
        ),
        _fileset("fs-alias", "one", "alias", storage.copy_config("filesets/one/current")),
    ]
    jobs = [
        _job("job-stale", "one", "stale", "replaced", fileset_id="fs-deleted"),
        _job("job-other-workspace", "one", "other-workspace", "replaced", fileset_id="fs-other-workspace"),
        _job("job-legacy", "one", "legacy", "legacy"),
        _job("job-external", "one", "external", "external", output_location="external"),
        _job("job-alias", "one", "alias", "alias", fileset_id="fs-alias"),
    ]
    async with _entities_client(filesets, jobs) as entities:
        inventory = await build_job_artifact_inventory(entities, storage)

    for path in (
        "one/replaced/data.bin",
        "one/legacy/data.bin",
        "one/external/jobs/external/data.bin",
        "one/alias/data.bin",
    ):
        inventory.add_file(FileInfo(path=path, size=31))

    assert list(inventory.samples()) == []
