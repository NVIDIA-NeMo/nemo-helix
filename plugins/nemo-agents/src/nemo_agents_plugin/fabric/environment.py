# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prepare Platform-owned environment paths before Fabric runtime startup."""

import logging
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.fabric.adapters import uses_default_deepagents_backend
from nemo_fabric import FabricConfig

logger = logging.getLogger(__name__)

#: Prefix for the directory an agent tree is copied to when its mounted location
#: cannot be written to.
RUNTIME_BASE_DIR_PREFIX = "nemo-agent-runtime"
PI_RUNTIME_ARTIFACTS = "./artifacts/pi"
DEEPAGENTS_WORKSPACE_DIR = ".nemo-deepagents"
DEEPAGENTS_SKILLS_DIR = f"{DEEPAGENTS_WORKSPACE_DIR}/skills"
WORKSPACE_OUTPUT_DIRS = (DEEPAGENTS_WORKSPACE_DIR, "large_tool_results", "conversation_history", ".fabric")
_WORKSPACE_DEPENDENCY_DIRS = {".venv", "node_modules", "__pycache__"}
_MCP_COMMAND_ENV_VAR_RE = re.compile(r"\$(\w+|\{[^}]*\})", re.ASCII)
_MCP_STDIO_LAUNCHER = """
import os
import sys

workspace, command, *args = sys.argv[1:]
os.chdir(workspace)
os.execvpe(command, [command, *args], os.environ)
"""


@dataclass(frozen=True, slots=True)
class RuntimeBaseDir:
    """An agent root the runtime can write to, and whether this process created it."""

    path: Path
    staged: bool


def resolve_runtime_base_dir(config_path: Path) -> RuntimeBaseDir:
    """Return an agent root the runtime can write to, copying the tree out if it cannot.

    Fabric resolves everything against the agent root — skills and prompts to
    read, but also the workspace and artifacts to write. In k8s the agent config
    arrives on a read-only ConfigMap ``subPath`` whose parent kubelet creates as
    root, so the runtime user can read its agent but cannot create anything
    beside it. Docker has no such mount and is unaffected.

    A staged copy belongs to one process lifecycle: it goes to a fresh directory
    and :func:`release_runtime_base_dir` removes it at shutdown, so a later
    runtime can never read skills or prompts left behind by an earlier one. The
    tree is bounded by the spec-fileset staging limits, so copying it is cheap
    next to starting a runtime.
    """
    source = config_path.parent
    if os.access(source, os.W_OK):
        return RuntimeBaseDir(path=source, staged=False)

    target = Path(tempfile.mkdtemp(prefix=f"{RUNTIME_BASE_DIR_PREFIX}-"))
    logger.info("Agent root %s is not writable; staging it to %s for the runtime.", source, target)
    shutil.copytree(source, target, dirs_exist_ok=True)
    # copytree carries the source's mode across, so the copy of a read-only mount
    # is read-only too — restore write access on the directories we just made.
    for directory in (target, *(path for path in target.rglob("*") if path.is_dir())):
        directory.chmod(directory.stat().st_mode | stat.S_IRWXU)
    return RuntimeBaseDir(path=target, staged=True)


def release_runtime_base_dir(base_dir: RuntimeBaseDir, *, workspace_baseline: Path | None = None) -> None:
    """Remove a staged agent root. A root used in place is left alone."""
    if not base_dir.staged:
        return
    if workspace_baseline is not None:
        sessions = workspace_baseline.parent / "sessions"
        if sessions.is_dir() and any(sessions.iterdir()):
            logger.warning("Retaining staged agent root %s: private workspace cleanup is incomplete.", base_dir.path)
            return
    shutil.rmtree(base_dir.path, ignore_errors=True)
    logger.info("Removed staged agent root %s.", base_dir.path)


def ensure_local_workspace_dir(agent_config: AgentConfig, base_dir: Path) -> None:
    """Create the configured local workspace relative to the agent base directory."""
    if agent_config.environment.provider != "local":
        return

    configured_workspace = Path(agent_config.environment.workspace)
    if configured_workspace.is_absolute():
        raise ValueError("Local workspace path must be relative to the agent base directory.")

    resolved_base_dir = base_dir.resolve()
    workspace = (resolved_base_dir / configured_workspace).resolve()
    if not workspace.is_relative_to(resolved_base_dir):
        raise ValueError("Local workspace path must remain within the agent base directory.")

    workspace.mkdir(parents=True, exist_ok=True)


def prepare_deepagents_workspace_baseline(agent_config: AgentConfig, base_dir: Path) -> Path | None:
    """Save the initial workspace inputs before serving conversations.

    Initial capture assumes a fresh deployment workspace. Keep this baseline
    across process restarts; recapturing the live workspace could include session
    output. Replacing the deployment workspace also replaces its baseline.
    """
    harness = agent_config.harnesses.get(agent_config.default_harness or "")
    if harness is None or not uses_default_deepagents_backend(harness):
        return None
    if agent_config.environment.provider != "local":
        return None

    ensure_local_workspace_dir(agent_config, base_dir)
    workspace = (base_dir / agent_config.environment.workspace).resolve()
    storage = workspace / DEEPAGENTS_WORKSPACE_DIR
    baseline = storage / "inputs"
    if storage.is_symlink() or baseline.is_symlink():
        raise ValueError("DeepAgents workspace baseline directories must not be symlinks.")
    if baseline.is_dir():
        return baseline
    storage.mkdir(exist_ok=True)

    # Publish only a complete copy; a failed startup must not leave a reusable partial baseline.
    with tempfile.TemporaryDirectory(prefix=".inputs-", dir=storage) as temporary:
        staged = Path(temporary) / "inputs"
        _copy_workspace_inputs(workspace, staged, _deepagents_workspace_exclusions(agent_config, base_dir, workspace))
        staged.rename(baseline)
    return baseline


def _deepagents_workspace_exclusions(agent_config: AgentConfig, base_dir: Path, workspace: Path) -> set[Path]:
    excluded = {workspace / name for name in WORKSPACE_OUTPUT_DIRS}
    for configured_path in (
        agent_config.environment.artifacts,
        agent_config.runtime.artifacts,
        agent_config.telemetry.output_dir,
    ):
        if configured_path:
            output = (base_dir / configured_path).resolve()
            if output != workspace and output.is_relative_to(workspace):
                excluded.add(output)

    return excluded


def _skill_snapshot_path(index: int, configured_path: str, base_dir: Path) -> Path:
    name = Path(os.path.abspath(base_dir / Path(configured_path).expanduser())).name
    return Path(str(index)) / name


def prepare_deepagents_skills(agent_config: AgentConfig, base_dir: Path, baseline: Path) -> Path | None:
    """Snapshot skill sources once per server run, preserving their order and structure."""
    if agent_config.skills is None or not (sources := agent_config.skills.configured_paths()):
        return None
    workspace = (base_dir / agent_config.environment.workspace).resolve()
    excluded = _deepagents_workspace_exclusions(agent_config, base_dir, workspace)
    snapshot = Path(tempfile.mkdtemp(prefix="skills-", dir=baseline.parent))
    directory_copies: dict[Path, Path] = {}
    try:
        for index, (_, configured_path) in enumerate(sources):
            source = (base_dir / Path(configured_path).expanduser()).resolve()
            target = snapshot / _skill_snapshot_path(index, configured_path, base_dir)
            _copy_workspace_inputs(source, target, excluded, directory_copies=directory_copies)
    except BaseException:
        remove_deepagents_workspace(snapshot)
        raise
    return snapshot


def create_deepagents_workspace(baseline: Path, skills_snapshot: Path | None = None) -> Path:
    """Copy frozen workspace inputs and skills into one runtime workspace."""
    sessions = baseline.parent / "sessions"
    if sessions.is_symlink():
        raise ValueError("DeepAgents session storage must not be a symlink.")
    sessions.mkdir(exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="session-", dir=sessions))
    try:
        # Baseline links are already relative to the copied tree.
        shutil.copytree(baseline, workspace, symlinks=True, dirs_exist_ok=True)
        if skills_snapshot is not None:
            shutil.copytree(skills_snapshot, workspace / DEEPAGENTS_SKILLS_DIR, symlinks=True)
    except BaseException:
        remove_deepagents_workspace(workspace)
        raise
    return workspace


def remove_deepagents_workspace(workspace: Path) -> None:
    """Remove one owned runtime directory without masking an invocation error."""
    try:
        shutil.rmtree(workspace)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Failed to remove DeepAgents workspace %s.", workspace)


def discover_skill_directories(directory: Path, *, collection: bool = False) -> list[Path]:
    """Resolve one skill bundle or the bundles immediately inside a collection."""
    if not directory.is_dir():
        raise ValueError(f"Skill path {directory} must reference an existing directory.")
    if not collection and (directory / "SKILL.md").is_file():
        return [directory.resolve()]
    skills = [child.resolve() for child in sorted(directory.iterdir()) if (child / "SKILL.md").is_file()]
    if not skills:
        raise ValueError(f"Skill path {directory} does not contain SKILL.md or any immediate child skill bundles.")
    return skills


def deepagents_workspace_config(config: AgentConfig, *, base_dir: Path, workspace_dir: Path) -> AgentConfig:
    """Derive a runtime config for a workspace populated from the DeepAgents baseline."""
    runtime_config = config.model_copy(deep=True)
    runtime_config.environment.workspace = workspace_dir.resolve().relative_to(base_dir.resolve()).as_posix()
    skills = runtime_config.skills
    if skills is not None:
        paths: list[str | Path] = [
            str(workspace_dir.resolve() / DEEPAGENTS_SKILLS_DIR / _skill_snapshot_path(index, path, base_dir))
            for index, (_, path) in enumerate(skills.configured_paths())
        ]
        if skills.directories is None:
            skills.paths = paths
        else:
            skills.directories = [
                directory.model_copy(update={"skill" if directory.skill is not None else "folder": path})
                for directory, path in zip(skills.directories, paths, strict=True)
            ]
    return runtime_config


def preserve_deepagents_mcp_cwd(config: FabricConfig, *, workspace: Path) -> None:
    """Keep local MCP processes at their original cwd when file tools move to a private workspace."""
    if config.mcp is None:
        return
    runtime_env = {**os.environ, **(config.environment.env if config.environment is not None else {})}
    for server in config.mcp.servers.values():
        if server.transport != "stdio":
            continue
        # Fabric only expands the command URL, so expand it before moving it into args.
        command = _expand_mcp_command(server.url, runtime_env)
        # Isolate only the launcher from Python startup hooks; exec retains the server's env.
        server.args = ["-I", "-S", "-c", _MCP_STDIO_LAUNCHER, str(workspace), command, *server.args]
        server.url = sys.executable


def _expand_mcp_command(command: str, runtime_env: dict[str, str]) -> str:
    """Match Fabric's command expansion without changing the process environment."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.startswith("{"):
            name = name[1:-1]
        return runtime_env.get(name, match.group(0))

    return _MCP_COMMAND_ENV_VAR_RE.sub(replace, command).strip()


def _copy_workspace_inputs(
    source: Path, target: Path, excluded: set[Path], *, directory_copies: dict[Path, Path] | None = None
) -> None:
    def reuse_directory(original: Path, destination: Path) -> bool:
        if directory_copies is None:
            return False
        previous = directory_copies.setdefault(original, destination)
        if previous == destination:
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(os.path.relpath(previous, destination.parent))
        return True

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            path = Path(directory) / name
            resolved = path.resolve()
            relative = resolved.relative_to(source) if resolved.is_relative_to(source) else path.relative_to(source)
            if (
                (directory_copies is None and not resolved.is_relative_to(source))
                or _WORKSPACE_DEPENDENCY_DIRS.intersection(relative.parts)
                or any(resolved.is_relative_to(root) for root in excluded)
                or (path.is_dir() and (path / "pyvenv.cfg").is_file())
            ):
                ignored.add(name)
            elif path.is_dir() and reuse_directory(resolved, target / path.relative_to(source)):
                ignored.add(name)
        return ignored

    # Skill aliases share a private copy so Fabric retains its directory-identity deduplication.
    if reuse_directory(source, target):
        return
    shutil.copytree(
        source, target, symlinks=directory_copies is None, ignore=ignore, dirs_exist_ok=directory_copies is not None
    )
    if directory_copies is not None:
        return
    # Internal links must resolve inside each copied workspace, including originally absolute links.
    for link in target.rglob("*"):
        if link.is_symlink():
            original = source / link.relative_to(target)
            destination = target / original.resolve().relative_to(source)
            link.unlink()
            link.symlink_to(os.path.relpath(destination, link.parent))
