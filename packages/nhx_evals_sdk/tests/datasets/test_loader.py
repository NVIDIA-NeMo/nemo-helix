# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for row limits during dataset loading."""

import gzip
from collections.abc import Callable
from pathlib import Path

import pyarrow as pa
import pyarrow.feather as pa_feather
import pyarrow.orc as pa_orc
import pyarrow.parquet as pa_parquet
import pytest
from nhx_evals_sdk.datasets.loader import DatasetLoadError, prepare_dataset_rows
from nhx_evals_sdk.values.datasets import DatasetInput, DatasetRows
from pytest_mock import MockerFixture


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz"])
def test_limit_stops_before_invalid_jsonl(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"data{suffix}"
    content = b'\n{"x": 1}\n  \n{"x": 2}\ninvalid\n'
    path.write_bytes(gzip.compress(content) if suffix.endswith(".gz") else content)

    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": 2}]
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, None)


def test_limit_does_not_decompress_the_rest_of_the_file(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl.gz"
    # A full read would reach the missing gzip trailer and raise EOFError.
    path.write_bytes(gzip.compress(b'{"x": 1}\n' * 10000)[:-8])

    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_directory_limit_stops_before_opening_later_files(tmp_path: Path, mocker: MockerFixture) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1}\n')
    (tmp_path / "b.csv").write_text("x\n2\n3\n")
    last = tmp_path / "c.jsonl.gz"
    last.write_bytes(gzip.compress(b'{"x": 4}\n'))
    loader_gzip = mocker.patch("nhx_evals_sdk.datasets.loader.gzip", wraps=gzip)

    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 1}, {"x": 2}]
    loader_gzip.open.assert_not_called()
    assert prepare_dataset_rows(tmp_path, None, None) == [{"x": 1}, {"x": 2}, {"x": 3}, {"x": 4}]
    loader_gzip.open.assert_called_once_with(last, "rb")


def test_remaining_limit_applies_to_next_jsonl_file(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text('  [\n{"x": 1}\n]')
    (tmp_path / "b.jsonl").write_text('{"x": 2}\ninvalid\n')

    assert prepare_dataset_rows(tmp_path / "*.json*", None, 2) == [{"x": 1}, {"x": 2}]


def test_limit_slices_json_array(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text('[\n{"x": 1},\n{"x": 2}\n]')

    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_unlimited_jsonl_keeps_python_fallback(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "data.jsonl"
    # Arrow cannot infer a single type for this column.
    path.write_text('{"x": 1}\n{"x": "two"}\n')

    assert prepare_dataset_rows(path, None, None) == [{"x": 1}, {"x": "two"}]
    assert "Falling back to Python JSON loader" in caplog.text


@pytest.mark.parametrize("limit", [None, 2])
def test_empty_array_is_valid_but_missing_json_rows_raise(tmp_path: Path, limit: int | None) -> None:
    path = tmp_path / "data.json"
    path.write_text("[]")
    assert prepare_dataset_rows(path, None, limit) == []

    path.write_text("")
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, limit)


def test_limit_counts_only_json_objects(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('null\n{"x": 1}\ninvalid\n')
    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]

    path.write_text("null\n")
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, 1)


@pytest.mark.parametrize(
    ("suffix", "write_table"),
    [
        (".parquet", pa_parquet.write_table),
        (".feather", pa_feather.write_feather),
        (".arrow", pa_feather.write_feather),
        (".orc", pa_orc.write_table),
    ],
)
def test_limit_slices_columnar_file_to_remaining_rows(
    tmp_path: Path, suffix: str, write_table: Callable[[pa.Table, Path], None]
) -> None:
    (tmp_path / "a.csv").write_text("x\n1\n")
    write_table(pa.table({"x": [2, 3]}), tmp_path / f"b{suffix}")

    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 1}, {"x": 2}]


def test_skipped_files_do_not_count_toward_limit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "a.txt").write_text("unsupported")
    (tmp_path / "b.jsonl").write_text('{"x": 1}\ninvalid\n')
    (tmp_path / "c.jsonl").write_text('{"x": 2}\n{"x": 3}\n')

    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 2}, {"x": 3}]
    assert caplog.messages == ["Failed to load file"]
    with pytest.raises(DatasetLoadError, match="No data could be loaded"):
        prepare_dataset_rows(tmp_path, "[ab].*", 2)


@pytest.mark.parametrize(
    "dataset",
    [[{"x": 1}, {"x": 2}], DatasetRows(rows=[{"x": 1}, {"x": 2}]), pa.table({"x": [1, 2]})],
)
def test_materialized_inputs_still_slice(dataset: DatasetInput) -> None:
    assert prepare_dataset_rows(dataset, None, 1) == [{"x": 1}]
    assert prepare_dataset_rows(dataset, None, None) == [{"x": 1}, {"x": 2}]
