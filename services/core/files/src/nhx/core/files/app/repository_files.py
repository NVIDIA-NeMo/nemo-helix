# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Find files by name in a repository listing, and read a bounded number of them."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase

from nhx.core.files.app.backends.base import FileInfo, StorageImpl


@dataclass(frozen=True)
class FileQuery:
    file_name: str | None = None
    file_patterns: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


def _directory_of(path: str) -> str:
    return path.rpartition("/")[0]


def _name_of(path: str) -> str:
    return path.rpartition("/")[2]


def _is_excluded(path: str, exclude: tuple[str, ...]) -> bool:
    return any(fnmatchcase(segment, pattern) for segment in path.split("/") for pattern in exclude)


def _matches(name: str, query: FileQuery) -> bool:
    if name == query.file_name:
        return True
    lowered = name.lower()
    return any(fnmatchcase(lowered, pattern.lower()) for pattern in query.file_patterns)


def find_files(files: list[FileInfo], query: FileQuery) -> list[FileInfo]:
    """The files *query* matches, sorted by path; a directory holding ``file_name`` contributes only that file."""
    by_directory: dict[str, list[FileInfo]] = defaultdict(list)
    for file in files:
        if _matches(_name_of(file.path), query) and not _is_excluded(file.path, query.exclude):
            by_directory[_directory_of(file.path)].append(file)

    found: list[FileInfo] = []
    for matches in by_directory.values():
        named = [file for file in matches if _name_of(file.path) == query.file_name]
        found.extend(named or matches)
    return sorted(found, key=lambda file: file.path)


def files_to_read(matches: list[FileInfo], file_name: str | None, limit: int, max_bytes: int) -> list[FileInfo]:
    """Up to *limit* of *matches*, root first, then directories holding *file_name*, each read whole or not at all."""
    by_directory: dict[str, list[FileInfo]] = defaultdict(list)
    for file in matches:
        by_directory[_directory_of(file.path)].append(file)

    def rank(directory: str) -> tuple[int, int, str]:
        if directory == "":
            return (0, 0, directory)
        holds_name = any(_name_of(file.path) == file_name for file in by_directory[directory])
        return (1 if holds_name else 2, directory.count("/"), directory)

    chosen: list[FileInfo] = []
    for directory in sorted(by_directory, key=rank):
        files = by_directory[directory]
        if len(chosen) + len(files) > limit or any(file.size > max_bytes for file in files):
            continue
        chosen.extend(files)
    return chosen


async def _read_text(storage: StorageImpl, path: str, max_bytes: int) -> str | None:
    data = bytearray()
    async for chunk in await storage.download(path, None):
        data.extend(chunk)
        if len(data) > max_bytes:
            return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def read_files(storage: StorageImpl, files: list[FileInfo], max_bytes: int) -> dict[str, str]:
    """The text of each of *files* that is UTF-8 and no larger than *max_bytes*, by path."""
    texts = await asyncio.gather(*(_read_text(storage, file.path, max_bytes) for file in files))
    return {file.path: text for file, text in zip(files, texts, strict=True) if text is not None}
