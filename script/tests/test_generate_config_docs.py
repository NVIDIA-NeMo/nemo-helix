# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable

import pytest
from nhx.studio.config import StudioConfig

from script.generate_config_docs import generate_markdown, generate_yaml


@pytest.mark.parametrize("render", [generate_markdown, generate_yaml])
def test_studio_example_ignores_local_model(render: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [("studio", StudioConfig)]
    monkeypatch.delenv("NEMO_DEFAULT_MODEL", raising=False)
    baseline = render(entries)
    assert "default_model: ''" in baseline

    monkeypatch.setenv("NEMO_DEFAULT_MODEL", "workspace/local-model")
    assert render(entries) == baseline
