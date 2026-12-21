# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Datadog JUnit report copy."""

import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "normalize_e2e_junit.py"


class NormalizeE2EJUnitTests(unittest.TestCase):
    def test_only_generated_terminal_suffixes_are_removed(self) -> None:
        report = """<testsuites><testsuite name="pytest" tests="5" failures="1" errors="1" skipped="1">
  <testcase classname="e2e.test_api" name="test_api[slow]@e2e-pool-012345abcdef" time="2.5">
    <failure message="assertion failed">detail mentioning @e2e-pool-012345abcdef</failure>
  </testcase>
  <testcase classname="e2e.test_api" name="test_api[fast]@e2e-pool-fedcba543210" time="1.0">
    <error message="fixture error" />
  </testcase>
  <testcase classname="e2e.test_api" name="test_skip@e2e-pool-012345abcdef" time="0">
    <skipped message="not supported" />
  </testcase>
  <testcase classname="e2e.test_api" name="test_literal[@e2e-pool-012345abcdef]" time="0.3" />
  <testcase classname="e2e.test_api" name="test_group@e2e-pool-short" time="0.3" />
</testsuite></testsuites>"""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "report.xml"
            destination = Path(directory) / "report-datadog.xml"
            source.write_text(report, encoding="utf-8")

            subprocess.run([sys.executable, str(SCRIPT), str(source), str(destination)], check=True)

            self.assertEqual(source.read_text(encoding="utf-8"), report)
            expected = ET.fromstring(report)
            cases = list(expected.iter("testcase"))
            cases[0].set("name", "test_api[slow]")
            cases[1].set("name", "test_api[fast]")
            cases[2].set("name", "test_skip")
            self.assertEqual(ET.tostring(ET.parse(destination).getroot()), ET.tostring(expected))


if __name__ == "__main__":
    unittest.main()
