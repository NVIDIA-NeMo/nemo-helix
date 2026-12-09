# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stdlib modules no fresh interpreter loads at startup stand in for heavy packages."""

import json

import pytest
from nhx.testing import import_probe
from nhx.testing.import_probe import probe_imports

GUARDED = ["colorsys", "fractions"]


@pytest.fixture
def interpreters(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the probe names each interpreter ran."""
    runs: list[list[str]] = []
    real_run = import_probe.run

    def run(*args, **kwargs):
        runs.append([probe["name"] for probe in json.loads(kwargs["input"])["probes"]])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(import_probe, "run", run)
    return runs


def test_passing_probes_share_one_interpreter(interpreters: list[list[str]]) -> None:
    outcomes = probe_imports({"json": "import json", "string": "import string"}, GUARDED)

    assert all(outcome.ok for outcome in outcomes.values())
    assert len(interpreters) == 1


def test_each_probe_from_the_first_import_on_is_judged_alone(interpreters: list[list[str]]) -> None:
    probes = {
        "before": "import string",
        "culprit": "import colorsys",
        "clean": "import json",
        "repeat": "import colorsys",
    }

    outcomes = probe_imports(probes, GUARDED)

    assert [name for name, outcome in outcomes.items() if not outcome.ok] == ["culprit", "repeat"]
    assert interpreters == [list(probes), ["culprit"], ["clean"], ["repeat"]]
    assert outcomes["culprit"].report().startswith("culprit imported colorsys\n")
    assert "this probe imported colorsys" in outcomes["culprit"].report()
    assert "culprit, which ran before it, imported colorsys" in outcomes["repeat"].report()


def test_errors_and_crashes_fail_only_their_probe() -> None:
    probes = {"raises": "raise ValueError('boom')", "crashes": "import os; os._exit(3)", "after": "import json"}

    outcomes = probe_imports(probes, GUARDED)

    assert "ValueError: boom" in outcomes["raises"].report()
    assert "exit status 3" in outcomes["crashes"].report()
    assert outcomes["after"].ok


def test_setup_and_environment_reach_every_probe(interpreters: list[list[str]]) -> None:
    setup = "import os\nmarker = os.environ['IMPORT_PROBE_MARKER']"
    probes = {"first": "assert marker == 'set'", "second": "assert marker == 'set'"}

    outcomes = probe_imports(probes, GUARDED, setup=setup, extra_env={"IMPORT_PROBE_MARKER": "set"})

    assert all(outcome.ok for outcome in outcomes.values()), [outcome.report() for outcome in outcomes.values()]
    assert len(interpreters) == 1
