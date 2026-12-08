# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import nemo_helix_plugin.jobs.image as image
import pytest
from nemo_helix_plugin.config import read_image_defaults
from nemo_helix_plugin.jobs.image import get_qualified_image, image_builder


@pytest.fixture
def platform_config(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(image_registry="registry.example.com/nemo", image_tag="test-tag")
    monkeypatch.setattr(image, "get_platform_config", lambda: config)


def test_get_qualified_image_uses_platform_config(platform_config: None) -> None:
    assert get_qualified_image("nhx-tasks") == "registry.example.com/nemo/nhx-tasks:test-tag"


def test_get_qualified_image_accepts_overrides(platform_config: None) -> None:
    assert (
        get_qualified_image("nhx-tasks", registry="nvcr.io/example", tag="25.10") == "nvcr.io/example/nhx-tasks:25.10"
    )


def test_image_builder_uses_platform_config_once(platform_config: None) -> None:
    build_image = image_builder()

    assert build_image("nhx-api") == "registry.example.com/nemo/nhx-api:test-tag"


def test_read_image_defaults_reads_the_stamp_a_release_wheel_ships(tmp_path: Path) -> None:
    stamp = tmp_path / "_image_defaults.json"
    stamp.write_text('{"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0"}')

    assert read_image_defaults(stamp) == {"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0"}


@pytest.mark.parametrize(
    "content",
    [None, "dir", "{not json", '["nvcr.io/nvidia/nemo-helix"]', '{"image_tag": 12}'],
    ids=["missing", "unreadable", "invalid-json", "not-an-object", "non-string-value"],
)
def test_read_image_defaults_is_empty_without_a_usable_stamp(tmp_path: Path, content: str | None) -> None:
    stamp = tmp_path / "_image_defaults.json"
    if content == "dir":
        stamp.mkdir()
    elif content is not None:
        stamp.write_text(content)

    assert read_image_defaults(stamp) == {}
