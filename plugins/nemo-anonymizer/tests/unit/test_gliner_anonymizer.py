# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
from pathlib import Path

import nemo_anonymizer_plugin.app.gliner_anonymizer as gliner_anonymizer_module
import pytest


def test_build_gliner_anonymizer_constrains_runtime_install_for_pip_and_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIP_CONSTRAINT", "/operator/constraints.txt")
    monkeypatch.delenv("UV_CONSTRAINT", raising=False)
    seen: dict[str, str | None] = {}

    def fake_create_anonymizer(**_: object) -> str:
        for name in ("PIP_CONSTRAINT", "UV_CONSTRAINT", "HF_HUB_OFFLINE"):
            seen[name] = os.environ.get(name)
        seen["constraints"] = Path(os.environ["UV_CONSTRAINT"]).read_text()
        return "anonymizer"

    monkeypatch.setattr(gliner_anonymizer_module, "create_anonymizer", fake_create_anonymizer)

    result = gliner_anonymizer_module.build_gliner_anonymizer(model_configs_yaml="", dd_providers=None)

    assert result == "anonymizer"
    assert seen["PIP_CONSTRAINT"] == f"/operator/constraints.txt {seen['UV_CONSTRAINT']}"
    assert seen["HF_HUB_OFFLINE"] == "1"
    assert seen["constraints"] is not None
    assert "torch<2.16" in seen["constraints"].splitlines()
    assert os.environ["PIP_CONSTRAINT"] == "/operator/constraints.txt"
    assert "UV_CONSTRAINT" not in os.environ
    assert not Path(str(seen["UV_CONSTRAINT"])).exists()
