# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import runpy
from pathlib import Path

import pytest


@pytest.fixture
def selector_module():
    return runpy.run_path(str(Path(__file__).resolve().parents[3] / "scripts/skill-test.py"))


def test_explicit_invocation_beats_incidental_overlap(selector_module, tmp_path):
    skill = selector_module["Skill"]
    archive = skill("archive", tmp_path, "Compress files.")
    inspect = skill("inspect", tmp_path, "Inspect a directory of nested image files.")
    selector = selector_module["Selector"]([inspect, archive])
    assert selector.select("Please run the archive skill on a directory of nested image files.") == archive
    assert selector.select("/archive") == archive


def test_related_inflections_and_abstention(selector_module, tmp_path):
    skill = selector_module["Skill"]
    compress = skill("pack", tmp_path, "Compresses images.")
    view = skill("view", tmp_path, "View images.")
    selector = selector_module["Selector"]([view, compress])
    assert selector.select("Compressing an image") == compress
    assert selector.select("Where is Saturn?") is None
    assert selector.select("images") is None  # Equally supported, regardless of catalog order.


@pytest.mark.parametrize(("selection", "should_pass"), [("build", True), ("guide", True), ("scan", False)])
def test_only_named_alternatives_pass(selector_module, tmp_path, selection, should_pass):
    skills = [selector_module["Skill"](name, tmp_path, name) for name in ("build", "guide", "scan")]
    case = {"type": "implicit", "prompt": selection, "expected_skill": "guide", "also_accept": ["build"]}
    (tmp_path / "tests.json").write_text(json.dumps({"tests": [case]}))
    passed, failed, _ = selector_module["run_tests"](tmp_path, selector_module["Selector"](skills))
    assert (passed, failed) == (int(should_pass), int(not should_pass))
