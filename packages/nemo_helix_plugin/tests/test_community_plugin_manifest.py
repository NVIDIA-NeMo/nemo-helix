# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
import yaml
from nemo_helix_plugin.community_plugins.declarations import ExternalManifest
from nemo_helix_plugin.community_plugins.manifest import (
    MAX_MANIFEST_BYTES,
    _parse_document,
    parse_manifest,
    review_manifest,
)
from pydantic import ValidationError

YAML_MANIFEST = b"""# An API contract, not a Python distribution or deployment.
schema_version: 1
plugin:
  name: tavily
  title: Tavily
  endpoints:
    - method: POST
      path: /v2/workspaces/{workspace}/mcp
      access: write
      upstream_url: https://mcp.tavily.com/mcp
  credential:
    secret_name: tavily-api-key
"""


def test_yaml_and_json_normalize_to_same_consent_snapshot() -> None:
    first = parse_manifest(YAML_MANIFEST)
    assert isinstance(first, ExternalManifest)
    second = parse_manifest(json.dumps(yaml.safe_load(YAML_MANIFEST)).encode())
    assert review_manifest(first) == review_manifest(second)
    assert review_manifest(first)[1] == "d73256513c9807c136ef83757e783cea7cef7d2e2bab24435ea56746a876030f"


@pytest.mark.parametrize(
    "source",
    [
        b"plugin: {name: first, name: second}",
        b'{"plugin":{"name":"first","name":"second"}}',
        b"plugin: &plugin {name: tavily}\ncopy: *plugin",
        b"plugin: {<<: {name: tavily}}",
        b"!!python/object/apply:os.system ['echo must-not-run']",
        b"value: !!binary /w==",
        b"value: 2026-11-18",
        b"value: .nan",
        b"? [complex, key]\n: value",
        b"---\nfirst\n---\nsecond",
        b"\xff\xfe\x00",
    ],
)
def test_ambiguous_or_unsafe_yaml_is_rejected(source: bytes) -> None:
    with pytest.raises(ValueError):
        _parse_document(source)


def test_yaml_complexity_is_bounded() -> None:
    for source in (b"[" * 60 + b"0" + b"]" * 60, b"[" + b"0," * 10001 + b"0]", b"x" * (MAX_MANIFEST_BYTES + 1)):
        with pytest.raises(ValueError):
            _parse_document(source)


@pytest.mark.parametrize("field", ["wheel", "python", "image", "command", "runtime"])
def test_v1_rejects_deployment_instructions(field: str) -> None:
    raw = yaml.safe_load(YAML_MANIFEST)
    raw["plugin"][field] = "not-an-external-endpoint"
    with pytest.raises(ValidationError):
        parse_manifest(json.dumps(raw).encode())
