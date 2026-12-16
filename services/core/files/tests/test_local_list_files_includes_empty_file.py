# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from nhx.core.files.app.backends.local import LocalStorageConfig, LocalStorageImpl


async def test_list_files_includes_empty_file(tmp_path):
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))

    async def empty_body():
        if False:
            yield b""

    await storage.upload("empty.txt", empty_body())
    files = await storage.list_files()
    assert {(f.path, f.size) for f in files} == {("empty.txt", 0)}
