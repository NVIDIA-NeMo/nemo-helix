# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Path-based unit test groups, balanced using CI JUnit durations.

A group runs only its own ``testpaths``. pytest.ini loads this plugin with ``-p`` so that
``pytest_load_initial_conftests`` narrows the run before pytest imports the conftests under every
``testpaths`` entry; each xdist worker repeats that import, and the other groups' conftests pull in
whole plugin stacks. ``pytest_ignore_collect`` also skips other groups' files, for runs that name
their own paths. Default/local runs still execute the whole suite.
"""

import glob
from fnmatch import fnmatch
from pathlib import Path

import pytest

UNIT_GROUPS = ("core", "core-services", "plugins", "misc")

# Test directories assigned by more than their top-level prefix, so the legs finish together. All seconds
# here are approximate JUnit sums on py3.14 (the slowest leg: coverage on) from Dec 8-9 main runs; they
# drift as tests change, so re-measure before rebalancing. Before nhx_evals_sdk and nemo_helix_ext moved,
# across 4 workers per leg: core ~448 s, core-services ~366 s, plugins ~609 s, misc ~581 s. Plugins and
# misc also spend 60-70 s per worker on collection, against about 15 s for core, so they shed the two
# packages even though core then holds more test time. jobs (~284 s) and files (~164 s) each hold one
# module of about 150-175 s that loadscope pins to a single worker, so they stay together in core.
_ASSIGNED = {
    ("services", "core", "auth"): "core-services",  # ~222 s
    ("services", "core", "entities"): "core-services",  # ~54 s
    ("services", "core", "inference-gateway"): "core-services",  # ~37 s
    ("services", "core", "secrets"): "core-services",  # ~26 s
    ("services", "core", "models"): "core-services",  # ~26 s
    ("services", "core", "mcp"): "core-services",  # ~1 s
    ("packages", "nhx_evals_sdk"): "core-services",  # ~111 s, from plugins
    ("services", "core"): "core",
    ("packages", "nemo_helix_ext"): "core",  # ~110 s, from misc
    ("plugins",): "plugins",
}


def unit_group(path: Path) -> str:
    """Assign a test path relative to the repo root: the first matching prefix wins, else misc."""
    for prefix, group in _ASSIGNED.items():
        if path.parts[: len(prefix)] == prefix:
            return group
    return "misc"


def unit_group_testpaths(testpaths: list[str], group: str, rootpath: Path) -> list[str]:
    """Expand ``testpaths`` as pytest does (from the rootdir), keeping the group's entries as written.

    An absolute entry is grouped by its path relative to the rootdir, like a relative one.
    """
    expanded = [match for entry in testpaths for match in sorted(glob.iglob(entry, recursive=True))]
    return [path for path in expanded if unit_group(_relative_to_root(Path(path), rootpath)) == group]


def _relative_to_root(path: Path, rootpath: Path) -> Path:
    return path.relative_to(rootpath) if path.is_absolute() and path.is_relative_to(rootpath) else path


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--unit-group",
        choices=UNIT_GROUPS,
        default=None,
        help="Run only the test files in one duration-balanced unit group.",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, args: list[str]) -> None:
    namespace = early_config.known_args_namespace
    group = namespace.unit_group
    # pytest falls back to testpaths only without path arguments, and only from the rootdir.
    if (
        group is None
        or namespace.file_or_dir
        or namespace.pyargs
        or early_config.invocation_params.dir != early_config.rootpath
    ):
        return
    paths = unit_group_testpaths(early_config.getini("testpaths"), group, early_config.rootpath)
    # The initial conftests come from the namespace; the run's own paths come from `args`.
    namespace.file_or_dir = paths
    args.extend(paths)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    group = config.getoption("unit_group")
    if group is None or not any(fnmatch(collection_path.name, p) for p in config.getini("python_files")):
        return None
    return True if unit_group(collection_path.relative_to(config.rootpath)) != group else None
