# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""File exclusions for local Fabric agent uploads."""

from collections.abc import Callable
from io import BytesIO
from pathlib import Path

from dulwich.ignore import IgnoreFilter, read_ignore_patterns
from nemo_agents_plugin.fabric.environment import PI_RUNTIME_ARTIFACTS, WORKSPACE_OUTPUT_DIRS
from nemo_fabric import FabricConfig


def load_helixignore(agent_root: Path, config: FabricConfig) -> Callable[[Path], bool]:
    """Return a matcher for file paths relative to the agent config directory."""
    root = agent_root.resolve()
    ignore_file = root / ".helixignore"
    if ignore_file.is_symlink() or (ignore_file.exists() and not ignore_file.is_file()):
        raise ValueError(f"{ignore_file} must be a regular file")
    contents = ignore_file.read_text(encoding="utf-8-sig") if ignore_file.exists() else ""
    rules = IgnoreFilter(read_ignore_patterns(BytesIO(contents.encode())), path=str(ignore_file))

    generated = {root / PI_RUNTIME_ARTIFACTS / ".fabric"}
    env = config.environment
    if config.runtime.artifacts is not None:
        generated.add(root / config.runtime.artifacts / ".fabric")
    if env is not None and env.provider == "local":
        if env.artifacts is not None:
            generated.add(root / env.artifacts / ".fabric")
        if env.workspace is not None:
            workspace = root / env.workspace
            generated.update(workspace / name for name in WORKSPACE_OUTPUT_DIRS)
    resolved = (path.resolve() for path in generated)
    output_dirs = {path.relative_to(root) for path in resolved if path.is_relative_to(root)}
    output_dirs = {path for path in output_dirs if rules.is_ignored(f"{path.as_posix()}/") is not False}

    def ignored(path: Path) -> bool:
        if rules.patterns:
            override = rules.is_ignored(path.as_posix())
            if override is not None:
                return override
        return path.name == ".env" or path == Path(".helixignore") or not output_dirs.isdisjoint(path.parents)

    return ignored
