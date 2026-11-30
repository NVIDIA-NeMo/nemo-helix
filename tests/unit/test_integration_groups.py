# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that integration grouping neither drops nor duplicates collected tests."""

import json
import re
from pathlib import Path, PurePath

import pytest
import yaml

from tests import integration_groups
from tests.integration_groups import INTEGRATION_GROUPS, integration_group

pytest_plugins = ["pytester"]

_REPO_ROOT = Path(__file__).resolve().parents[2]

_INTEGRATION_TEST = "import pytest\n@pytest.mark.integration\n@pytest.mark.xdist_group('shared-service-pool')\ndef test_integration(): pass\n"

# In-process pytester shares sys.modules with the outer suite. Use unique
# probe names so already-imported real test modules cannot replace these.
_PROBES = {
    "services/core/auth/tests/test_group_probe_auth.py": "auth",
    "services/core/jobs/tests/integration/test_group_probe_jobs.py": "core",
    "services/core/models/tests/test_group_probe_models.py": "core",
    "services/core/secrets/tests/test_group_probe_secrets.py": "core",
    "tests/auth/test_group_probe_root_auth.py": "auth",
    "services/intake/tests/test_group_probe_intake.py": "services",
    "plugins/nemo-evals/tests/test_group_probe_evals.py": "platform",
    "plugins/nemo-agents/tests/test_group_probe_agents.py": "platform",
    "tests/integration/test_group_probe_root.py": "platform",
}


def _setup(pytester: pytest.Pytester) -> None:
    pytester.makeini(
        "[pytest]\naddopts = --import-mode=importlib\n"
        "markers =\n    integration: integration test\n    xdist_group: resource group\n"
    )
    pytester.makeconftest(
        "import json\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "pytest_plugins = ['tests.integration_groups']\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        if '/integration/' in str(item.fspath):\n"
        "            item.add_marker(pytest.mark.integration)\n"
        "def pytest_collection_finish(session):\n"
        "    selected = {item.nodeid: [mark.name for mark in item.iter_markers()] for item in session.items}\n"
        "    Path('selected.json').write_text(json.dumps(selected))\n"
    )


def _write(pytester: pytest.Pytester, relative: str, source: str) -> None:
    path = pytester.path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)


def _collect(pytester: pytest.Pytester, *args: str) -> dict[str, list[str]]:
    assert pytester.runpytest("--collect-only", "-q", *args).ret == pytest.ExitCode.OK
    return json.loads((pytester.path / "selected.json").read_text())


def test_groups_preserve_integration_collection(pytester: pytest.Pytester) -> None:
    _setup(pytester)
    for relative in _PROBES:
        source = _INTEGRATION_TEST
        if "/integration/" in relative:
            # Marked by its directory, like the repo's conftests do.
            source = source.replace("@pytest.mark.integration\n", "")
        _write(pytester, relative, source)
    pytester.makepyfile(test_group_probe_unit="def test_unit(): pass")
    baseline = _collect(pytester, "-m", "integration")
    selections = {
        group: _collect(pytester, "-m", "integration", f"--integration-group={group}") for group in INTEGRATION_GROUPS
    }

    assert len(baseline) == len(_PROBES)
    assert all("xdist_group" in markers for markers in baseline.values())
    for group, selected in selections.items():
        assert selected, group
        assert {nodeid.split("::")[0] for nodeid in selected} == {p for p, g in _PROBES.items() if g == group}
    for group, selected in selections.items():
        for other, other_selected in selections.items():
            if group != other:
                assert selected.keys().isdisjoint(other_selected)
    assert {nodeid: marks for selected in selections.values() for nodeid, marks in selected.items()} == baseline


def test_group_skips_files_without_integration_tests(pytester: pytest.Pytester) -> None:
    _setup(pytester)
    _write(pytester, "services/core/auth/tests/test_group_probe_marked.py", _INTEGRATION_TEST)
    # Importing either file fails, so collecting the group proves neither was imported.
    _write(pytester, "services/core/auth/tests/test_group_probe_unit_only.py", "raise RuntimeError\n")
    _write(pytester, "services/intake/tests/integration/test_group_probe_other.py", "raise RuntimeError\n")

    assert list(_collect(pytester, "-m", "integration", "--integration-group=auth")) == [
        "services/core/auth/tests/test_group_probe_marked.py::test_integration"
    ]
    assert pytester.runpytest("--collect-only", "-q", "-m", "integration").ret == pytest.ExitCode.INTERRUPTED


@pytest.mark.parametrize("marker_expression", ["integration", "not integration"])
def test_collection_fails_when_skipping_would_miss_an_integration_test(
    pytester: pytest.Pytester, marker_expression: str
) -> None:
    _setup(pytester)
    pytester.syspathinsert()
    _write(pytester, "probe_marks.py", "import pytest\nslow_suite = pytest.mark.integration\n")
    _write(
        pytester,
        "services/core/auth/tests/test_group_probe_indirect.py",
        "from probe_marks import slow_suite\n@slow_suite\ndef test_indirect(): pass\n",
    )

    result = pytester.runpytest("--collect-only", "-q", "-p", "no:cacheprovider", "-m", marker_expression)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*would skip these files*test_group_probe_indirect.py*"])


def test_group_runs_slowest_scopes_first(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(pytester)
    fast = "services/core/models/tests/integration/test_group_probe_fast.py"
    slow = "services/core/models/tests/integration/test_group_probe_slow.py"
    _write(pytester, fast, "def test_one(): pass\ndef test_two(): pass\n")
    _write(pytester, slow, "def test_slow(): pass\n")
    monkeypatch.setitem(integration_groups.SLOW_TEST_FILE_SECONDS, slow, 60.0)

    assert list(_collect(pytester, "-m", "integration")) == [
        f"{fast}::test_one",
        f"{fast}::test_two",
        f"{slow}::test_slow",
    ]
    assert list(_collect(pytester, "-m", "integration", "--integration-group=core")) == [
        f"{slow}::test_slow",
        f"{fast}::test_one",
        f"{fast}::test_two",
    ]


def test_every_path_lands_in_exactly_one_group() -> None:
    assert integration_groups.DEFAULT_GROUP in INTEGRATION_GROUPS
    for prefixes in INTEGRATION_GROUPS.values():
        for prefix in prefixes:
            assert integration_group(PurePath(prefix, "tests", "test_x.py")) in INTEGRATION_GROUPS
    assert integration_group(PurePath("services/core/authz/tests/test_x.py")) == "core"
    assert integration_group(PurePath("packages/nhx_common/tests/test_x.py")) == integration_groups.DEFAULT_GROUP


def test_slow_test_files_exist() -> None:
    for relative in integration_groups.SLOW_TEST_FILE_SECONDS:
        assert (_REPO_ROOT / relative).is_file(), relative


def test_ci_runs_and_reports_every_group() -> None:
    workflow = yaml.safe_load((_REPO_ROOT / ".github/workflows/ci.yaml").read_text())
    jobs = workflow["jobs"]
    assert jobs["python-integration-test"]["strategy"]["matrix"]["group"] == list(INTEGRATION_GROUPS)
    combine = next(step for step in jobs["coverage-comment"]["steps"] if step.get("id") == "combine-integration")
    match = re.search(r"for group in ([^;]+); do", combine["run"])
    assert match is not None
    assert match.group(1).split() == list(INTEGRATION_GROUPS)
    fail = next(step for step in jobs["coverage-comment"]["steps"] if "steps.combine-integration" in step.get("if", ""))
    assert "exit 1" in fail["run"]
