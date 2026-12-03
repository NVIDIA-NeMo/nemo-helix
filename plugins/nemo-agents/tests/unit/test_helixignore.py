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


def test_helixignore_relay_trace_files(tmp_path: Path, config: FabricConfig) -> None:
    config.enable_relay(
        observability={
            "atof": {"enabled": True, "sinks": [{"type": "file"}]},
            "atif": {"enabled": True, "output_directory": "traces", "filename_template": "chat-{session_id}.json"},
            "opentelemetry": {
                "enabled": True,
                "file_sinks": [{"output_directory": "traces", "filename": "otel.jsonl"}],
            },
        }
    )
    ignored = load_helixignore(tmp_path, config)
    assert ignored(Path("artifacts/relay/run-1/events.atof.jsonl"))
    assert ignored(Path("traces/run-1/chat-123.json"))
    assert ignored(Path("traces/run-1/otel.jsonl"))
    assert not ignored(Path("traces/run-1/input.json"))
    assert not ignored(Path("traces/chat-123.json"))


def test_helixignore_rejects_symlink(tmp_path: Path, config: FabricConfig) -> None:
    (tmp_path / ".helixignore").symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="regular file"):
        load_helixignore(tmp_path, config)
