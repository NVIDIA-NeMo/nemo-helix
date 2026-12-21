# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Locally-loaded job results for the Anonymizer plugin SDK."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
from anonymizer.engine.rewrite.rewrite_generation import restore_empty_skipped_span_label_counts
from nemo_anonymizer_plugin.sdk.display import DisplayRecordMixin, set_original_text_column
from nemo_anonymizer_plugin.sdk.errors import AnonymizerClientError

JSON_COLUMNS_METADATA_KEY = "json_encoded_columns"


def _read_arrow_backed_parquet(path: Path) -> pd.DataFrame:
    # pyarrow 24's to_pandas(types_mapper=ArrowDtype) corrupts deeply nested structs such as
    # the trace's _augmentation_detection_result, so wrap each column instead.
    table = pq.read_table(path)
    return pd.DataFrame(
        {name: pd.arrays.ArrowExtensionArray(table.column(name)) for name in table.column_names},
        columns=table.column_names,
    )


class AnonymizerJobResults(DisplayRecordMixin):
    """View into the artifacts saved by an Anonymizer run job.

    Layout (under ``artifacts/``):

      dataset.parquet          — user-facing dataframe (replace/rewrite output)
      trace.parquet            — internal trace dataframe with detection details
      failed_records.json      — records that failed during the pipeline
    """

    def __init__(self, artifacts_dir: Path):
        self._artifacts_dir = Path(artifacts_dir)
        self._display_cycle_index = 0

    def load_dataset(self) -> pd.DataFrame:
        path = self._artifacts_dir / "dataset.parquet"
        if not path.exists():
            raise AnonymizerClientError(f"Dataset artifact not found: {path}")
        return self._decode_json_columns(_read_arrow_backed_parquet(path), "dataset")

    def load_trace(self) -> pd.DataFrame:
        path = self._artifacts_dir / "trace.parquet"
        if not path.exists():
            raise AnonymizerClientError(f"Trace artifact not found: {path}")
        trace = self._decode_json_columns(_read_arrow_backed_parquet(path), "trace")
        # The run task JSON-encodes the nested ``skipped_span_label_counts`` mapping so
        # an all-empty one stays writable as Parquet. Decode it with the upstream helper
        # so callers always see the dict that ``ReplacementApplication`` documents.
        restore_empty_skipped_span_label_counts(trace)
        set_original_text_column(trace, self._load_metadata().get("original_text_column"))
        return trace

    def load_failed_records(self) -> list[dict]:
        path = self._artifacts_dir / "failed_records.json"
        if not path.exists():
            return []
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as exc:
            raise AnonymizerClientError(f"Invalid failed_records artifact: {path}") from exc

    def _display_trace_dataframe(self) -> pd.DataFrame:
        return self.load_trace()

    def _decode_json_columns(self, frame: pd.DataFrame, artifact: str) -> pd.DataFrame:
        encoded = self._read_metadata().get(JSON_COLUMNS_METADATA_KEY)
        columns = encoded.get(artifact, []) if isinstance(encoded, dict) else []
        for column in columns:
            if column in frame.columns:
                frame[column] = pd.Series(
                    [None if pd.isna(value) else json.loads(value) for value in frame[column]],
                    index=frame.index,
                    dtype=object,
                )
        return frame

    def _load_metadata(self) -> dict[str, str]:
        return {str(key): value for key, value in self._read_metadata().items() if isinstance(value, str)}

    def _read_metadata(self) -> dict[str, object]:
        path = self._artifacts_dir / "metadata.json"
        if not path.exists():
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except json.JSONDecodeError as exc:
            raise AnonymizerClientError(f"Invalid metadata artifact: {path}") from exc
        if not isinstance(raw, dict):
            raise AnonymizerClientError(f"Invalid metadata artifact: {path}")
        return raw
