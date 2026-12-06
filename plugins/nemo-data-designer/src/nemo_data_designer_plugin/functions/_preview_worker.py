# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Kept apart from preview: importing DataDesigner loads every seed-reader plugin, which pulls in nltk."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, cast

import data_designer.config as dd
from data_designer.config.utils.io_helpers import serialize_data
from data_designer.interface.data_designer import DataDesigner
from nemo_data_designer_plugin.functions._preview_logs import forward_data_designer_logs
from nemo_data_designer_plugin.functions._types import (
    AnalysisFrame,
    DatasetFrame,
    DatasetMetadataFrame,
    ProcessorOutputFrame,
)
from pydantic import BaseModel


def make_preview_dataset(
    send_frame: Callable[[BaseModel], None],
    data_designer: DataDesigner,
    config_builder: dd.DataDesignerConfigBuilder,
    num_records: int,
) -> None:
    """
    Synchronous function that runs on a worker thread under
    :func:`anyio.to_thread.run_sync`. The Data Designer engine and its
    filesystem readers use sync APIs here; ``send_frame`` is the only bridge
    back to the async request context.
    """
    with forward_data_designer_logs(send_frame):
        preview_results = data_designer.preview(config_builder, num_records=num_records)

    if (dataset_metadata := preview_results.dataset_metadata) is not None:
        send_frame(DatasetMetadataFrame(metadata=dataset_metadata))

    if (dataset := preview_results.dataset) is not None:
        records = cast(list[dict[str, Any]], dataset.to_dict(orient="records"))
        send_frame(DatasetFrame(records=_to_jsonable_records(records)))

    for processor_name, processor_records in (preview_results.processor_artifacts or {}).items():
        send_frame(
            ProcessorOutputFrame(
                processor_name=processor_name,
                records=_to_jsonable_records(processor_records),
            )
        )

    if (analysis := preview_results.analysis) is not None:
        send_frame(AnalysisFrame(analysis=analysis))


def _to_jsonable_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], json.loads(serialize_data(records)))
