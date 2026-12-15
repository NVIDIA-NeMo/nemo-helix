# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for row limits during dataset loading."""

import gzip
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import pyarrow as pa
import pyarrow.feather as pa_feather
import pyarrow.orc as pa_orc
import pyarrow.parquet as pa_parquet
import pytest
from nhx_evals_sdk import load_dataset_as_dicts
from nhx_evals_sdk.datasets.loader import DatasetLoadError, load_file, normalize_dataset, prepare_dataset_rows
from nhx_evals_sdk.values.datasets import DatasetInput, DatasetRows
from pytest_mock import MockerFixture


def test_two_argument_loaders_default_to_all_rows(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n{"x": 2}\n')

    assert load_dataset_as_dicts(tmp_path, path.name) == [{"x": 1}, {"x": 2}]
    assert normalize_dataset(path, None) == [{"x": 1}, {"x": 2}]


def test_limit_counts_first_jsonl_object_with_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n{"x": 2}\n', encoding="utf-8-sig")

    assert load_dataset_as_dicts(tmp_path, path.name, max_size=1) == [{"x": 1}]


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz"])
def test_limit_stops_before_invalid_jsonl(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"data{suffix}"
    content = b'\n{"x": 1}\n  \n{"x": 2}\ninvalid\n'
    path.write_bytes(gzip.compress(content) if suffix.endswith(".gz") else content)

    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": 2}]
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, None)


def test_limit_reads_only_requested_gzip_lines(tmp_path: Path, mocker: MockerFixture) -> None:
    path = tmp_path / "data.jsonl.gz"
    first = b'{"x": 1}\n'
    path.write_bytes(gzip.compress(first + b'{"x": 2}\n'))

    with gzip.open(path, "rb") as stream:
        loader_gzip = mocker.patch("nhx_evals_sdk.datasets.loader.gzip")
        loader_gzip.open.return_value = nullcontext(stream)
        assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]
        assert stream.tell() == len(first)


def test_corrupt_gzip_is_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # Gzip header followed by a reserved DEFLATE block type.
    (tmp_path / "a.jsonl.gz").write_bytes(gzip.compress(b"")[:10] + b"\x07")
    (tmp_path / "b.jsonl").write_text('{"x": 2}\n')

    assert prepare_dataset_rows(tmp_path, None, 1) == [{"x": 2}]
    assert "Failed to load file" in caplog.messages


def test_limit_bounds_arrow_rows_even_for_multiple_objects_per_line(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1} {"x": 2}\n')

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


def test_limit_keeps_inferred_types_and_missing_fields_in_selected_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"date": "2025-01-01"}\n{"date": "2025-01-02", "answer": "yes"}\n')

    assert prepare_dataset_rows(path, None, 2) == prepare_dataset_rows(path, None, None)


def test_limit_keeps_schema_promotion_across_selected_files(tmp_path: Path) -> None:
    (tmp_path / "a.csv").write_text("x,y\n1,2\n")
    (tmp_path / "b.jsonl").write_text('{"x": 3, "z": 4}\n{"x": 5, "z": 6}\n')

    assert prepare_dataset_rows(tmp_path, None, 2) == prepare_dataset_rows(tmp_path, None, None)[:2]


def test_limit_stops_at_mixed_type_rows_even_when_arrow_cannot_infer_a_schema(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n{"x": "two"}\ninvalid\n')

    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": "two"}]


def test_limit_skips_mixed_type_file_when_another_file_loads(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1}\n{"x": "two"}\n')
    (tmp_path / "b.csv").write_text("x\n3\n4\n5\n")

    assert prepare_dataset_rows(tmp_path, None, None) == [{"x": 3}, {"x": 4}, {"x": 5}]
    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 3}, {"x": 4}]


@pytest.mark.parametrize("non_object", ["null", "[1]"])
def test_limit_skips_non_object_jsonl_when_another_file_loads(tmp_path: Path, non_object: str) -> None:
    (tmp_path / "a.jsonl").write_text(non_object + '\n{"x": 1}\n')
    (tmp_path / "b.csv").write_text("x\n2\n3\n")

    assert prepare_dataset_rows(tmp_path, None, None) == [{"x": 2}, {"x": 3}]
    assert prepare_dataset_rows(tmp_path, None, 1) == [{"x": 2}]


def test_python_fallback_shares_the_limit_across_files(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1}\n{"x": "two"}\n')
    (tmp_path / "b.jsonl").write_text('{"x": 3}\n{"x": "four"}\n')

    assert prepare_dataset_rows(tmp_path, None, 3) == [{"x": 1}, {"x": "two"}, {"x": 3}]


def test_unread_rows_cannot_add_fields_to_the_sample(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n{"x": 2, "later": 3}\n')

    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]
    assert prepare_dataset_rows(path, None, None)[0] == {"x": 1, "later": None}


@pytest.mark.parametrize("limit", [0, -1])
def test_file_loaders_reject_nonpositive_limits(tmp_path: Path, limit: int) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n')

    with pytest.raises(ValueError, match="max_size"):
        prepare_dataset_rows(path, None, limit)
    with pytest.raises(ValueError, match="max_size"):
        load_file(path, max_size=limit)


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_limit_slices_json_array(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"data{suffix}"
    path.write_text('[{"x": 1}\n, {"x": 2}\n]')

    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_json_document_must_be_a_valid_array_even_with_a_limit(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text('[{"x": 1}]\ninvalid')
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, 1)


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


@pytest.mark.parametrize("non_object", ["null", "[]", "[1]"])
def test_limit_counts_only_json_objects(tmp_path: Path, non_object: str) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text(non_object + '\n{"x": 1}\ninvalid\n')
    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_non_object_records_alone_do_not_make_a_dataset(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text("null\n")
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, 1)


def test_empty_object_in_an_array_still_counts_as_a_row(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text('[{}, {"x": 2}]')

    assert prepare_dataset_rows(path, None, 1) == [{}]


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
    assert "Failed to load file" in caplog.messages
    with pytest.raises(DatasetLoadError, match="No data could be loaded"):
        prepare_dataset_rows(tmp_path, "[ab].*", 2)


@pytest.mark.parametrize(
    "dataset",
    [[{"x": 1}, {"x": 2}], DatasetRows(rows=[{"x": 1}, {"x": 2}]), pa.table({"x": [1, 2]})],
)
def test_materialized_inputs_still_slice(dataset: DatasetInput) -> None:
    assert prepare_dataset_rows(dataset, None, 1) == [{"x": 1}]
    assert prepare_dataset_rows(dataset, None, None) == [{"x": 1}, {"x": 2}]
