# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for the ``agents-secure`` PII scanner's metadata guards."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from nemo_agents_plugin.skills import skills_dir

_SCRIPT = skills_dir() / "agents-secure" / "resources" / "pii_scan.py"


def _load_pii_scan() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pii_scan", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pii_scan = _load_pii_scan()


def _counts(tmp_path: Path, text: str) -> dict[str, int]:
    sample = tmp_path / "trace.jsonl"
    sample.write_text(text)
    return pii_scan.scan_paths([str(sample)]).counts_by_type


@pytest.mark.parametrize(
    "text",
    [
        '{"trace_id": "4bf92f35", "ts": "2026-12-18T01:36:00Z", "msg": "SSN 123-45-6789 phone 555-867-5309"}',
        "trace_id=4bf92f35 span_id=00f067aa 2026-12-18T01:36:00.123Z ssn 123-45-6789 call 555-867-5309",
        '{\\"request_id\\": \\"r-1\\", \\"note\\": \\"ssn 123-45-6789, phone 555-867-5309\\"}',
        "2026-12-18T01:36:00Z 123-45-6789 555-867-5309 run_id: 42",
        '{"trace_id": "4bf92f35", "msg": "SSN 123-45-6789 call (555) 867-5309"}',
        '{"customer_uuid": "123-45-6789", "user_uuid": "555-867-5309"}',
        "trace_id=abc\n123-45-6789\nspan_id=def\n555-867-5309",
    ],
)
def test_pii_beside_trace_metadata_is_detected(tmp_path: Path, text: str) -> None:
    assert _counts(tmp_path, text) == {"ssn": 1, "phone": 1}


@pytest.mark.parametrize(
    "text",
    [
        '{"trace_id": "123-45-6789"}',
        '{"uuid": "123-45-6789"}',
        '{"span_id": "555-867-5309"}',
        "x-request-id: 555-867-5309",
        'job_id = "123-45-6789"',
        '{\\"trace_id\\": \\"123-45-6789\\"}',
        '{"trace_id": "req-123-45-6789"}',
        '{"trace_id": "req.123-45-6789"}',
        '{"request_id": "urn:req:555-867-5309"}',
    ],
)
def test_metadata_value_itself_is_ignored(tmp_path: Path, text: str) -> None:
    assert _counts(tmp_path, text) == {}


@pytest.mark.parametrize(
    ("text", "hit_type", "value"),
    [
        ('trace_id: "123-45-6789" user typed 123-45-6789', "ssn", "123-45-6789"),
        ('span_id: "555-867-5309" user typed 555-867-5309', "phone", "555-867-5309"),
    ],
)
def test_pii_repeated_after_metadata_value_is_detected(tmp_path: Path, text: str, hit_type: str, value: str) -> None:
    sample = tmp_path / "trace.jsonl"
    sample.write_text(text)
    result = pii_scan.scan_paths([str(sample)])

    assert result.counts_by_type == {hit_type: 1}
    assert result.hits[0]["column"] == text.rindex(value) + 1
