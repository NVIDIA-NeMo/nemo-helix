# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Path-based integration groups, balanced using CI JUnit durations.

``--integration-group`` makes a CI runner collect only its own group's test files, and of those
only the files that can hold integration tests (see ``may_hold_integration_tests``). Collecting the
whole suite on every xdist worker to keep a few percent of it took about 4 minutes per group.
The group then runs its slowest scopes first, so no worker is left alone with a long test at the end.
Default/local integration runs still collect and run the whole suite.
"""

from collections.abc import Generator, Iterable
from fnmatch import fnmatch
from functools import cache
from pathlib import Path, PurePath

import pytest

#: Each group's path prefixes, relative to the repo root. The longest matching prefix wins; a path no
#: prefix claims belongs to ``DEFAULT_GROUP``. Rebalance with CI JUnit durations when one group
#: becomes the lane's long pole. The names are neutral on purpose: a balanced split mixes unrelated
#: paths, and a name describing them goes stale at the next rebalance. Keep the CPU-heavy auth suites
#: (services/core/auth and tests/auth) in different groups: together they push
#: test_task_authorization past the 120 s per-test timeout.
INTEGRATION_GROUPS: dict[str, tuple[str, ...]] = {
    "shard-1": ("services/core/auth", "services/core/inference-gateway", "services/core/jobs"),
    "shard-2": ("services/core/models", "services/core/secrets", "services/core/files", "plugins/nemo-evals"),
    "shard-3": ("services",),
    # Plugins, packages and root tests.
    "shard-4": (),
}
DEFAULT_GROUP = "shard-4"

#: Mean seconds per test for the slowest integration test files in CI (JUnit, Nov 2026). A group
#: runs scopes (an xdist group, or one test) in order of their summed weight, so these start first.
#: Any other test weighs ``DEFAULT_TEST_SECONDS``. Stale numbers only cost time, never coverage.
SLOW_TEST_FILE_SECONDS: dict[str, float] = {
    "tests/auth/integration/test_jobs_auth.py": 49.6,
    "tests/auth/test_task_authorization.py": 45.0,
    "services/core/auth/tests/integration/test_account_identity_migration.py": 33.2,
    "services/intake/tests/integration/test_local_clickhouse_provisioning.py": 29.1,
    "plugins/nemo-evals/tests/integration/test_harbor_plugin_run.py": 30.5,
    "services/core/auth/tests/integration/test_delegated_permission_enforcement.py": 25.8,
    "services/core/auth/tests/test_workload_secret_access.py": 25.7,
    "services/core/models/tests/integration/test_workspace_iam_models_isolation.py": 22.8,
    "plugins/nemo-agents/tests/integration/test_agent_labels_integration.py": 18.3,
    "services/core/secrets/tests/integration/test_secrets_with_auth.py": 14.3,
    "plugins/nemo-evals/tests/integration/test_agent_evaluate_job.py": 11.1,
    "plugins/nemo-agents/tests/integration/test_execute_job_gateway_auth.py": 9.4,
}
DEFAULT_TEST_SECONDS = 0.5

#: Every conftest that auto-marks integration tests does so for files under a directory of this name.
_INTEGRATION_DIR = "/integration/"


def integration_group(path: PurePath) -> str:
    """Assign a path relative to the repo root to its group."""
    posix = path.as_posix()
    best, best_length = DEFAULT_GROUP, -1
    for group, prefixes in INTEGRATION_GROUPS.items():
        for prefix in prefixes:
            if (posix == prefix or posix.startswith(f"{prefix}/")) and len(prefix) > best_length:
                best, best_length = group, len(prefix)
    return best


@cache
def may_hold_integration_tests(path: Path) -> bool:
    """Whether a test file can collect integration tests.

    The conftests mark tests under an ``integration`` directory; anywhere else, the file has to name
    the mark itself (``pytestmark = pytest.mark.integration`` or ``@pytest.mark.integration``).
    ``pytest_deselected`` below fails any collection that finds an integration test this misses.
    """
    return _INTEGRATION_DIR in str(path) or b"mark.integration" in path.read_bytes()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--integration-group",
        choices=tuple(INTEGRATION_GROUPS),
        default=None,
        help="Run one duration-balanced integration group (requires -m integration).",
    )


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("integration_group") is not None:
        # Keep the longest-first order from pytest_collection_modifyitems; xdist would re-sort
        # scopes by test count.
        config.option.loadscopereorder = False


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    group = config.getoption("integration_group")
    if group is None:
        return None
    # Files only: directories stay collected, so every conftest still loads. Some conftests mark
    # tests outside their own directory (xdist groups, service pools).
    if not any(fnmatch(collection_path.name, pattern) for pattern in config.getini("python_files")):
        return None
    if integration_group(collection_path.relative_to(config.rootpath)) != group:
        return True
    return None if may_hold_integration_tests(collection_path) else True


def _check_skippable_files_hold_no_integration_tests(items: Iterable[pytest.Item]) -> None:
    missed = sorted(
        {
            str(item.path)
            for item in items
            if item.get_closest_marker("integration") is not None and not may_hold_integration_tests(item.path)
        }
    )
    if missed:
        raise pytest.UsageError(
            "--integration-group would skip these files, yet they hold integration tests: "
            + ", ".join(missed)
            + ". Name the mark in the file (pytestmark = pytest.mark.integration) or move it under an"
            " integration/ directory."
        )


def pytest_deselected(items: list[pytest.Item]) -> None:
    # Unit runs deselect every integration test, so the required unit lane checks the whole suite.
    _check_skippable_files_hold_no_integration_tests(items)


def _scope(item: pytest.Item) -> str:
    # Matches xdist's LoadGroupScheduling: an xdist_group suffix, else the test itself.
    return item.nodeid.rsplit("@", 1)[-1] if "@" in item.nodeid else item.nodeid


def _run_longest_scopes_first(items: list[pytest.Item], rootpath: Path) -> None:
    scopes: dict[str, list[pytest.Item]] = {}
    for item in items:
        scopes.setdefault(_scope(item), []).append(item)

    def weight(item: pytest.Item) -> float:
        return SLOW_TEST_FILE_SECONDS.get(item.path.relative_to(rootpath).as_posix(), DEFAULT_TEST_SECONDS)

    ordered = sorted(scopes.values(), key=lambda scope: -sum(weight(item) for item in scope))
    items[:] = [item for scope in ordered for item in scope]


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Generator[None, None, None]:
    # Run last, after auto-marking, -m deselection, and service-pool expansion.
    yield
    _check_skippable_files_hold_no_integration_tests(items)
    group = config.getoption("integration_group")
    if group is None:
        return
    if any(item.get_closest_marker("integration") is None for item in items):
        raise pytest.UsageError("--integration-group requires integration-only collection (use -m integration)")
    selected = []
    deselected = []
    for item in items:
        target = selected if integration_group(item.path.relative_to(config.rootpath)) == group else deselected
        target.append(item)
    config.hook.pytest_deselected(items=deselected)
    _run_longest_scopes_first(selected, config.rootpath)
    items[:] = selected
