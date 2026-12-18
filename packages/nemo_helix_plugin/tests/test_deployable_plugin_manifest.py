# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
import yaml
from nemo_helix_plugin.deployable_plugins.manifest import (
    MAX_MANIFEST_BYTES,
    _parse_document,
    parse_manifest,
    review_manifest,
)
from pydantic import ValidationError

YAML_MANIFEST = b"""schema_version: 3
plugin:
  name: example
  title: Example
  components:
    api:
      source:
        image: example/app@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      port: 8000
      health: /health
  endpoints:
    - method: GET
      path: /status
      access: read
      upstream: {component: api, path: /status}
"""


def test_yaml_and_json_normalize_to_same_consent_snapshot() -> None:
    first = parse_manifest(YAML_MANIFEST)
    second = parse_manifest(json.dumps(yaml.safe_load(YAML_MANIFEST), indent="\t").encode())
    assert review_manifest(first) == review_manifest(second)
    assert review_manifest(first)[1] == "c7249c6eba978417b6892f32dcfa41decb97c6f0fe4087e4f4e675cd7024ab7a"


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
        b'{"value":NaN}',
        b'{"value":1e999}',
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


def test_external_only_manifest_is_rejected() -> None:
    raw = yaml.safe_load(YAML_MANIFEST)
    del raw["plugin"]["components"]
    raw["plugin"]["endpoints"] = [
        {"method": "GET", "access": "read", "path": "/status", "upstream_url": "https://example.org/status"}
    ]
    with pytest.raises(ValidationError):
        parse_manifest(json.dumps(raw).encode())
