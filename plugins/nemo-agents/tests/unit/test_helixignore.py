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
            "harness": {"adapter_id": "nvidia.fabric.hermes"},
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
        "artifacts/pi/.fabric/run.json",
        "records/.fabric/run.json",
        "work/.nemo-deepagents/inputs/copy",
        "work/conversation_history/chat.md",
        "work/large_tool_results/result",
    ):
        assert ignored(Path(path)), path
    for path in (
        ".env.example",
        "work/input.csv",
        "out/README.md",
        "artifacts/pi/README.md",
        "work/inputs/conversation_history/chat.md",
    ):
        assert not ignored(Path(path)), path

    (tmp_path / ".helixignore").write_text(
        "*.csv\n!work/input.csv\n!work/.env\n!out/.fabric/\nprivate/\n!*.md\n", encoding="utf-8-sig"
    )
    ignored = load_helixignore(tmp_path, config)
    assert ignored(Path("private/nested/chat.md"))
    assert ignored(Path("work/other.csv"))
    assert not ignored(Path("work/input.csv"))
    assert not ignored(Path("work/.env"))
    assert not ignored(Path("out/.fabric/run.json"))
    assert not ignored(Path("work/conversation_history/chat.md"))


@pytest.mark.parametrize(("runtime_artifacts", "env_artifacts"), [("", "out"), (None, "")])
def test_empty_artifact_path_excludes_root_run_records(
    tmp_path: Path, config: FabricConfig, runtime_artifacts: str | None, env_artifacts: str
) -> None:
    config.runtime.artifacts = runtime_artifacts
    assert config.environment is not None
    config.environment.artifacts = env_artifacts
    ignored = load_helixignore(tmp_path, config)
    assert ignored(Path(".fabric/run/relay-config.json"))
    assert not ignored(Path("data/catalog.json"))


def test_helixignore_directory_rules(tmp_path: Path, config: FabricConfig) -> None:
    (tmp_path / ".helixignore").write_text("*\n!*/\n!*.md\n!data/**\ndata/private/\n")
    ignored = load_helixignore(tmp_path, config)
    assert not ignored(Path("skills/SKILL.md"))
    assert not ignored(Path("data/public/catalog.csv"))
    assert ignored(Path("data/private/chat.md"))
    assert ignored(Path("skills/draft.txt"))


def test_trace_filename_can_match_an_agent_input(tmp_path: Path, config: FabricConfig) -> None:
    config.enable_relay(
        observability={"atif": {"enabled": True, "output_directory": ".", "filename_template": "{session_id}.json"}}
    )
    catalog = Path("data/catalog.json")
    assert not load_helixignore(tmp_path, config)(catalog)
    (tmp_path / ".helixignore").write_text("/data/*.json\n")
    assert load_helixignore(tmp_path, config)(catalog)


def test_helixignore_rejects_symlink(tmp_path: Path, config: FabricConfig) -> None:
    (tmp_path / ".helixignore").symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="regular file"):
        load_helixignore(tmp_path, config)
