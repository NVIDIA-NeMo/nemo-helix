#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Package any NeMo Gym server directory as a `wheels-v1` or `native-v1` environment FileSet.

This is an **example helper**, not part of the customizer's functionality. Nothing in the
platform calls it: the supported contract is the environment FileSet layout itself, which
`nhx.rl.tasks.environment.validate` defines and which you can satisfy by hand. Use this to
get a working package quickly, or as a starting point for your own build.

Run it with a dedicated interpreter, not ``uv run`` (that is the project ``.venv``).
``wheels-v1`` calls ``sys.executable -m pip``, and installing into the project
environment makes it diverge from ``uv.lock``. Use a separate environment to keep
workspace syncs from removing conversion dependencies.

    UV_PROJECT_ENVIRONMENT=.venv-conversion uv sync --frozen --package nhx-rl
    .venv-conversion/bin/python scripts/grpo-examples/gym_to_env_package.py \\
        --gym-root ~/workspace/Gym \\
        --nemo-rl-root ~/workspace/RL \\
        --server resources_servers/math_with_judge \\
        --format wheels-v1 --arch x86_64 --out-dir /tmp/mwj-env

``--server-dir`` packages a server that is not in the Gym checkout (for example
``scripts/grpo-examples/servers/vlm``). It still needs ``--gym-root`` for the
``nemo_gym`` wheel and for servers the config only names, such as ``simple_agent``.

Then validate and upload, still with that interpreter:

    .venv-conversion/bin/pi-to-gym-conversion --validate-only /tmp/mwj-env
    nemo files filesets create my-env --workspace default --purpose environment --exist-ok
    nemo files upload /tmp/mwj-env/ my-env --workspace default

`native-v1` ships no wheels and resolves the server's requirements from a package index when
the job starts, so the cluster needs egress. `wheels-v1` vendors the closure and does not.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import Version

GYM_REPO = "https://github.com/NVIDIA-NeMo/Gym"

# Gym 0.7 requires Python>=3.13.14. A bare "3.13" resolves as 3.13.0 and rejects
# that wheel. The training image is CPython 3.13.15, so 3.13.14 is a compatible target.
TARGET_PYTHON_VERSION = "3.13.14"
# The training images are published for both linux/amd64 and linux/arm64, so wheel
# architecture is a property of the cluster's nodes. Several glibc floors are listed per arch
# because pip matches these tags literally rather than expanding a compatibility range.
WHEEL_ARCHES = ("x86_64", "aarch64")

SERVER_TYPES = ("resources_servers", "responses_api_agents", "responses_api_models")

# setuptools 81 removed pkg_resources, which Gym's pinned hydra imports at import time.
SETUPTOOLS_PKG_RESOURCES_CEILING = "81"
HYDRA_CORE_SPEC = ">=1.3,<1.4"
OMEGACONF_SPEC = ">=2.2,<2.4"
REQUIRED_WHEEL_SPECS = {
    canonicalize_name("hydra-core"): SpecifierSet(HYDRA_CORE_SPEC),
    canonicalize_name("omegaconf"): SpecifierSet(OMEGACONF_SPEC),
}

# validate_package_layout rejects any *.jsonl anywhere under the package, and prompts ship as
# their own dataset FileSet -- so a server's bundled data never travels with it.
SKIP_DIRS = {"data", "tests", "__pycache__", ".venv", ".pytest_cache"}


def resolve_gym_root(raw: str | None) -> Path:
    """Require an explicit Gym checkout and fail with instructions rather than a stack trace."""
    if not raw:
        raise SystemExit(
            "--gym-root is required.\n\n"
            "This script packages a server out of a NeMo Gym source tree, and Gym is not vendored\n"
            "in nemo-helix. Clone it first, then point --gym-root at the checkout:\n\n"
            f"    git clone {GYM_REPO} ~/workspace/Gym\n"
            "    --gym-root ~/workspace/Gym\n"
        )
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"--gym-root does not exist: {root}")
    if not any((root / t).is_dir() for t in SERVER_TYPES):
        raise SystemExit(
            f"{root} does not look like a NeMo Gym checkout -- expected at least one of "
            f"{', '.join(SERVER_TYPES)}/ inside it.\n"
            f"Clone it with: git clone {GYM_REPO} ~/workspace/Gym"
        )
    return root


def resolve_server(gym_root: Path, server: str) -> Path:
    """Validate ``<server_type>/<implementation>`` and return it as a relative path."""
    rel = Path(server.strip("/"))
    if len(rel.parts) != 2 or rel.parts[0] not in SERVER_TYPES:
        raise SystemExit(
            f"--server must be '<server_type>/<implementation>', with server_type one of "
            f"{', '.join(SERVER_TYPES)}. Got: {server!r}"
        )
    source = gym_root / rel
    if not (source / "app.py").is_file():
        raise SystemExit(f"no app.py under {source} -- is that the right --server?")
    # Gym only treats a directory as a server if it ships an install marker; without one it
    # silently falls back to a built-in of the same name in the image.
    if not ((source / "requirements.txt").is_file() or (source / "pyproject.toml").is_file()):
        raise SystemExit(
            f"{source} has neither requirements.txt nor pyproject.toml. Gym would not recognise "
            "it as a server, and would silently run a built-in of the same name instead."
        )
    return rel


def referenced_servers(
    config_files: list[Path], *, server_types: tuple[str, ...] = SERVER_TYPES
) -> list[tuple[str, str]]:
    """Implementations named under a server type in the packaged configs.

    The instance key is not the directory Gym starts. ``math_with_judge_simple_agent`` runs
    ``responses_api_agents/simple_agent``, and ``policy_model`` runs
    ``responses_api_models/vllm_model``.
    """
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cfg in config_files:
        doc = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            continue
        for instance in doc.values():
            if not isinstance(instance, dict):
                continue
            for server_type, impls in instance.items():
                if server_type not in server_types or not isinstance(impls, dict):
                    continue
                for impl in impls:
                    key = (server_type, str(impl))
                    if key not in seen:
                        seen.add(key)
                        found.append(key)
    return found


def locked_server_dirs(gym_root: Path, pkg_server_dir: Path, selected: Path, config_files: list[Path]) -> list[Path]:
    """Directories of every server the job starts, each built by Gym from its own ``uv.lock``.

    The selected server is read from the Gym checkout when it has a lock there (its ``uv.lock`` locates
    ``nemo-gym`` relative to the checkout), else from the packaged copy. The others are the servers the
    configs name, plus the ``legacy_agent`` relay Gym puts in front of any agent without a config.
    """
    from nhx.rl.tasks.environment.server_locks import LEGACY_AGENT_SERVER

    # Environment servers have their own locks too. They are not additional top-level
    # wheel requirements: e.g. single_agent_turn_legacy and vllm_model pin different packaging versions.
    referenced = [
        Path(t) / impl
        for t, impl in referenced_servers(config_files, server_types=(*SERVER_TYPES, "environment_servers"))
    ]
    if any(rel.parts[0] == "responses_api_agents" for rel in [selected, *referenced]):
        referenced.append(LEGACY_AGENT_SERVER)
    in_tree = gym_root / selected
    return [in_tree if (in_tree / "uv.lock").is_file() else pkg_server_dir, *(gym_root / r for r in referenced)]


def _kept_requirement_line(stripped: str) -> str | None:
    """Drop blanks, comments, the editable Gym checkout, and ``nemo-gym`` itself."""
    if not stripped or stripped.startswith("#") or "../.." in stripped:
        return None
    name = re.split(r"[\s\[<>=!~;@]", stripped.removeprefix("-e").strip(), maxsplit=1)[0]
    if canonicalize_name(name) == "nemo-gym":
        return None
    return stripped


def server_declared_requirements(server_dir: Path) -> list[str]:
    """Requirements a server venv installs, from ``requirements.txt`` or ``pyproject.toml``."""
    requirements = server_dir / "requirements.txt"
    pyproject = server_dir / "pyproject.toml"
    if requirements.is_file() and pyproject.is_file():
        raise SystemExit(f"{server_dir} has both requirements.txt and pyproject.toml")
    if requirements.is_file():
        return server_requirement_lines(server_dir)
    if not pyproject.is_file():
        raise SystemExit(
            f"{server_dir} has neither requirements.txt nor pyproject.toml. Gym would not recognise it as a server."
        )
    project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {})
    lines = []
    for dependency in project.get("dependencies", []):
        kept = _kept_requirement_line(str(dependency).strip())
        if kept:
            lines.append(kept)
    return lines


def referenced_server_requirements(gym_root: Path, config_files: list[Path], selected: Path) -> list[str]:
    """Requirements of implementations the configs name, read from the Gym checkout.

    The training image already has these trees. The package keeps the selected server
    and leaves the others in the image; their pins still have to be in the wheelhouse
    because each server venv installs offline.
    """
    lines: list[str] = []
    for server_type, impl in referenced_servers(config_files):
        rel = Path(server_type) / impl
        if rel == selected:
            continue
        source = gym_root / rel
        if not source.is_dir():
            raise SystemExit(
                f"{rel.as_posix()} is named in the packaged config, but {source} does not exist. "
                "The training image resolves this server from its Gym checkout."
            )
        lines.extend(server_declared_requirements(source))
    return lines


def resolve_external_server(raw: str) -> tuple[Path, Path]:
    """Validate a server directory outside the Gym checkout.

    Returns ``(resources_servers/<dirname>, absolute source)``. The package layout is
    the same as ``--server resources_servers/<dirname>``; ``--gym-root`` is still
    required for the ``nemo_gym`` wheel and for servers the config only names.
    """
    source = Path(raw).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"--server-dir does not exist: {source}")
    if not (source / "app.py").is_file():
        raise SystemExit(f"no app.py under {source}")
    if not ((source / "requirements.txt").is_file() or (source / "pyproject.toml").is_file()):
        raise SystemExit(
            f"{source} has neither requirements.txt nor pyproject.toml. Gym would not recognise "
            "it as a server, and would silently run a built-in of the same name instead."
        )
    if not (source / "configs").is_dir():
        raise SystemExit(f"no configs/ under {source}. An environment with no config starts no servers.")
    return Path("resources_servers") / source.name, source


def copy_server(source: Path, out_dir: Path, rel: Path) -> Path:
    """Copy a server tree into ``out_dir / rel``, dropping bundled data, tests and JSONL."""
    target = out_dir / rel
    shutil.copytree(
        source,
        target,
        dirs_exist_ok=True,
        ignore=lambda d, names: [n for n in names if n in SKIP_DIRS or n.endswith(".jsonl")],
    )
    return target


def copy_server_configs(gym_root: Path, out_dir: Path, rel: Path, chosen: list[str] | None) -> Path:
    """Copy the selected configs alone, leaving the implementation to the training image.

    Gym resolves a server directory by name against the package's search root first and falls
    back to the built-in of the same name when the package ships no install marker. So a
    package carrying configs alone runs the image's own code, at the version the image was
    built with, which is what a native-v1 package wants whenever the server is one the image
    already provides: nothing can drift between the two copies because there is only one.
    """
    target = out_dir / rel / "configs"
    target.mkdir(parents=True, exist_ok=True)
    for cfg in select_configs(gym_root / rel, rel.parts[1], chosen):
        shutil.copy2(cfg, target / cfg.name)
    return out_dir / rel


def select_configs(server_dir: Path, impl: str, chosen: list[str] | None) -> list[Path]:
    """Select the configs to load -- never all of them.

    A Gym server directory often ships several configs pairing it with different agents
    (math_with_judge alone, or with hermes/opencode/openclaw agents). Loading every one would
    start servers whose implementations this package does not carry. Gym's convention is that
    ``<impl>.yaml`` is the plain pairing, so that is the default; anything else is explicit.
    """
    available = sorted((server_dir / "configs").glob("*.yaml"))
    if not available:
        raise SystemExit(
            f"no configs/*.yaml under {server_dir}. An environment with no config starts no "
            "servers, so at least one is required."
        )
    names = {c.name: c for c in available}
    if chosen:
        missing = [c for c in chosen if c not in names]
        if missing:
            raise SystemExit(f"--config not found: {', '.join(missing)}. Available: {', '.join(sorted(names))}")
        return [names[c] for c in chosen]
    if f"{impl}.yaml" in names:
        return [names[f"{impl}.yaml"]]
    raise SystemExit(
        f"no default config: expected {impl}.yaml under {server_dir}/configs. "
        f"Pass --config explicitly. Available: {', '.join(sorted(names))}"
    )


def strip_inline_datasets(pkg_server_dir: Path) -> list[str]:
    """Drop ``datasets:`` blocks, which point at in-tree JSONL the package cannot carry."""
    touched = []
    for cfg in sorted((pkg_server_dir / "configs").glob("*.yaml")):
        doc = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        changed = False
        for instance in doc.values():
            if not isinstance(instance, dict):
                continue
            for server_type, impls in instance.items():
                if server_type not in SERVER_TYPES or not isinstance(impls, dict):
                    continue
                for impl in impls.values():
                    if isinstance(impl, dict) and impl.pop("datasets", None) is not None:
                        changed = True
        if changed:
            cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            touched.append(cfg.name)
    return touched


def policy_model_relpath(fmt: str, server: Path) -> Path:
    """Where ``policy_model.yaml`` is written.

    ``wheels-v1`` allows ``configs/`` at the package root. ``native-v1`` only allows a Gym
    server tree, so the file sits beside the server configs already being packaged.
    """
    if fmt == "wheels-v1":
        return Path("configs") / "policy_model.yaml"
    return server / "configs" / "policy_model.yaml"


def write_policy_model_config(out_dir: Path, fmt: str, server: Path) -> Path:
    """Ship the ``policy_model`` server every config's refs resolve against.

    Reuses the platform's own builder so a hand-built package and pi-to-gym-conversion cannot
    drift on the interpolations, which resolve against the config NeMo-RL injects at spin-up.
    """
    from nhx.rl.tasks.environment.package import build_policy_model_yaml

    target = out_dir / policy_model_relpath(fmt, server)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(build_policy_model_yaml(), sort_keys=False), encoding="utf-8")
    return target


_GYM_SERVER_TREES = (
    "resources_servers",
    "responses_api_agents",
    "responses_api_models",
    "benchmarks",
    "environments",
    "environment_servers",
)


def server_requirement_lines(pkg_server_dir: Path) -> list[str]:
    """The server's own requirements, without the editable Gym checkout line."""
    reqs = pkg_server_dir / "requirements.txt"
    if not reqs.is_file():
        return []
    lines = []
    for raw in reqs.read_text(encoding="utf-8").splitlines():
        kept = _kept_requirement_line(raw.strip())
        if kept:
            lines.append(kept)
    return lines


def server_closure_requirements(pkg_server_dir: Path, ray_version: str, openai_version: str) -> list[str]:
    """Pins Gym stamps onto the selected server's venv, plus that server's own requirements."""
    return [
        f"ray[default]=={ray_version}",
        f"openai=={openai_version}",
        f"hydra-core{HYDRA_CORE_SPEC}",
        f"omegaconf{OMEGACONF_SPEC}",
        "pip",
        f"setuptools>=61,<{SETUPTOOLS_PKG_RESOURCES_CEILING}",
        "setuptools-scm",
        *server_requirement_lines(pkg_server_dir),
    ]


_NO_WHEEL_RE = re.compile(r"No matching distribution found for (\S+)")


def _build_pure_wheel(requirement: str, wheels: Path) -> None:
    """Build a wheel for a pin that publishes none, e.g. antlr4-python3-runtime.

    Only pure-Python projects are safe to build here: the build host is not the target, so
    anything compiling an extension would produce a wheel for the wrong platform.
    """
    before = set(wheels.glob("*.whl"))
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-cache-dir", "--wheel-dir", str(wheels), requirement],
        check=True,
    )
    for built in set(wheels.glob("*.whl")) - before:
        if not built.stem.endswith("-py3-none-any") and not built.stem.endswith("-py2.py3-none-any"):
            built.unlink()
            raise SystemExit(
                f"{requirement} has no wheel on the index and does not build a pure-Python one "
                f"({built.name}). Building it here would target the build host, not the cluster."
            )
        print(f"Built from sdist: {built.name}", flush=True)


def _download_with_sdist_fallback(download_cmd: list[str], wheels: Path, max_builds: int = 8) -> None:
    """Run pip download, building any pin that publishes no wheel, then retrying."""
    builds = 0
    while True:
        result = subprocess.run(download_cmd, stderr=subprocess.PIPE, text=True)
        if result.returncode == 0:
            return
        sys.stderr.write(result.stderr)
        match = _NO_WHEEL_RE.search(result.stderr)
        if not match:
            raise SystemExit("pip download failed; see the error above.")
        if builds >= max_builds:
            raise SystemExit(f"still missing wheels after building {max_builds} package(s).")
        _build_pure_wheel(match.group(1), wheels)
        builds += 1


def gym_wheel_ships_server_trees(wheel: Path) -> bool:
    with zipfile.ZipFile(wheel) as archive:
        return any(name.split("/", 1)[0] in _GYM_SERVER_TREES for name in archive.namelist())


def drop_image_gym_wheel(wheels: Path) -> None:
    for wheel in wheels.glob("nemo_gym-*.whl"):
        if gym_wheel_ships_server_trees(wheel):
            wheel.unlink()


def write_library_gym_project(gym_root: Path, dest: Path, version: str) -> None:
    project = tomllib.loads((gym_root / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
    dependencies = project.get("dependencies", [])
    dev = project.get("optional-dependencies", {}).get("dev", [])
    source = gym_root / "nemo_gym"
    if not source.is_dir():
        raise SystemExit(f"{gym_root} has no nemo_gym package")

    def array(items: list[str]) -> str:
        return "[\n" + "".join(f"  {json.dumps(item)},\n" for item in items) + "]"

    dest.mkdir(parents=True)
    shutil.copytree(
        source,
        dest / "nemo_gym",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (dest / "pyproject.toml").write_text(
        f"""\
[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "nemo-gym"
version = {json.dumps(version)}
dependencies = {array(dependencies)}

[project.optional-dependencies]
dev = {array(dev)}

[tool.setuptools.packages.find]
where = ["."]
include = ["nemo_gym", "nemo_gym.*"]

# The checkout relies on setuptools-scm's VCS file-finder for configs. This project is a
# copy with no git metadata, so name the non-Python files or the sandbox provider YAMLs
# never land in the wheel.
[tool.setuptools.package-data]
nemo_gym = ["**/*.yaml", "**/*.yml", "**/*.json", "**/*.md", "**/*.txt"]
""",
        encoding="utf-8",
    )


def build_library_gym_wheel(gym_root: Path, dest: Path) -> Path:
    version = nemo_gym_version(gym_root)
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nemo-gym-lib-") as tmp:
        project = Path(tmp) / "nemo-gym"
        write_library_gym_project(gym_root, project, version)
        subprocess.run(
            ["uv", "build", "--wheel", "--no-config", "--out-dir", str(dest), str(project)],
            check=True,
        )
    built = sorted(dest.glob("nemo_gym-*.whl"))
    if len(built) != 1:
        names = ", ".join(path.name for path in built) or "none"
        raise SystemExit(f"expected one nemo-gym library wheel in {dest}, got {names}")
    if gym_wheel_ships_server_trees(built[0]):
        raise SystemExit(f"{built[0].name} contains a Gym server tree")
    return built[0]


def validate_required_wheel_versions(wheels: Path) -> None:
    """Reject a wheelhouse whose resolver backtracked to pre-1.3 Hydra."""
    found: dict[str, set] = {name: set() for name in REQUIRED_WHEEL_SPECS}
    for wheel in wheels.glob("*.whl"):
        try:
            name, version, _, _ = parse_wheel_filename(wheel.name)
        except (InvalidWheelFilename, ValueError):
            continue
        normalized = canonicalize_name(name)
        if normalized in found:
            found[normalized].add(version)

    problems = []
    for name, specifier in REQUIRED_WHEEL_SPECS.items():
        versions = found[name]
        if not versions:
            problems.append(f"missing {name}{specifier}")
            continue
        incompatible = sorted(str(version) for version in versions if version not in specifier)
        if incompatible:
            problems.append(f"{name} has incompatible wheel(s) {', '.join(incompatible)}; expected {specifier}")
    if problems:
        raise SystemExit("invalid wheels-v1 dependency closure: " + "; ".join(problems))


def rl_dependency_policy(nemo_rl_root: Path) -> tuple[list[str], list[str]]:
    """Read the uv limits the Gym host applies when it installs the wheelhouse.

    The host starts in the NeMo-RL tree, so ``uv pip install`` honors that checkout's
    ``[tool.uv]`` override-dependencies and constraint-dependencies. A closure resolved
    without them installs versions the host then rejects.
    """
    pyproject = nemo_rl_root / "pyproject.toml"
    if not pyproject.is_file():
        raise SystemExit(
            f"--nemo-rl-root has no pyproject.toml: {nemo_rl_root}\n"
            "Point it at the NeMo-RL checkout NEMO_RL_REF pins. The training image is built "
            "from that commit, and the Gym host installs this wheelhouse under its uv policy."
        )
    uv_config = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool", {}).get("uv", {})
    missing = [key for key in ("override-dependencies", "constraint-dependencies") if not uv_config.get(key)]
    if missing:
        raise SystemExit(
            f"{pyproject} has no [tool.uv] {', '.join(missing)}. Those tables are what the Gym "
            "host applies during the offline install."
        )
    return (
        _keep_pkg_resources_setuptools(_requirement_strings(uv_config["override-dependencies"])),
        _requirement_strings(uv_config["constraint-dependencies"]),
    )


def _requirement_strings(items: list) -> list[str]:
    """Keep requirement lines and drop package-scoped uv override tables.

    ``override-dependencies`` may name one package and replace only its
    dependencies (``{ package = { name = "...", version = "..." }, dependencies = [...] }``).
    ``uv pip compile --override`` takes requirement strings. Those scoped tables are not
    requirements, and promoting their inner dependencies would apply them to every package.
    """
    lines: list[str] = []
    for item in items:
        if isinstance(item, str):
            lines.append(item)
            continue
        if isinstance(item, dict) and "package" in item:
            continue
        raise SystemExit(f"unsupported uv dependency entry: {item!r}")
    return lines


def _keep_pkg_resources_setuptools(overrides: list[str]) -> list[str]:
    """Intersect a setuptools override with Gym's ``setuptools<81`` server-venv dep."""
    ceiling = SpecifierSet(f"<{SETUPTOOLS_PKG_RESOURCES_CEILING}")
    clamped: list[str] = []
    for item in overrides:
        requirement = Requirement(item)
        if canonicalize_name(requirement.name) != "setuptools":
            clamped.append(item)
            continue
        requirement.specifier &= ceiling
        clamped.append(str(requirement))
    return clamped


def nemo_gym_version_text(text: str) -> str:
    """Read ``__version__`` from Gym's ``package_info.py`` without importing it."""

    def grab(name: str) -> str:
        match = re.search(rf"^{name} = (.+)$", text, re.M)
        if not match:
            raise SystemExit(f"package_info.py has no {name}")
        value = ast.literal_eval(match.group(1))
        return "" if value is None else str(value)

    return f"{grab('MAJOR')}.{grab('MINOR')}.{grab('PATCH')}{grab('PRE_RELEASE')}"


def nemo_gym_version(gym_root: Path) -> str:
    """Version this Gym checkout builds, from its ``package_info.py``."""
    info = gym_root / "nemo_gym" / "package_info.py"
    if not info.is_file():
        raise SystemExit(f"{gym_root} has no nemo_gym/package_info.py")
    return nemo_gym_version_text(info.read_text(encoding="utf-8"))


def locked_package_versions(rl_root: Path) -> dict[str, str]:
    """Every version ``uv.lock`` resolved for the image.

    A library locked once is pinned to that version. A library locked more than once (the
    training image carries a second openai for sglang) uses the version recorded on the
    nemo-gym dependency edge. Packages the lock does not give a single version for are left
    out, so the constraint file stays solvable.
    """
    lock = rl_root / "uv.lock"
    if not lock.is_file():
        raise SystemExit(f"{rl_root} has no uv.lock")
    packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
    nemo_gym = next((pkg for pkg in packages if pkg.get("name") == "nemo-gym"), None)
    if nemo_gym is None:
        raise SystemExit(f"{lock} has no nemo-gym package")

    by_name: dict[str, set[str]] = {}
    for pkg in packages:
        name = pkg.get("name")
        version = pkg.get("version")
        if isinstance(name, str) and isinstance(version, str):
            by_name.setdefault(name, set()).add(version)

    gym_edge: dict[str, set[str]] = {}
    for dep in nemo_gym.get("dependencies", []):
        name = dep.get("name")
        version = dep.get("version")
        if isinstance(name, str) and isinstance(version, str):
            gym_edge.setdefault(name, set()).add(version)

    pins: dict[str, str] = {}
    for name, versions in by_name.items():
        if len(versions) == 1:
            pins[name] = next(iter(versions))
            continue
        chosen = gym_edge.get(name, set())
        if len(chosen) == 1:
            pins[name] = next(iter(chosen))
    return pins


def _skipped_lock_pins(pins: dict[str, str], overrides: list[str]) -> set[str]:
    by_canonical = {canonicalize_name(name): version for name, version in pins.items()}
    skipped: set[str] = set()
    for item in overrides:
        requirement = Requirement(item)
        name = canonicalize_name(requirement.name)
        locked = by_canonical.get(name)
        if locked is None:
            continue
        if requirement.url or (requirement.specifier and Version(locked) not in requirement.specifier):
            skipped.add(name)
    return skipped


def lock_requirement_lines(
    pins: dict[str, str],
    overrides: list[str],
    dependencies: dict[str, set[str]] | None = None,
    *,
    expand_dependencies_of: list[str] | None = None,
) -> list[str]:
    """``name==version`` constraints for the lock.

    A version override that excludes the locked release replaces it. A floor that still
    contains the locked release keeps the pin, so the package cannot float past the image.
    A URL override replaces the distribution entirely. ``expand_dependencies_of`` also
    drops direct dependencies of those overrides, which were resolved for the replaced
    version. Other overrides do not unpin their dependencies.
    """
    skipped = _skipped_lock_pins(pins, overrides)
    if dependencies and expand_dependencies_of:
        for name in _skipped_lock_pins(pins, expand_dependencies_of):
            skipped.update(dependencies.get(name, ()))
    return [f"{name}=={version}" for name, version in sorted(pins.items()) if canonicalize_name(name) not in skipped]


def lock_package_dependencies(rl_root: Path) -> dict[str, set[str]]:
    """Direct dependency names for each package in ``uv.lock``, canonicalized."""
    lock = rl_root / "uv.lock"
    packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
    dependencies: dict[str, set[str]] = {}
    for pkg in packages:
        name = pkg.get("name")
        if not isinstance(name, str):
            continue
        deps = dependencies.setdefault(canonicalize_name(name), set())
        for dep in pkg.get("dependencies") or []:
            dep_name = dep.get("name") if isinstance(dep, dict) else None
            if isinstance(dep_name, str):
                deps.add(canonicalize_name(dep_name))
    return dependencies


def align_requirement_to_lock(requirement_line: str, pins: dict[str, str]) -> str:
    """Use the locked version when a generated requirement excludes it.

    Server ``requirements.txt`` lines are not passed here. Gym installs that file as
    written, so those pins are overrides and the lock constraint yields instead.
    """
    requirement = Requirement(requirement_line)
    locked = next(
        (version for name, version in pins.items() if canonicalize_name(name) == canonicalize_name(requirement.name)),
        None,
    )
    if locked is None or not requirement.specifier or Version(locked) in requirement.specifier:
        return requirement_line
    extras = f"[{','.join(requirement.extras)}]" if requirement.extras else ""
    return f"{requirement.name}{extras}=={locked}"


def _required_lock_pin(pins: dict[str, str], name: str, rl_root: Path) -> str:
    version = pins.get(name)
    if not version:
        raise SystemExit(f"{rl_root / 'uv.lock'} does not pin a single {name} version for nemo-gym")
    return version


def vendor_wheels(
    out_dir: Path,
    pkg_server_dir: Path,
    arch: str,
    ray_version: str,
    openai_version: str,
    nemo_rl_root: Path,
    gym_root: Path,
    extra_requirements: list[str] | None = None,
) -> Path:
    """Resolve and download the offline closure for the selected server.

    Resolution and download are separate steps. ``uv pip compile --python-platform`` picks
    the versions, because environment markers are evaluated during resolution: resolving on
    the build host omits a linux-only dependency (sqlalchemy's greenlet) and can add a
    darwin-only one. ``pip download`` then fetches exactly those pins for the target tags.

    The closure is that server's ``requirements.txt``, the requirements of every other
    server the packaged configs name, the pins Gym adds to every sub-venv, and
    ``nemo-gym[dev]`` from the ``nemo_gym`` library wheel. setuptools is
    capped below 81, the release that removed ``pkg_resources``: Gym pins hydra 1.3,
    which imports it at import time.
    """
    wheels = out_dir / "wheels"
    # Rebuild from empty: pip copies by filename, so a wheel from an earlier run survives
    # whenever the new resolution picks a different version.
    if wheels.exists():
        shutil.rmtree(wheels)
    wheels.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="nemo-gym-wheel-") as built:
        gym_wheel = build_library_gym_wheel(gym_root, Path(built))
        staged = wheels / gym_wheel.name
        shutil.copy2(gym_wheel, staged)
    pins = locked_package_versions(nemo_rl_root)
    server_lines = set(server_requirement_lines(pkg_server_dir))
    server_lines.update(extra_requirements or [])
    requirement_lines = [
        f"nemo-gym[dev] @ file://{staged}",
        *server_closure_requirements(pkg_server_dir, ray_version, openai_version),
    ]
    seen = set(requirement_lines)
    for line in extra_requirements or []:
        if line not in seen:
            requirement_lines.append(line)
            seen.add(line)
    requirements = [
        line if line in server_lines else align_requirement_to_lock(line, pins) for line in requirement_lines
    ]

    overrides, constraints = rl_dependency_policy(nemo_rl_root)
    constraints.extend(
        lock_requirement_lines(
            pins,
            [*overrides, *server_lines],
            lock_package_dependencies(nemo_rl_root),
            expand_dependencies_of=list(server_lines),
        )
    )
    with tempfile.TemporaryDirectory(prefix="closure-") as tmp:
        req_in = Path(tmp) / "requirements.in"
        req_in.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        override = Path(tmp) / "override.txt"
        constraint = Path(tmp) / "constraint.txt"
        override.write_text("\n".join(overrides) + "\n", encoding="utf-8")
        constraint.write_text("\n".join(constraints) + "\n", encoding="utf-8")
        pinned = Path(tmp) / "requirements.txt"
        # --no-config ignores this repo's [tool.uv]. The host applies the RL checkout's,
        # passed as the override and constraint files.
        compile_cmd = [
            "uv",
            "pip",
            "compile",
            str(req_in),
            "--output-file",
            str(pinned),
            "--no-header",
            "--no-config",
            "--override",
            str(override),
            "--constraint",
            str(constraint),
            "--python-platform",
            f"{arch}-unknown-linux-gnu",
            "--python-version",
            TARGET_PYTHON_VERSION,
        ]
        print("Running:", " ".join(compile_cmd), flush=True)
        subprocess.run(compile_cmd, check=True)

        download_cmd = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheels),
            "--no-cache-dir",
            "--only-binary",
            ":all:",
            # Pick up anything built from an sdist below.
            "--find-links",
            str(wheels),
            "--python-version",
            TARGET_PYTHON_VERSION,
            # pip defaults this to the build host's interpreter; the target is CPython
            # regardless of what runs this script. The ABI set is left to pip, which
            # derives it from the implementation and version.
            "--implementation",
            "cp",
        ]
        for tag in (
            f"manylinux_2_39_{arch}",
            f"manylinux_2_28_{arch}",
            f"manylinux_2_17_{arch}",
            f"manylinux2014_{arch}",
        ):
            download_cmd += ["--platform", tag]
        download_cmd += ["-r", str(pinned)]
        print("Running:", " ".join(download_cmd), flush=True)
        _download_with_sdist_fallback(download_cmd, wheels)

    validate_required_wheel_versions(wheels)
    drop_image_gym_wheel(wheels)
    library_wheels = list(wheels.glob("nemo_gym-*.whl"))
    if len(library_wheels) != 1 or gym_wheel_ships_server_trees(library_wheels[0]):
        names = ", ".join(path.name for path in library_wheels) or "none"
        raise SystemExit(f"wheels/ must contain one nemo_gym library wheel, got {names}")
    stray = [f.name for f in wheels.iterdir() if f.is_file() and f.suffix != ".whl"]
    if stray:
        raise SystemExit(f"wheels/ must contain only .whl files, got: {stray}")
    return wheels


def write_manifest(
    out_dir: Path, fmt: str, policy_model: Path, config_paths: list[str], name: str, description: str
) -> Path:
    manifest = out_dir / "nemo-environment.yaml"
    # policy_model first: it defines the server the other configs' refs resolve against.
    entries = "".join(f"  - {p}\n" for p in [policy_model.as_posix(), *config_paths])
    body = f"format: {fmt}\nconfig_paths:\n{entries}metadata:\n  name: {name}\n"
    if description:
        body += f"  description: {description}\n"
    manifest.write_text(body, encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--gym-root",
        help=f"Local NeMo Gym checkout. Gym is not vendored here: git clone {GYM_REPO}",
    )
    parser.add_argument(
        "--server",
        help="Server to package, as '<server_type>/<implementation>', e.g. resources_servers/math_with_judge",
    )
    parser.add_argument(
        "--server-dir",
        help="Server directory outside the Gym checkout. Packaged as resources_servers/<dirname>. "
        "Mutually exclusive with --server. --gym-root is still required.",
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument(
        "--config",
        action="append",
        help="Config filename to load, repeatable (e.g. math_with_judge.yaml). Defaults to "
        "'<implementation>.yaml'. Other configs in the directory usually pair the server with an "
        "agent whose implementation this package does not carry, so they are not included by default.",
    )
    parser.add_argument(
        "--format",
        choices=("wheels-v1", "native-v1"),
        default="wheels-v1",
        help="wheels-v1 vendors the closure and needs no egress at spin-up. native-v1 ships no "
        "wheels and resolves from a package index, so the cluster must allow internet.",
    )
    parser.add_argument(
        "--arch",
        choices=WHEEL_ARCHES,
        default="x86_64",
        help="Architecture of the nodes that run GRPO training (wheels-v1 only). Check with: "
        "kubectl get nodes -o jsonpath='{.items[*].status.nodeInfo.architecture}' "
        "-- amd64 maps to x86_64, arm64 to aarch64.",
    )
    parser.add_argument(
        "--nemo-rl-root",
        type=Path,
        help="NeMo-RL checkout the training image is built from (wheels-v1). Its "
        "[tool.uv] limits the wheelhouse, and its uv.lock pins every library the image shares with it. "
        "The caller fetches the commit NEMO_RL_REF pins.",
    )
    parser.add_argument(
        "--reference-only",
        action="store_true",
        help="Ship the selected configs without the server implementation, which then resolves to "
        "the built-in of the same name in the training image. native-v1 only, and only for a "
        "server the image already provides: nothing can drift between package and image because "
        "there is only one copy of the code.",
    )
    parser.add_argument("--name", help="metadata.name. Defaults to the implementation name.")
    parser.add_argument("--description", default="")
    args = parser.parse_args()

    if args.reference_only and args.format != "native-v1":
        raise SystemExit(
            f"--reference-only is native-v1 only, got {args.format}. The wheels formats vendor a "
            "closure resolved from the server's own requirements.txt, which a package that ships "
            "no server code does not have."
        )

    if bool(args.server) == bool(args.server_dir):
        raise SystemExit("Pass exactly one of --server or --server-dir.")
    if args.server_dir and args.reference_only:
        raise SystemExit(
            "--reference-only runs the training image's built-in server. An out-of-tree "
            "--server-dir is not in that image, so the package has to carry the implementation."
        )

    gym_root = resolve_gym_root(args.gym_root)
    if args.server_dir:
        rel, source = resolve_external_server(args.server_dir)
    else:
        rel = resolve_server(gym_root, args.server)
        source = gym_root / rel
    name = args.name or rel.parts[1].replace("_", "-")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.reference_only:
        pkg_server_dir = copy_server_configs(gym_root, args.out_dir, rel, args.config)
    else:
        pkg_server_dir = copy_server(source, args.out_dir, rel)
    stripped = strip_inline_datasets(pkg_server_dir)
    config_paths = [
        c.relative_to(args.out_dir).as_posix() for c in select_configs(pkg_server_dir, rel.parts[1], args.config)
    ]
    policy_relpath = policy_model_relpath(args.format, rel)
    policy_model = write_policy_model_config(args.out_dir, args.format, rel)
    extra_requirements = (
        referenced_server_requirements(
            gym_root,
            [args.out_dir / path for path in config_paths] + [policy_model],
            rel,
        )
        if args.format == "wheels-v1"
        else []
    )
    nemo_rl_root = None
    ray_version = openai_version = gym_version = None
    wheels = None
    server_wheels = None
    if args.format == "wheels-v1":
        if args.nemo_rl_root is None:
            raise SystemExit("wheels-v1 needs --nemo-rl-root, the NeMo-RL checkout at the commit NEMO_RL_REF pins.")
        nemo_rl_root = args.nemo_rl_root.expanduser().resolve()
        pins = locked_package_versions(nemo_rl_root)
        ray_version = _required_lock_pin(pins, "ray", nemo_rl_root)
        openai_version = _required_lock_pin(pins, "openai", nemo_rl_root)
        gym_version = nemo_gym_version(gym_root)
        print(
            f"image pins: nemo-gym={gym_version} lock_packages={len(pins)} from {nemo_rl_root}",
            flush=True,
        )
        wheels = vendor_wheels(
            args.out_dir,
            pkg_server_dir,
            args.arch,
            ray_version,
            openai_version,
            nemo_rl_root,
            gym_root,
            extra_requirements,
        )
        # Gym builds each server from its own uv.lock, which offline reads only the uv cache; wheels/ cannot hold
        # every lock's versions, so vendor them separately.
        from nhx.rl.tasks.environment.server_locks import vendor_server_wheels

        server_wheels = vendor_server_wheels(
            args.out_dir,
            wheels,
            locked_server_dirs(
                gym_root, pkg_server_dir, rel, [args.out_dir / path for path in config_paths] + [policy_model]
            ),
            args.arch,
        )
    manifest = write_manifest(args.out_dir, args.format, policy_relpath, config_paths, name, args.description)

    stray = [str(p.relative_to(args.out_dir)) for p in args.out_dir.rglob("*.jsonl")]
    if stray:
        raise SystemExit(f"validation rejects *.jsonl inside the package, found: {stray}")

    print(
        json.dumps(
            {
                "environment_root": str(args.out_dir),
                "format": args.format,
                "reference_only": args.reference_only,
                "name": name,
                "server": rel.as_posix(),
                "manifest": str(manifest),
                "policy_model_config": str(policy_model),
                "config_paths": [policy_relpath.as_posix(), *config_paths],
                "datasets_blocks_stripped": stripped,
                "arch": args.arch if wheels else None,
                "nemo_rl_root": str(nemo_rl_root) if nemo_rl_root else None,
                "nemo_gym_version": gym_version,
                "ray_version": ray_version,
                "openai_version": openai_version,
                "wheel_count": len(list(wheels.glob("*.whl"))) if wheels else 0,
                "server_wheel_count": len(list(server_wheels.glob("*.whl"))) if server_wheels else 0,
                "next": [f"{Path(sys.executable).parent / 'pi-to-gym-conversion'} --validate-only {args.out_dir}"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
