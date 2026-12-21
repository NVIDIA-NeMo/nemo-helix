# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that unit groups neither drop nor duplicate collected tests, nor import other groups."""

import json
from pathlib import Path

import pytest

from tests.unit_groups import UNIT_GROUPS, unit_group, unit_group_testpaths

pytest_plugins = ["pytester"]


@pytest.mark.parametrize(
    ("path", "group"),
    [
        ("services/core/jobs/tests/test_x.py", "core"),
        ("services/core/files/tests/test_x.py", "core"),
        ("services/core/tests/test_x.py", "core"),
        ("services/core/auth/tests/test_x.py", "core-services"),
        ("services/core/mcp/tests/unit/test_x.py", "core-services"),
        ("packages/nhx_evals_sdk/tests/test_x.py", "core-services"),
        ("packages/nemo_helix_ext/tests/test_x.py", "core"),
        ("plugins/nemo-evals/tests/test_x.py", "plugins"),
        ("packages/nhx_common/tests/test_x.py", "misc"),
        ("services/intake/tests/test_x.py", "misc"),
    ],
)
def test_unit_group(path: str, group: str) -> None:
    assert unit_group(Path(path)) == group


def test_absolute_testpaths_are_grouped_from_the_rootdir(tmp_path: Path) -> None:
    jobs, filesets = tmp_path / "services/core/jobs/tests", tmp_path / "packages/filesets/tests"
    jobs.mkdir(parents=True)
    filesets.mkdir(parents=True)
    testpaths = [str(jobs), str(filesets)]
    assert unit_group_testpaths(testpaths, "core", tmp_path) == [str(jobs)]
    assert unit_group_testpaths(testpaths, "misc", tmp_path) == [str(filesets)]


def _collect(pytester: pytest.Pytester, *args: str) -> tuple[list[str], set[str]]:
    imports = pytester.path / "imported.txt"
    imports.write_text("")
    assert pytester.runpytest("--collect-only", "-q", *args).ret == pytest.ExitCode.OK
    return json.loads((pytester.path / "selected.json").read_text()), set(imports.read_text().split())


def test_groups_partition_collection_without_importing_other_groups(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\naddopts = --import-mode=importlib\n")
    pytester.makeconftest(
        "import json\n"
        "from pathlib import Path\n"
        "pytest_plugins = ['tests.unit_groups']\n"
        "def pytest_collection_finish(session):\n"
        "    Path('selected.json').write_text(json.dumps([i.nodeid for i in session.items]))\n"
    )
    # Unique probe names: in-process pytester shares sys.modules with the outer suite.
    for n, directory in enumerate(
        4 * ["services/core/jobs", "services/core/auth", "plugins/nemo-evals", "packages/nhx_common"]
    ):
        path = pytester.path / directory / "tests" / f"test_unit_group_probe_{n}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"open({str(pytester.path / 'imported.txt')!r}, 'a').write('{path.stem} ')\n"
            "def test_a(): pass\ndef test_b(): pass\n"
        )

    baseline, all_imported = _collect(pytester)
    groups = [_collect(pytester, f"--unit-group={group}") for group in UNIT_GROUPS]

    assert len(baseline) == 32 and len(all_imported) == 16
    assert sorted(sum((items for items, _ in groups), [])) == sorted(baseline)
    for items, imported in groups:
        assert len(items) == 8
        assert imported == {item.split("::")[0].rsplit("/", 1)[-1].removesuffix(".py") for item in items}


def test_group_loads_only_its_own_testpaths_conftests(pytester: pytest.Pytester) -> None:
    directories = {
        "core": "services/core/jobs",
        "core-services": "services/core/auth",
        "plugins": "plugins/nemo-evals",
        "misc": "packages/nhx_common",
    }
    testpaths = "\n    ".join(
        ["services/core/jobs/tests", "services/core/auth/tests", "plugins/*/tests", "packages/nhx_common/tests"]
    )
    pytester.makeini(
        f"[pytest]\naddopts = -p tests.unit_groups --import-mode=importlib\ntestpaths =\n    {testpaths}\n"
    )
    imports = pytester.path / "imported.txt"
    for n, directory in enumerate(directories.values()):
        tests_dir = pytester.path / directory / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "conftest.py").write_text(f"open({str(imports)!r}, 'a').write('{directory} ')\n")
        (tests_dir / f"test_unit_group_conftest_probe_{n}.py").write_text("def test_a(): pass\n")

    def imported_conftests(*args: str, ret: pytest.ExitCode = pytest.ExitCode.OK) -> list[str]:
        imports.write_text("")
        assert pytester.runpytest("--collect-only", "-q", *args).ret == ret
        return sorted(imports.read_text().split())

    assert imported_conftests() == sorted(directories.values())
    for group, directory in directories.items():
        assert imported_conftests(f"--unit-group={group}") == [directory]
    # Paths named on the command line are the run's own: the group only filters their files.
    named = imported_conftests("--unit-group=core", "plugins/nemo-evals/tests", ret=pytest.ExitCode.NO_TESTS_COLLECTED)
    assert named == ["plugins/nemo-evals"]


def test_unknown_group_is_a_usage_error(pytester: pytest.Pytester) -> None:
    pytester.makeconftest("pytest_plugins = ['tests.unit_groups']\n")
    assert pytester.runpytest("--unit-group=other").ret == pytest.ExitCode.USAGE_ERROR
