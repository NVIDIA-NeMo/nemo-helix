# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

import pytest
from nemo_agents_plugin.helixignore import load_helixignore
from nemo_fabric import FabricConfig


@pytest.fixture
def config() -> FabricConfig:
    return FabricConfig.model_validate(
        {
            "metadata": {"name": "example"},
            "harness": {"adapter_id": "nvidia.fabric.langchain.deepagents"},
            "environment": {"workspace": "work", "artifacts": "out"},
            "runtime": {"artifacts": "records"},
        }
    )


def test_helixignore_defaults_and_overrides(tmp_path: Path, config: FabricConfig) -> None:
    (tmp_path / ".gitignore").write_text("*.csv\n")
    work = tmp_path / "work"
    work.mkdir()
    (work / ".helixignore").write_text("*.csv\n")

    ignored = load_helixignore(tmp_path, config)
    for path in (
        ".env",
        "work/.env",
        "out/.fabric/run.json",
        "records/.fabric/run.json",
        "work/.nemo-deepagents/inputs/copy",
    ):
        assert ignored(Path(path)), path
    for path in (
        ".env.example",
        "work/input.csv",
        "out/README.md",
        "work/conversation_history/chat.md",
        "work/large_tool_results/result",
    ):
        assert not ignored(Path(path)), path

    (tmp_path / ".helixignore").write_text(
        "*.csv\n!work/input.csv\n!work/.env\n!out/.fabric/\nwork/conversation_history/\n"
    )
    ignored = load_helixignore(tmp_path, config)
    assert ignored(Path("work/conversation_history/chat.md"))
    assert ignored(Path("work/other.csv"))
    assert not ignored(Path("work/input.csv"))
    assert not ignored(Path("work/.env"))
    assert not ignored(Path("out/.fabric/run.json"))


def test_helixignore_rejects_symlink(tmp_path: Path, config: FabricConfig) -> None:
    (tmp_path / ".helixignore").symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="regular file"):
        load_helixignore(tmp_path, config)
