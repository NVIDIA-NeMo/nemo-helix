# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "src/nemo_agents_plugin/skills/agents-secure/resources/pii_scan.py"


def _load_pii_scan() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pii_scan", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pii_scan = _load_pii_scan()

EMAIL = "jane.doe@example.com"
GITHUB_PAT = "ghp_" + "Zq7Lm2Xv9Kd4Rt8Bn3Wc6Yh1Jf5Gs0PaUeOi"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"


def _scan_report(tmp_path: Path, text: str, capsys: pytest.CaptureFixture[str]) -> str:
    sample = tmp_path / "trace.jsonl"
    sample.write_text(text)
    assert pii_scan.main([str(sample)]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ("hit_type", "raw"),
    [
        ("email", EMAIL),
        ("ssn", "123-45-6789"),
        ("phone", "415-555-0132"),
        ("credit_card", "4111111111111111"),
        ("aws_access_key_id", AWS_KEY),
        ("github_pat_classic", GITHUB_PAT),
        ("openai_api_key", "sk-" + "Ab3dEf6hIj9lMn2pQr5tUv8x"),
        ("jwt", "eyJ" + "hbGciOiJIUzI1" + ".eyJzdWIiOiIxMjM0NTY3" + ".SflKxwRJSMeKKF2QT4"),
    ],
)
def test_report_never_contains_raw_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hit_type: str, raw: str
) -> None:
    report = _scan_report(tmp_path, f'{{"msg": "contact {raw} today"}}\n', capsys)
    parsed = json.loads(report)

    assert parsed["counts_by_type"] == {hit_type: 1}
    assert raw not in report
    assert "contact" in parsed["hits"][0]["context"]


def test_context_masks_neighbouring_values_of_any_type(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = _scan_report(tmp_path, f"owner {EMAIL} token {GITHUB_PAT} end\n", capsys)
    parsed = json.loads(report)

    assert parsed["counts_by_type"] == {"email": 1, "github_pat_classic": 1}
    assert EMAIL not in report
    assert GITHUB_PAT not in report


def test_context_window_does_not_leak_fragment_of_cut_token(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The email's +-80 char window ends in the middle of the token.
    text = f"{EMAIL} {'.' * 60}{GITHUB_PAT}\n"
    report = _scan_report(tmp_path, text, capsys)

    assert json.loads(report)["counts_by_type"] == {"email": 1, "github_pat_classic": 1}
    assert GITHUB_PAT[:19] not in report


@pytest.mark.parametrize("newline", ["\n", "\\n"], ids=["raw-newline", "json-escaped-newline"])
def test_private_key_body_is_masked(tmp_path: Path, capsys: pytest.CaptureFixture[str], newline: str) -> None:
    header = "-----BEGIN RSA PRIVATE KEY-----"
    body = "MIIEpAIBAAKCAQEA7s1kQmV9dYxNq4wFZ0pLbT3hR8uCvJeXnA2gOiKd5WfPzS6yHcLmBtE4"
    report = _scan_report(tmp_path, f"key {header}{newline}{body}{newline}-----END RSA PRIVATE KEY-----\n", capsys)

    assert json.loads(report)["counts_by_type"] == {"private_key_block": 1}
    assert header in report
    assert body[:20] not in report
