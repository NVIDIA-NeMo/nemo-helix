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

UNIT_GROUPS = ("core", "plugins", "misc")


def unit_group(path: Path) -> str:
    """Assign a test path relative to the repo root."""
    if path.parts[:2] == ("services", "core"):
        return "core"
    if path.parts[:1] == ("plugins",):
        return "plugins"
    return "misc"


def unit_group_testpaths(testpaths: list[str], group: str) -> list[str]:
    """Expand ``testpaths`` as pytest does (relative to the rootdir), keeping the group's entries."""
    expanded = [match for entry in testpaths for match in sorted(glob.iglob(entry, recursive=True))]
    return [path for path in expanded if unit_group(Path(path)) == group]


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
    paths = unit_group_testpaths(early_config.getini("testpaths"), group)
    # The initial conftests come from the namespace; the run's own paths come from `args`.
    namespace.file_or_dir = paths
    args.extend(paths)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    group = config.getoption("unit_group")
    if group is None or not any(fnmatch(collection_path.name, p) for p in config.getini("python_files")):
        return None
    return True if unit_group(collection_path.relative_to(config.rootpath)) != group else None
