# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""File exclusions for local Fabric agent uploads."""

from collections.abc import Callable
from fnmatch import fnmatchcase
from glob import escape
from pathlib import Path

from nemo_agents_plugin.fabric.environment import WORKSPACE_OUTPUT_DIRS
from nemo_fabric import FabricConfig
from pathspec import GitIgnoreSpec


def load_helixignore(agent_root: Path, config: FabricConfig) -> Callable[[Path], bool]:
    """Return a matcher for file paths relative to the agent config directory."""
    root = agent_root.resolve()
    ignore_file = root / ".helixignore"
    if ignore_file.is_symlink() or (ignore_file.exists() and not ignore_file.is_file()):
        raise ValueError(f"{ignore_file} must be a regular file")
    lines = ignore_file.read_text(encoding="utf-8-sig").splitlines() if ignore_file.exists() else []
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
            generated.update(workspace / name for name in WORKSPACE_OUTPUT_DIRS)
    resolved = (path.resolve() for path in generated)
    output_dirs = {path.relative_to(root) for path in resolved if path.is_relative_to(root)}
    trace_patterns = _relay_trace_patterns(root, config)

    def ignored(path: Path) -> bool:
        override = rules.check_file(path).include
        if override is False:
            # Git only re-includes a file if its parent directories are also included.
            return any(rules.match_file(f"{parent.as_posix()}/") for parent in path.parents[:-1])
        if override:
            return True
        if path.name == ".env" or path == Path(".helixignore") or not output_dirs.isdisjoint(path.parents):
            return True
        # Fabric writes each trace under <output directory>/<runtime ID>/<filename>.
        return any(fnmatchcase(path.name, pattern) for pattern in trace_patterns.get((root / path).parent.parent, ()))

    return ignored


def _relay_trace_patterns(root: Path, config: FabricConfig) -> dict[Path, list[str]]:
    patterns: dict[Path, list[str]] = {}
    if not config.relay or not config.relay.observability:
        return patterns
    observability = config.relay.observability.model_dump(exclude_none=True)

    def add(directory: str | Path | None, pattern: str) -> None:
        output = (root / (directory or "artifacts/relay")).resolve()
        if output.is_relative_to(root):
            patterns.setdefault(output, []).append(pattern)

    atof = observability.get("atof", {})
    if atof.get("enabled"):
        for sink in atof.get("sinks", []):
            if sink.get("type") == "file":
                add(sink.get("output_directory"), escape(sink.get("filename") or "events.atof.jsonl"))

    atif = observability.get("atif", {})
    if atif.get("enabled") and not atif.get("storage"):
        template = atif.get("filename_template") or "trajectory-{session_id}.atif.json"
        add(atif.get("output_directory"), escape(template).replace("{session_id}", "*"))

    otel = observability.get("opentelemetry", {})
    if otel.get("enabled"):
        for sink in otel.get("file_sinks", []):
            extension = "otlp.pb" if sink.get("format") == "proto" else "jsonl"
            pattern = escape(sink["filename"]) if sink.get("filename") else f"nemo-relay-otlp-*.{extension}"
            add(sink.get("output_directory"), pattern)
    return patterns
