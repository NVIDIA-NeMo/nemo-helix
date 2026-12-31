# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which files of a dataset fileset hold training data and which hold validation data.

Every Customizer backend picks its files by the same rule:

- A top-level file matching :data:`TRAIN_PATTERNS` (``train*.jsonl``, ``training*.jsonl``)
  holds training data, as do the files directly in a :data:`TRAIN_DIRS` directory
  (``train/``, ``training/``).
- A top-level file matching :data:`VAL_PATTERNS` (``val*.jsonl``, ``validation*.jsonl``,
  ``dev*.jsonl``) holds validation data, as do the files directly in a :data:`VAL_DIRS`
  directory (``val/``, ``validation/``, ``dev/``).
- When no file matches either way, every top-level ``.jsonl`` file holds training data.

Names match case-sensitively. A ``.json`` file holds a JSON array of rows or JSON Lines. Readers
convert arrays with :func:`as_jsonl` and skip an empty or multi-line-object ``.json`` file when a
split has more files (:func:`skip_wrapped_json`), so a dataset can carry wrapped JSON beside its rows. Paths are
relative to the fileset root, as it lists them.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Iterator, Sequence
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Literal

logger = logging.getLogger(__name__)

Split = Literal["train", "validation"]

DATA_SUFFIXES = (".jsonl", ".json")

# Top-level file names that hold training data
TRAIN_PATTERNS = [
    "train*.jsonl",
    "training*.jsonl",
    "train*.json",
    "training*.json",
]
# Directories whose files hold training data
TRAIN_DIRS = ["train", "training"]

# Top-level file names that hold validation data
VAL_PATTERNS = [
    "val*.jsonl",
    "validation*.jsonl",
    "val*.json",
    "validation*.json",
    "dev*.jsonl",
    "dev*.json",
]
# Directories whose files hold validation data
VAL_DIRS = ["val", "validation", "dev"]


def split_of(path: str) -> Split | None:
    """The split *path* holds by its name or its directory, or None when it says neither."""
    parts = PurePosixPath(path.lstrip("/")).parts
    if len(parts) == 1:
        if any(fnmatchcase(parts[0], pattern) for pattern in TRAIN_PATTERNS):
            return "train"
        if any(fnmatchcase(parts[0], pattern) for pattern in VAL_PATTERNS):
            return "validation"
    elif len(parts) == 2:
        if parts[0] in TRAIN_DIRS:
            return "train"
        if parts[0] in VAL_DIRS:
            return "validation"
    return None


def select_split_files(paths: Iterable[str], suffixes: Sequence[str] = DATA_SUFFIXES) -> tuple[list[str], list[str]]:
    """Pick the training and validation files among *paths*, by the rule in this module's docstring.

    Args:
        paths: File paths relative to the dataset root.
        suffixes: The extensions of data files.

    Returns:
        The training files and the validation files, sorted. Either may be empty.
    """
    files = _data_files(paths, suffixes)
    train = [path for path in files if split_of(path) == "train"]
    validation = [path for path in files if split_of(path) == "validation"]
    if not any(path.lower().endswith(".jsonl") for path in train + validation):
        fallback = [path for path in files if "/" not in path and path.lower().endswith(".jsonl")]
        if len(fallback) > 1:
            logger.warning(
                f"Found {len(fallback)} JSONL files without train/val naming. Treating all as training data: {fallback}"
            )
        train = sorted(train + fallback)
    return train, validation


def skip_wrapped_json(files: Sequence[Path]) -> list[Path]:
    """Drop the empty ``.json`` files and the ones holding one object over several lines, such as a wrapped dataset.

    JSON Lines named ``.json`` stay, as do arrays. When nothing else is left, all files stay.
    """
    kept = [file for file in files if file.suffix.lower() != ".json" or not is_wrapped_json(_head(file))]
    if kept and len(kept) < len(files):
        logger.info(
            f"Ignoring wrapped or empty .json file(s) found alongside other data: {[f.name for f in files if f not in kept]}"
        )
    return kept or list(files)


def is_wrapped_json(head: str) -> bool:
    """Whether *head*, the start of a ``.json`` file, is empty or has a first line that is not a JSON object.

    Arrays pass, as does a first line cut off by the end of *head*: both may hold rows.
    """
    text = head.lstrip()
    if not text:
        return True
    first, newline, _ = text.partition("\n")
    if text.startswith("[") or not newline:
        return False
    try:
        return not isinstance(json.loads(first), dict)
    except ValueError:
        return True


def as_jsonl(files: Iterable[Path], out_dir: Path) -> list[Path]:
    """Return *files* as JSONL: ``.json`` arrays are rewritten to ``out_dir``, other files pass through.

    A ``.json`` file whose first character is not ``[`` is taken to be JSON Lines and passes through.

    Use a separate *out_dir* for each call, as the written names only differ within one call.

    Raises:
        ValueError: If a ``.json`` file starting with ``[`` is not a JSON array of objects.
    """
    result = []
    for index, file in enumerate(files):
        if file.suffix.lower() != ".json" or not _is_array(file):
            result.append(file)
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{index}-{file.stem}.jsonl"
        with out.open("w", encoding="utf-8") as sink:
            for row in _json_array_rows(file):
                sink.write(json.dumps(row) + "\n")
        result.append(out)
    return result


_WHITESPACE = re.compile(r"\s*")


def _skip_whitespace(text: str, pos: int = 0) -> int:
    match = _WHITESPACE.match(text, pos)
    return match.end() if match else pos


def _head(file: Path) -> str:
    with file.open(encoding="utf-8") as f:
        return f.read(4096)


def _is_array(file: Path) -> bool:
    """Whether the first non-whitespace character of *file* opens a JSON array."""
    return _head(file).lstrip().startswith("[")


_MAX_ROW_CHARS = 64 << 20
# The characters that may follow the last token of a JSON array of objects: "" is the start of the file.
_MAY_FOLLOW = {"": "[", "[": "{]", ",": "{", "}": ",]"}


def _json_array_rows(file: Path, chunk_size: int = 1 << 20) -> Iterator[dict]:
    """Yield the objects of a JSON array file one at a time, holding about a chunk plus one row in memory."""
    with file.open(encoding="utf-8") as f:
        yield from json_array_rows(iter(lambda: f.read(chunk_size), ""), file)


def json_array_rows(chunks: Iterable[str], source: object) -> Iterator[dict]:
    """Yield the objects of a JSON array, given its text in chunks.

    Raises:
        ValueError: If the text is not a JSON array of objects, with nothing but whitespace after it.
    """
    text, last = "", ""
    for chunk in chunks:
        rows, text, last = parse_array_rows(text + chunk, last, source)
        yield from rows
        if len(text) > _MAX_ROW_CHARS:  # an unfinished row this long is more likely bad JSON than a row
            raise ValueError(f"{source} has a row over {_MAX_ROW_CHARS >> 20} MiB or is not valid JSON")
    if last != "]":
        raise ValueError(f"{source} must be a JSON array of objects")


def parse_array_rows(text: str, last: str, source: object) -> tuple[list[dict], str, str]:
    """Parse the complete rows at the start of *text*, which follows a token *last* of the array from *source*.

    Returns:
        The rows, the unparsed rest of *text* (a partial row, to extend with the next chunk), and the last token.

    Raises:
        ValueError: If *text* is not the next part of a JSON array of objects.
    """
    rows = []
    pos = _skip_whitespace(text)
    while pos < len(text):
        char = text[pos]
        if char not in _MAY_FOLLOW.get(last, ""):
            raise ValueError(f"{source} must be a JSON array of objects")
        if char == "{":
            try:
                row, pos = json.JSONDecoder().raw_decode(text, pos)
            except json.JSONDecodeError:
                break  # the row continues in the next chunk
            rows.append(row)
            last = "}"
        else:
            pos += 1
            last = char
        pos = _skip_whitespace(text, pos)
    return rows, text[pos:], last


def _data_files(paths: Iterable[str], suffixes: Sequence[str]) -> list[str]:
    return sorted(path.lstrip("/") for path in paths if PurePosixPath(path).suffix.lower() in suffixes)
