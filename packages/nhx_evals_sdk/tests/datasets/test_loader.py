# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for row limits during dataset loading."""

import gzip
import json
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import pyarrow as pa
import pyarrow.feather as pa_feather
import pyarrow.orc as pa_orc
import pyarrow.parquet as pa_parquet
import pytest
from nhx_evals_sdk import load_dataset, load_dataset_as_dicts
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


def test_full_jsonl_read_keeps_null_fields_on_arrow_bulk_path(tmp_path: Path, mocker: MockerFixture) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"note":"null","nullable":null}\n')
    records = mocker.patch("nhx_evals_sdk.datasets.loader._json_records")

    assert prepare_dataset_rows(path, None, None) == [{"note": "null", "nullable": None}]
    records.assert_not_called()


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz"])
def test_bom_prefixed_leading_null_never_reaches_arrow(tmp_path: Path, suffix: str, mocker: MockerFixture) -> None:
    path = tmp_path / f"data{suffix}"
    content = '  null\n{"x": 1}\n'.encode("utf-8-sig")
    path.write_bytes(gzip.compress(content) if suffix.endswith(".gz") else content)
    # Calling the real reader here can crash the process on PyArrow 24.
    loader_json = mocker.patch("nhx_evals_sdk.datasets.loader.pa_json")

    for limit in (None, 1):
        assert prepare_dataset_rows(path, None, limit) == [{"x": 1}]
    loader_json.read_json.assert_not_called()


@pytest.mark.parametrize("suffix", [".json", ".json.gz"])
def test_limit_keeps_multiline_object_before_other_files(tmp_path: Path, suffix: str) -> None:
    content = b'{\n  "x": 1,\n  "details": {"answer": "yes"}\n}\n'
    (tmp_path / f"a{suffix}").write_bytes(gzip.compress(content) if suffix.endswith(".gz") else content)
    (tmp_path / "b.csv").write_text("x\n2\n")

    assert prepare_dataset_rows(tmp_path, None, 1) == [{"x": 1, "details": {"answer": "yes"}}]


def test_multiline_object_stops_before_invalid_record(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"details": {"x": 1}\n}\ninvalid\n')

    assert prepare_dataset_rows(path, None, 1) == [{"details": {"x": 1}}]


@pytest.mark.parametrize("limit", [None, 2])
def test_nested_closing_brace_does_not_end_a_later_record(tmp_path: Path, limit: int | None) -> None:
    path = tmp_path / "data.jsonl"
    details = {"text": 'escaped " and \\ and brackets }][{'}
    path.write_text('{"x": 1}\n{"x": 2, "details": ' + json.dumps(details) + "\n}\n")

    assert prepare_dataset_rows(path, None, limit) == [{"x": 1, "details": None}, {"x": 2, "details": details}]


def test_large_multiline_object_is_not_reparsed_at_every_nested_brace(tmp_path: Path, mocker: MockerFixture) -> None:
    path = tmp_path / "data.json"
    row = {"messages": [{"metadata": {"turn": i}} for i in range(1_000)]}
    path.write_text(json.dumps(row, indent=2) + "\ninvalid\n")
    loader_json = mocker.patch("nhx_evals_sdk.datasets.loader.json", wraps=json)

    assert prepare_dataset_rows(path, None, 1) == [row]
    assert loader_json.loads.call_count <= 1


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz"])
def test_limit_stops_before_invalid_jsonl(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"data{suffix}"
    content = b'\n{"x": 1}\n  \n{"x": 2}\ninvalid\n'
    path.write_bytes(gzip.compress(content) if suffix.endswith(".gz") else content)

    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": 2}]
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, None)


@pytest.mark.parametrize("invalid", [b'{"x": "\xff"}', b'{"x": "a\nb"}', b'{"x": 1}junk'])
def test_invalid_selected_record_still_skips_the_file(tmp_path: Path, invalid: bytes) -> None:
    (tmp_path / "a.jsonl").write_bytes(invalid)
    (tmp_path / "b.csv").write_text("x\n2\n")
    assert prepare_dataset_rows(tmp_path, None, 1) == prepare_dataset_rows(tmp_path, None, None) == [{"x": 2}]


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
    path.write_text('{"x": 1} {"x": 2}\ninvalid\n')

    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]
    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": 2}]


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


@pytest.mark.parametrize("value", [2, 2**53 + 1, -(2**53 + 1)])
def test_limit_promotes_numbers_in_partial_jsonl_file(tmp_path: Path, value: int) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1.5, "nested": {"values": [1.5]}}\n')
    first = json.dumps({"x": value, "nested": {"values": [value]}})
    (tmp_path / "b.jsonl").write_text(first + '\n{"x": 2.5, "nested": {"values": [2.5]}}\n')

    assert load_dataset(tmp_path, None, max_size=2).equals(load_dataset(tmp_path, None).slice(0, 2))


def test_limit_preserves_timestamp_like_text_in_partial_jsonl_file(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": "unknown", "events": [{"date": "unknown", "score": null}]}\n')
    (tmp_path / "b.jsonl").write_text(
        '{"x": "2025-01-01", "events": [{"date": "2025-01-02", "score": 1}]}\n'
        '{"x": "unknown", "events": [{"date": "unknown", "score": 2}]}\n'
    )

    assert load_dataset(tmp_path, None, max_size=2).equals(load_dataset(tmp_path, None).slice(0, 2))


def test_limit_stops_at_mixed_type_rows_even_when_arrow_cannot_infer_a_schema(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\n{"x": "two"}\ninvalid\n')

    assert prepare_dataset_rows(path, None, 2) == [{"x": 1}, {"x": "two"}]


def test_limit_skips_mixed_type_file_when_another_file_loads(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1}\n{"x": "two"}\n')
    (tmp_path / "b.csv").write_text("x\n3\n4\n5\n")

    assert prepare_dataset_rows(tmp_path, None, None) == [{"x": 3}, {"x": 4}, {"x": 5}]
    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 3}, {"x": 4}]


@pytest.mark.parametrize("non_object", ["null", "[1]", '[{"x": 0}]'])
def test_limit_skips_non_object_jsonl_when_another_file_loads(tmp_path: Path, non_object: str) -> None:
    (tmp_path / "a.jsonl").write_text(non_object + '\n{"x": 1}\n')
    (tmp_path / "b.csv").write_text("x\n2\n3\n")

    assert prepare_dataset_rows(tmp_path, None, None) == [{"x": 2}, {"x": 3}]
    assert prepare_dataset_rows(tmp_path, None, 1) == [{"x": 2}]


def test_limit_counts_nonleading_null_as_an_arrow_row(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_text('{"x": 1}\nnull\n{"x": 3}\n')
    (tmp_path / "b.csv").write_text("x\n4\n5\n")

    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 1}, {"x": None}]
    assert prepare_dataset_rows(tmp_path, None, 3) == prepare_dataset_rows(tmp_path, None, None)[:3]


def test_later_type_conflict_does_not_shift_null_row_in_fallback(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('{"x": 1}\nnull\n{"x": "two"}\n')
    for limit in (None, 2, 3):
        rows = prepare_dataset_rows(path, None, limit)
        assert [row.get("x") for row in rows] == [1, None, "two"][:limit]


@pytest.mark.parametrize("limit", [None, 131_074])
def test_null_at_arrow_block_boundary_is_normalized(tmp_path: Path, limit: int | None, mocker: MockerFixture) -> None:
    # Removing the blank line puts the null record at the start of Arrow's second 1 MiB block.
    # Inspect the bytes before calling native code to avoid a segfault if this regresses.
    path = tmp_path / "data.jsonl"
    block = b'{"x":1}\n' * 131_072
    path.write_bytes(b"\n" + block + b' \tnull\r\n{"x":2}\n')
    loader_json = mocker.patch("nhx_evals_sdk.datasets.loader.pa_json")
    loader_json.read_json.return_value = pa.table({"x": [1]})

    load_file(path, max_size=limit)
    loader_json.read_json.assert_called_once()
    assert loader_json.read_json.call_args.args[0].getvalue() == block + b'{}\n{"x":2}\n'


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
    (tmp_path / "a.jsonl").write_text('{"x": 0.5}\n')
    (tmp_path / f"b{suffix}").write_text('[{"x": 1}\n, {"x": 2.5}\n]')

    assert prepare_dataset_rows(tmp_path, None, 2) == [{"x": 0.5}, {"x": 1.0}]


@pytest.mark.parametrize("limit", [None, 2, 10])
def test_mixed_array_uses_the_same_fallback_and_file_selection(tmp_path: Path, limit: int | None) -> None:
    path = tmp_path / "a.json"
    path.write_text('[{"x": 1}, null, {"x": 2, "answer": "yes"}]')

    assert prepare_dataset_rows(path, None, limit) == [{"x": 1}, {"x": 2, "answer": "yes"}]
    (tmp_path / "b.csv").write_text("x\n3\n4\n")
    assert prepare_dataset_rows(tmp_path, None, limit) == [{"x": 3}, {"x": 4}]


def test_json_array_keeps_fields_first_seen_on_a_later_object(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text('[{"x": 1}, {"x": 2, "answer": "yes"}]')
    expected = [{"x": 1, "answer": None}, {"x": 2, "answer": "yes"}]
    assert prepare_dataset_rows(path, None, 2) == prepare_dataset_rows(path, None, None) == expected


@pytest.mark.parametrize("limit", [None, 1, 2, 3])
def test_conflicting_optional_field_in_one_array_keeps_its_rows(tmp_path: Path, limit: int | None) -> None:
    (tmp_path / "a.json").write_text('[{"x":1},{"x":2,"meta":"ok"},{"x":3,"meta":9}]')
    (tmp_path / "b.csv").write_text("x\n4\n")

    rows = prepare_dataset_rows(tmp_path, None, limit)
    assert [row["x"] for row in rows] == [1, 2, 3, 4][:limit]
    assert [row.get("meta") for row in rows] == [None, "ok", 9, None][:limit]


@pytest.mark.parametrize("limit", [None, 4, 5])
def test_conflicting_optional_fields_preserve_selected_rows(tmp_path: Path, limit: int | None) -> None:
    (tmp_path / "a.json").write_text('[{"x":1},{"x":2,"meta":"ok"}]')
    (tmp_path / "b.json").write_text('[{"x":3},{"x":4,"meta":9}]')
    (tmp_path / "c.jsonl").write_text('{"x":5}\n{"x":6}\n')
    (tmp_path / "d.csv").write_text("x\n7\n")

    rows = prepare_dataset_rows(tmp_path, None, limit)
    assert [row["x"] for row in rows] == list(range(1, 8))[:limit]
    assert [row["meta"] for row in rows] == [None, "ok", None, 9, None, None, None][:limit]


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


@pytest.mark.parametrize("non_object", ["null", "[]", "[1]", '[{"x": 0}]'])
def test_limit_counts_only_json_objects(tmp_path: Path, non_object: str) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text(non_object + '\n{"x": 1}\ninvalid\n')
    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_single_line_array_document_in_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text('[{"x": 1}, {"x": 2}]\n\n')
    assert prepare_dataset_rows(path, None, 1) == [{"x": 1}]


def test_non_object_records_alone_do_not_make_a_dataset(tmp_path: Path) -> None:
    path = tmp_path / "data.jsonl"
    path.write_text("null\n")
    with pytest.raises(DatasetLoadError):
        prepare_dataset_rows(path, None, 1)


def test_empty_objects_still_count_as_rows_across_files(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text("[{}]")
    (tmp_path / "b.json").write_text('[{}, {"x": 3}]')

    assert prepare_dataset_rows(tmp_path, "b.json", 1) == [{}]
    assert prepare_dataset_rows(tmp_path, None, 2) == [{}, {}]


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
