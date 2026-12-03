# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""File exclusions for local Fabric agent uploads."""

from collections.abc import Callable
from pathlib import Path

from nemo_agents_plugin.fabric.adapters import HARNESS_ADAPTER_IDS
from nemo_agents_plugin.fabric.environment import DEEPAGENTS_WORKSPACE_DIR
from nemo_fabric import FabricConfig
from pathspec import GitIgnoreSpec


def load_helixignore(agent_root: Path, config: FabricConfig) -> Callable[[Path], bool]:
    """Return a matcher for file paths relative to the agent config directory."""
    root = agent_root.resolve()
    ignore_file = root / ".helixignore"
    if ignore_file.is_symlink() or (ignore_file.exists() and not ignore_file.is_file()):
        raise ValueError(f"{ignore_file} must be a regular file")
    lines = ignore_file.read_text(encoding="utf-8").splitlines() if ignore_file.exists() else []
    rules = GitIgnoreSpec.from_lines(lines)

    generated: set[Path] = set()
    env = config.environment
    if config.runtime.artifacts:
        generated.add(root / config.runtime.artifacts / ".fabric")
    if env is not None and env.provider == "local":
        if env.artifacts:
            generated.add(root / env.artifacts / ".fabric")
        if env.workspace is not None:
            workspace = root / env.workspace
            generated.add(workspace / ".fabric")
            if config.harness and config.harness.adapter_id == HARNESS_ADAPTER_IDS["deepagents"]:
                generated.add(workspace / DEEPAGENTS_WORKSPACE_DIR)
    resolved = (path.resolve() for path in generated)
    output_dirs = {path.relative_to(root) for path in resolved if path.is_relative_to(root)}

    def ignored(path: Path) -> bool:
        override = rules.check_file(path).include
        if override is not None:
            return override
        return path.name == ".env" or path == Path(".helixignore") or not output_dirs.isdisjoint(path.parents)

    return ignored
