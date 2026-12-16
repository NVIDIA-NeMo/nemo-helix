# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Dataset loader module for evals SDK runtime."""

import gzip
import io
import json
import logging
import re
from codecs import BOM_UTF8
from collections.abc import Iterable, Iterator, Sequence
from itertools import chain, islice
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.csv as pa_csv
import pyarrow.feather as pa_feather
import pyarrow.json as pa_json
import pyarrow.parquet as pa_parquet

from nhx_evals_sdk.values.datasets import DatasetInput, DatasetRows

_log = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {
    ".json",
    ".jsonl",
    ".csv",
    ".parquet",
    ".feather",
    ".arrow",
    ".orc",
}

COMPRESSION_EXTENSIONS = {".gz", ".gzip"}


class DatasetLoadError(Exception):
    """Raised when a dataset cannot be loaded."""


def rows_from_dataset(dataset: DatasetInput) -> list[dict[str, Any]]:
    """Convert supported dataset containers into a list of row dictionaries.

    Args:
        dataset: Materialized dataset payload or container to normalize.

    Returns:
        The dataset rows as plain dictionaries.

    Raises:
        TypeError: If the dataset container type is unsupported.
    """
    if isinstance(dataset, DatasetRows):
        return dataset.rows
    if isinstance(dataset, list):
        return dataset
    if isinstance(dataset, pa.Table):
        return dataset.to_pylist()
    raise TypeError(f"Unsupported dataset type: {type(dataset).__name__}")


def normalize_dataset(
    dataset: DatasetInput | str | Path,
    pattern: str | None,
    max_size: int | None = None,
) -> DatasetInput:
    """Normalize dataset inputs into an in-memory evaluation payload.

    Args:
        dataset: Dataset input accepted by evaluator execution.
        pattern: Optional file selector used when ``dataset`` points to a directory.
        max_size: Maximum rows to load from files. In-memory inputs pass through unchanged.

    Returns:
        A materialized dataset payload suitable for row extraction.

    Raises:
        TypeError: If the dataset input type is unsupported.
        FileNotFoundError: If the provided dataset path does not exist.
        ValueError: If ``pattern`` is used with a file path instead of a directory.
    """
    if isinstance(dataset, (DatasetRows, pa.Table, list)):
        return dataset
    if not isinstance(dataset, (str, Path)):
        raise TypeError(f"Unsupported dataset type: {type(dataset).__name__}")

    path = Path(dataset)
    if not path.exists():
        if pattern is None and is_glob_pattern(str(path)):
            base_path, path_pattern = split_glob_path(path)
            return load_dataset_as_dicts(base_path, path_pattern, max_size)
        raise FileNotFoundError(f"Dataset path does not exist: {path}")

    if path.is_dir():
        return load_dataset_as_dicts(path, pattern, max_size)

    if pattern is not None:
        raise ValueError("pattern can only be used when dataset points to a directory")

    return load_dataset_as_dicts(path.parent, path.name, max_size)


def prepare_dataset_rows(
    dataset: DatasetInput | str | Path,
    pattern: str | None,
    max_size: int | None,
) -> list[dict[str, Any]]:
    """Materialize one dataset input into row dictionaries with optional truncation.

    Args:
        dataset: Dataset input accepted by evaluator execution.
        pattern: Optional file selector used when ``dataset`` points to a directory.
        max_size: Maximum number of rows to load, or ``None`` for all rows.

    Returns:
        The prepared row dictionaries used by local metric execution.
    """
    rows = rows_from_dataset(normalize_dataset(dataset, pattern, max_size))
    return rows if max_size is None else rows[:max_size]


def is_glob_pattern(pattern: str) -> bool:
    """Check whether a file pattern contains glob metacharacters.

    Args:
        pattern: User-provided file selector.

    Returns:
        ``True`` when ``pattern`` should be interpreted as a glob.
    """
    glob_chars = {"*", "?", "[", "]"}
    return any(c in pattern for c in glob_chars)


def split_glob_path(path: Path) -> tuple[Path, str]:
    """Split a glob path into a concrete base directory and relative glob pattern.

    Args:
        path: File path that contains at least one glob metacharacter.

    Returns:
        A base directory before the first glob segment and the remaining relative
        glob pattern.

    Raises:
        ValueError: If ``path`` does not contain glob metacharacters.
    """
    parts = path.parts
    for index, part in enumerate(parts):
        if is_glob_pattern(part):
            if index == 0:
                base_path = Path(path.anchor) if path.is_absolute() else Path(".")
            else:
                base_path = Path(*parts[:index])
            return base_path, str(Path(*parts[index:]))
    raise ValueError(f"Path does not contain a glob pattern: {path}")


def discover_files(base_path: Path, pattern: str | None) -> list[Path]:
    """Resolve dataset files under a base path.

    Args:
        base_path: Directory that contains dataset files.
        pattern: Optional explicit file name or glob pattern.

    Returns:
        List of discovered files, sorted by path.

    Raises:
        DatasetLoadError: If files cannot be found or selected paths are invalid.
    """
    if not base_path.exists():
        raise DatasetLoadError(f"Dataset directory not found: {base_path}")

    if pattern is None:
        files = sorted(f for f in base_path.rglob("*") if f.is_file())
        if not files:
            raise DatasetLoadError(f"No files found in {base_path}")
        return files

    file_path = base_path / pattern
    if file_path.exists():
        if not file_path.is_file():
            raise DatasetLoadError(f"Path is not a file: {file_path}")
        return [file_path]

    if is_glob_pattern(pattern):
        files = sorted(base_path.glob(pattern))
        if not files:
            raise DatasetLoadError(f"No files found matching pattern '{pattern}' in {base_path}")
        return [f for f in files if f.is_file()]

    raise DatasetLoadError(f"File not found: {file_path}")


def _discover_files(base_path: Path, pattern: str | None) -> list[Path]:
    """Backward-compatible alias for :func:`discover_files`."""
    return discover_files(base_path, pattern)


def _get_file_format(path: Path) -> str | None:
    """Infer logical dataset format from a file path.

    For compressed paths such as ``data.jsonl.gz``, this function inspects the
    extension before the compression suffix.

    Args:
        path: Candidate dataset file path.

    Returns:
        Supported data extension (for example ``.jsonl``), or ``None``.
    """
    suffixes = path.suffixes
    if suffixes and suffixes[-1].lower() in COMPRESSION_EXTENSIONS:
        if len(suffixes) < 2:
            return None
        data_ext = suffixes[-2].lower()
    else:
        data_ext = path.suffix.lower() if path.suffix else None

    if data_ext in SUPPORTED_EXTENSIONS:
        return data_ext
    return None


def _is_compressed(path: Path) -> bool:
    """Check whether a file path uses a supported gzip extension.

    Args:
        path: Candidate dataset file path.

    Returns:
        ``True`` when the file suffix indicates gzip compression.
    """
    return path.suffix.lower() in COMPRESSION_EXTENSIONS


def _load_content(source: Path | io.BytesIO, file_format: str) -> pa.Table:
    """Load tabular content for a known file format.

    Args:
        source: File path or in-memory bytes buffer.
        file_format: Normalized format extension returned by ``_get_file_format``.

    Returns:
        Parsed table for the given input format.

    Raises:
        ValueError: If the format is not supported.
    """
    if file_format == ".csv":
        return pa_csv.read_csv(source)
    if file_format == ".parquet":
        return pa_parquet.read_table(source)
    if file_format in (".feather", ".arrow"):
        return pa_feather.read_table(source)
    if file_format == ".orc":
        import pyarrow.orc as pa_orc

        return pa_orc.read_table(source)
    raise ValueError(f"Unsupported format: {file_format}")


def load_file(path: Path, *, max_size: int | None = None) -> pa.Table | None:
    """Load one file into a table, returning ``None`` for skipped/failed files.

    Args:
        path: Dataset file path.
        max_size: Maximum rows to retain. Only JSONL supports stopping within a file.

    Returns:
        Parsed table, or ``None`` when format is unsupported or parsing fails.
    """
    table, _ = _load_file(path, max_size=max_size)
    return table


def _load_file(
    path: Path, *, max_size: int | None = None, previous_tables: Sequence[pa.Table] = ()
) -> tuple[pa.Table | None, list[dict] | None]:
    if max_size is not None and max_size < 1:
        raise ValueError("max_size must be positive or None")
    file_format = _get_file_format(path)
    if file_format is None:
        _log.debug("Skipping unsupported file format", extra={"path": str(path)})
        return None, None

    raw_rows = None
    try:
        if file_format in {".json", ".jsonl"}:
            prefix = _read_json_prefix(path, max_size)
            if isinstance(prefix, list):
                try:
                    table = _json_array_table(prefix, max_size)
                except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
                    # Preserve files accepted by the original first-row schema. Keep
                    # later fields with incompatible types for dictionary callers.
                    table = pa.Table.from_pylist(prefix)
                    if not table.num_columns:
                        table = pa.Table.from_struct_array(pa.nulls(len(prefix), pa.struct([])))
                    raw_rows = prefix if max_size is None else prefix[:max_size]
            else:
                table = pa_json.read_json(prefix)
                table.validate(full=True)  # Reject invalid UTF-8 before merging files.
                if previous_tables and max_size is not None and table.num_rows == max_size:
                    table = _match_json_schema(prefix, table, previous_tables)
        elif _is_compressed(path):
            with gzip.open(path, "rb") as gz_file:
                content = gz_file.read()
            table = _load_content(io.BytesIO(content), file_format)
        else:
            table = _load_content(path, file_format)
        if max_size is not None and table.num_rows > max_size:
            table = table.slice(0, max_size)
        return table, raw_rows
    except Exception as e:  # pragma: no cover - defensive logging path
        _log.warning("Failed to load file", extra={"path": str(path), "error": str(e)})
        return None, None


def _json_array_table(rows: list, max_size: int | None) -> pa.Table:
    """Infer types across the whole document, including keys absent from its first row."""
    if not rows:
        return pa.table({})
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Expected an array of JSON objects")
    table = pa.Table.from_struct_array(pa.array(rows))
    if max_size is not None and max_size < len(rows):
        keys = dict.fromkeys(key for row in islice(rows, max_size) for key in row)
        return table.slice(0, max_size).select(list(keys))
    return table


def _json_type_hints(inferred: pa.DataType, previous: pa.DataType) -> pa.DataType | None:
    """Recover types that a short JSONL prefix can infer too narrowly."""
    if inferred == previous:
        return None
    if pa.types.is_timestamp(inferred) and pa.types.is_string(previous):
        return previous
    if pa.types.is_integer(inferred) and pa.types.is_float64(previous):
        return previous
    if isinstance(inferred, pa.ListType) and isinstance(previous, pa.ListType):
        item = _json_type_hints(inferred.value_type, previous.value_type)
        return pa.list_(item) if item is not None else None
    if isinstance(inferred, pa.StructType) and isinstance(previous, pa.StructType):
        fields = []
        for field in inferred:
            index = previous.get_field_index(field.name)
            if index != -1:
                hint = _json_type_hints(field.type, previous[index].type)
                if hint is not None:
                    fields.append(pa.field(field.name, hint))
        return pa.struct(fields) if fields else None
    return None


def _match_json_schema(prefix: io.BytesIO, table: pa.Table, previous_tables: Sequence[pa.Table]) -> pa.Table:
    """Reparse only the buffered prefix when it conflicts with previously loaded columns."""
    try:
        previous = pa.unify_schemas([t.schema for t in previous_tables])
    except pa.ArrowTypeError:
        # Incompatible earlier files provide no common schema for this prefix.
        return table
    hints = _json_type_hints(pa.struct(table.schema), pa.struct(previous))
    if hints is None:
        return table
    # Reading the original tokens preserves date spellings and uses Arrow's JSON
    # conversion for integers too large for a safe int64-to-double table cast.
    prefix.seek(0)
    options = pa_json.ParseOptions(explicit_schema=pa.schema(hints), unexpected_field_behavior="infer")
    return pa_json.read_json(prefix, parse_options=options)


def load_dataset(base_path: Path, pattern: str | None, *, max_size: int | None = None) -> pa.Table:
    """Load matching dataset files and concatenate them into one table.

    Args:
        base_path: Directory containing dataset files.
        pattern: Optional file name or glob pattern.
        max_size: Maximum rows across all successfully loaded files.

    Returns:
        Single table containing rows from all successfully loaded files.

    Raises:
        DatasetLoadError: If no files are discovered or no data can be loaded.
        pa.ArrowTypeError: If the files have incompatible column types.
    """
    tables, _ = _load_tables(base_path, pattern, max_size)
    return _concat_tables(tables)


def _load_tables(
    base_path: Path, pattern: str | None, max_size: int | None
) -> tuple[list[pa.Table], dict[int, list[dict]]]:
    if max_size is not None and max_size < 1:
        raise ValueError("max_size must be positive or None")
    files = discover_files(base_path, pattern)

    tables: list[pa.Table] = []
    raw_arrays: dict[int, list[dict]] = {}
    remaining = max_size
    for file_path in files:
        if remaining == 0:
            break
        table, raw_rows = _load_file(file_path, max_size=remaining, previous_tables=tables)
        if table is not None:
            if raw_rows is not None:
                raw_arrays[len(tables)] = raw_rows
            tables.append(table)
            if remaining is not None:
                remaining -= table.num_rows
            _log.debug("Loaded file", extra={"file": file_path.name, "rows": table.num_rows})

    if not tables:
        raise DatasetLoadError(f"No data could be loaded from {base_path} (pattern: {pattern})")
    return tables, raw_arrays


def _concat_tables(tables: list[pa.Table]) -> pa.Table:
    if len(tables) == 1:
        return tables[0]
    if not any(table.num_columns for table in tables):
        # concat_tables drops the row count when every selected object is empty.
        batches = [batch for table in tables for batch in table.to_batches()]
        return pa.Table.from_batches(batches, schema=tables[0].schema)
    return pa.concat_tables(tables, promote_options="default")


def load_dataset_as_dicts(base_path: Path, pattern: str | None, max_size: int | None = None) -> list[dict]:
    """Load a dataset and return rows as dictionaries.

    Arrow infers the schema from the rows and files read. Later records can
    introduce fields, change inferred types, or make a file fail in a full run.

    Args:
        base_path: Directory containing dataset files.
        pattern: Optional file name or glob pattern.
        max_size: Maximum number of rows to load, or ``None`` for all rows.

    Returns:
        List of row dictionaries ready for metric execution.
    """
    try:
        tables, raw_arrays = _load_tables(base_path, pattern, max_size)
    except DatasetLoadError as e:
        rows = _load_json_from_fileset_path_as_dicts_fallback(Path(base_path), pattern, max_size)
        if rows:
            _log.warning(
                "Falling back to Python JSON loader for dataset path due to pyarrow parsing failure",
                extra={"base_path": str(base_path), "pattern": pattern, "rows": len(rows), "error": str(e)},
            )
            return rows
        raise

    if not raw_arrays:
        try:
            return _concat_tables(tables).to_pylist()
        except pa.ArrowTypeError:
            pass  # Dictionaries can retain incompatible column types across files.

    defaults = dict.fromkeys(name for table in tables for name in table.column_names)
    defaults.update(dict.fromkeys(key for array in raw_arrays.values() for row in array for key in row))
    return [defaults | row for i, table in enumerate(tables) for row in (raw_arrays.get(i) or table.to_pylist())]


# A string can contain brackets and escaped quotes, but never a literal newline.
# Match it as one token so only structural brackets affect record boundaries.
_JSON_TOKENS = re.compile(rb'"(?:[^"\\]++|\\.)*+"|["\[\]{}]')
_NEXT_RECORD = re.compile(rb"[ \t\r]*(?:[{\[]|null\b)")


def _json_records(lines: Iterable[bytes]) -> Iterator[bytes]:
    """Frame objects and arrays in one pass. The JSON readers validate their contents."""
    parts: list[bytes] = []
    depth = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        # Common case: one flat object. A nested or quoted brace takes the general path.
        if not depth and line.startswith(b"{") and line.endswith(b"}") and line.count(b"{") == line.count(b"}") == 1:
            yield line
            continue

        start = 0
        for token in _JSON_TOKENS.finditer(line):
            char = line[token.start()]
            if char == ord('"'):
                if token.end() == token.start() + 1:
                    raise ValueError("Unterminated JSON string")
                continue
            if char in b"[{":
                depth += 1
                continue
            depth -= 1
            if depth < 0:
                raise ValueError("Unexpected closing bracket in JSON")
            if not depth:
                if token.end() < len(line) and not _NEXT_RECORD.match(line, token.end()):
                    raise ValueError("Unexpected data after JSON record")
                parts.append(line[start : token.end()].lstrip())
                yield b" ".join(parts)
                parts.clear()
                start = token.end()

        tail = line[start:].strip()
        if tail:
            if depth:
                parts.append(tail)
            else:
                yield tail

    if depth:
        raise ValueError("Incomplete JSON record")


def _read_json_prefix(path: Path, max_size: int | None, *, skip_non_objects: bool = False) -> io.BytesIO | list[dict]:
    """Read the same logical records for full loads, samples and the Python fallback."""
    with gzip.open(path, "rb") if _is_compressed(path) else path.open("rb") as stream:
        if max_size is None and not skip_non_objects:
            content = stream.read().removeprefix(BOM_UTF8)
            stripped = content.lstrip()
            if stripped.startswith(b"["):
                return json.loads(content)
            # Arrow's default JSON chunker starts blocks at the file start or after CR/LF.
            if not (
                stripped.startswith(b"null")
                or re.search(rb"\n[ \t]*null", content)
                or re.search(rb"\r[ \t]*null", content)
            ):
                return io.BytesIO(content)
            lines = io.BytesIO(content)
        else:
            lines = chain([stream.readline().removeprefix(BOM_UTF8)], stream)
        records = _json_records(lines)
        first = next(records, None)
        if first is None:
            raise ValueError("Empty JSON file")

        if first.startswith(b"["):
            # A standalone array is a document under either extension. In JSONL
            # an array followed by a second record is a non-object line.
            second = next(records, None)
            if second is None:
                return json.loads(first)
            if _get_file_format(path) == ".json":
                raise ValueError("Unexpected data after JSON array")
            records = chain([second], records)

        selected = io.BytesIO()
        count = 0
        for record in chain([first], records):
            if count and record == b"null":
                # PyArrow 24 can crash when any internal block starts with null.
                # An empty object keeps the row in both Arrow and Python fallback reads.
                record = b"{}"
            elif not record.startswith(b"{"):
                if skip_non_objects:
                    json.loads(record)  # Validate non-object records before skipping them.
                    continue
                raise ValueError("Expected a JSON object per line")
            selected.write(record)
            selected.write(b"\n")
            count += 1
            if count == max_size:
                break
        if not count:
            raise ValueError("No JSON objects found")

    selected.seek(0)
    return selected


def _load_json_file_as_dicts(path: Path, max_size: int | None) -> list[dict]:
    """Load JSON/JSONL files as list[dict] without pyarrow schema inference."""
    prefix = _read_json_prefix(path, max_size, skip_non_objects=True)
    if isinstance(prefix, list):
        return list(islice((row for row in prefix if isinstance(row, dict)), max_size))
    return [json.loads(line) for line in prefix]


def _load_json_from_fileset_path_as_dicts_fallback(
    fileset_path: Path,
    pattern: str | None,
    max_size: int | None,
) -> list[dict]:
    """Fallback loader for JSON/JSONL when pyarrow table loading fails.

    Supports .json, .jsonl, and .jsonl.gz (detected as .jsonl by _get_file_format).
    """

    if not fileset_path.exists():
        raise DatasetLoadError(f"Fileset directory not found: {fileset_path}")

    files = _discover_files(fileset_path, pattern)
    rows: list[dict] = []
    for file_path in files:
        remaining = None if max_size is None else max_size - len(rows)
        if remaining == 0:
            break
        file_format = _get_file_format(file_path)

        if file_format not in {".json", ".jsonl"}:
            continue
        try:
            rows.extend(_load_json_file_as_dicts(file_path, remaining))
        except Exception as e:
            _log.warning(
                "Fallback JSON loader failed for file",
                extra={"path": str(file_path), "error": str(e)},
            )
    return rows
