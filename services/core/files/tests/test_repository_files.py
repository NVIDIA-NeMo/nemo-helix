# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for finding and reading files in a repository listing."""

from collections.abc import AsyncIterator
from typing import cast

from nhx.core.files.app.backends.base import ByteRange, FileInfo, StorageImpl
from nhx.core.files.app.repository_files import FileQuery, files_to_read, find_files, read_files

YAML = FileQuery(file_name="agent.yaml", file_patterns=("*.yaml", "*.yml"), exclude=(".*", "node_modules"))


def _files(*paths: str, size: int = 10) -> list[FileInfo]:
    return [FileInfo(path=path, size=size) for path in paths]


def _paths(files: list[FileInfo]) -> list[str]:
    return [file.path for file in files]


def test_a_file_name_alone_matches_that_name_in_every_directory():
    files = _files("agent.yaml", "a/agent.yaml", "a/other.yaml", "b/not-agent.yaml")
    assert _paths(find_files(files, FileQuery(file_name="agent.yaml"))) == ["a/agent.yaml", "agent.yaml"]


def test_patterns_ignore_case_and_a_directory_holding_the_file_name_contributes_only_it():
    files = _files("README.md", "root.YML", "a/agent.yaml", "a/eval.yaml", "b/x.yaml", "b/y.yml", "b/z.json")
    assert _paths(find_files(files, YAML)) == ["a/agent.yaml", "b/x.yaml", "b/y.yml", "root.YML"]


def test_exclude_skips_any_matching_directory_or_file_name():
    files = _files(".github/workflows/ci.yml", "web/node_modules/p/agent.yaml", ".pre-commit-config.yaml", "a/x.yaml")
    assert _paths(find_files(files, YAML)) == ["a/x.yaml"]


def test_reads_the_root_then_directories_holding_the_file_name_then_the_shallowest():
    matches = _files("a/b/c/one.yaml", "z/agent.yaml", "x/two.yaml", "x/three.yaml", "root.yaml")
    chosen = files_to_read(matches, "agent.yaml", limit=4, max_bytes=100)
    assert _paths(chosen) == ["root.yaml", "z/agent.yaml", "x/two.yaml", "x/three.yaml"]


def test_a_directory_that_does_not_fit_is_skipped_whole_for_a_later_one_that_does():
    matches = _files("a/one.yaml", "a/two.yaml", "b/c/three.yaml")
    assert _paths(files_to_read(matches, None, limit=1, max_bytes=100)) == ["b/c/three.yaml"]


def test_a_directory_with_a_file_over_the_size_limit_is_not_read():
    matches = [FileInfo(path="a/big.yaml", size=101), FileInfo(path="a/small.yaml", size=1)]
    assert files_to_read(matches, None, limit=5, max_bytes=100) == []


def test_nothing_is_read_without_a_limit():
    assert files_to_read(_files("agent.yaml"), "agent.yaml", limit=0, max_bytes=100) == []


class _Storage:
    def __init__(self, contents: dict[str, bytes]):
        self.contents = contents

    async def download(self, path: str, byte_range: ByteRange | None) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            data = self.contents[path]
            for start in range(0, len(data), 4):
                yield data[start : start + 4]

        return chunks()


async def test_read_files_returns_utf8_text_within_the_limit_and_skips_the_rest():
    storage = _Storage({"a.yaml": "name: café\n".encode(), "bin.yaml": b"\xff\xfe", "big.yaml": b"x" * 20})
    contents = await read_files(cast(StorageImpl, storage), _files("a.yaml", "bin.yaml", "big.yaml"), max_bytes=16)
    assert contents == {"a.yaml": "name: café\n"}
