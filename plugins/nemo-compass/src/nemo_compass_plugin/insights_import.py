# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Import local Compass findings through the typed Compass API."""

from pathlib import Path
from typing import Any

from nemo_compass_plugin.client import CompassClient
from nemo_compass_plugin.contracts.insights import InsightsFileError, load_insights_document
from nemo_compass_plugin.entities import Insight
from nemo_compass_plugin.evidence import merge_evidence
from nemo_compass_plugin.schema import CreateInsightRequest, UpdateInsightRequest
from pydantic import BaseModel, Field, ValidationError


class ImportRecord(BaseModel):
    """Validated import intent; file metadata never overrides the CLI's agent/workspace."""

    source_id: str | None = Field(default=None, min_length=1)
    body: CreateInsightRequest


def load_import_records(path: Path, *, agent: str) -> list[ImportRecord]:
    """Validate the whole file before making any API calls."""
    document = load_insights_document(path, allow_list_root=True)
    if "insights" not in document:
        raise InsightsFileError(f"insights file {path}: expected an `insights` list")
    records = []
    for index, record in enumerate(document["insights"], start=1):
        title = record.get("title", record.get("name"))
        if not isinstance(title, str) or not title.strip():
            raise InsightsFileError(f"insights file {path}: item {index} needs a non-blank `title` or `name`")
        source_id = record.get("compass_id")
        if source_id is None:
            source_id = record.get("id")
        data: dict[str, Any] = {
            "title": title,
            "agent": agent,
            "compass_id": source_id,
            "description": record.get("description"),
        }
        for key in (
            "status",
            "severity",
            "confidence",
            "updated_date",
            "evidence",
            "trace_refs",
            "trace_links",
            "span_refs",
            "span_links",
        ):
            if key in record:
                data[key] = record[key]
        try:
            if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
                raise ValueError("`id` must be a non-blank string")
            if not isinstance(data["description"], str):
                raise ValueError("`description` must be a string")
            records.append(ImportRecord(source_id=source_id, body=CreateInsightRequest.model_validate(data)))
        except (ValidationError, ValueError, TypeError, AttributeError) as exc:
            detail = " ".join(str(exc).split())
            raise InsightsFileError(f"insights file {path}: item {index}: {detail}") from None
    return records


def _match(record: ImportRecord, existing: list[Insight]) -> Insight | None:
    if record.source_id is not None:
        matches = [item for item in existing if item.compass_id == record.source_id or item.id == record.source_id]
    else:
        matches = [item for item in existing if item.title == record.body.title]
    if len(matches) > 1:
        identity = record.source_id if record.source_id is not None else record.body.title
        raise InsightsFileError(
            f"Ambiguous insight {identity!r} for agent {record.body.agent!r}; matches multiple existing or planned insights"
        )
    return matches[0] if matches else None


def import_insights(client: CompassClient, *, workspace: str, agent: str, records: list[ImportRecord]) -> list[Insight]:
    """Sequential, non-atomic upsert, preserving lifecycle state and unioning evidence."""
    if not records:
        return []
    response = client.list_insights(
        workspace=workspace,
        # Matching records to insights never reads the counts, and each costs an Intake request per insight.
        query_params={"agent": agent, "page_size": 100, "sort": "created_at", "include_experiment_count": False},
    )
    # Read every page, including resolved/deleted insights, before choosing identities.
    existing: list[Insight] = [item for item in response.items() if item.agent == agent and item.workspace == workspace]
    # Check both evolving and final identities before the first write. A new
    # source-ID finding can share a title, but must not make a title-only record
    # in this same file ambiguous on reimport. Copies keep planned renames local.
    planned = [item.model_copy(deep=True) for item in existing]
    targets: list[Insight] = []
    for record in records:
        match = _match(record, planned)
        if match is None:
            match = Insight(workspace=workspace, **record.body.model_dump())
            planned.append(match)
        else:
            match.title = record.body.title
        targets.append(match)
    for record, target in zip(records, targets, strict=True):
        final_match = _match(record, planned)
        if record.source_id is None and final_match is not target:
            raise InsightsFileError(
                f"Unstable insight {record.body.title!r} for agent {agent!r}; "
                "a planned rename changes its title-only reimport target"
            )
    results = []
    for record in records:
        match = _match(record, existing)
        if match is None:
            saved = client.create_insight(workspace=workspace, body=record.body).data()
            existing.append(saved)
        else:
            data = record.body.model_dump(exclude_unset=True, exclude={"compass_id", "agent", "status", "evidence"})
            data["evidence"] = merge_evidence(match.evidence, record.body.evidence)
            body = UpdateInsightRequest.model_validate(data)
            saved = client.update_insight(workspace=workspace, insight_id=match.id, body=body).data()
            existing[existing.index(match)] = saved
        results.append(saved)
    return results
