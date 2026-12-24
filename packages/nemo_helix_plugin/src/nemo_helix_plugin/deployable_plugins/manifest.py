# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded YAML/JSON authoring and consent for Helix-deployed plugins."""

from __future__ import annotations

import hashlib
import json
import math

import yaml
from nemo_helix_plugin.deployable_plugins.declarations import canonical_json
from nemo_helix_plugin.deployable_plugins.deployable import DeploymentManifest, EnvName, EnvSetting
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node, ScalarNode

MAX_MANIFEST_BYTES = 256 * 1024
_MAX_DEPTH = 48
_MAX_NODES = 10000


class _ManifestLoader(yaml.SafeLoader):
    def __init__(self, stream: bytes) -> None:
        super().__init__(stream)
        self._depth = 0
        self._nodes = 0

    def compose_node(self, parent: Node | None, index: object) -> Node:
        event = self.peek_event()
        if isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError("Manifest anchors and aliases are not supported")
        self._depth += 1
        self._nodes += 1
        try:
            if self._depth > _MAX_DEPTH or self._nodes > _MAX_NODES:
                raise yaml.YAMLError("Manifest is too deeply nested or complex")
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        keys: set[str] = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                raise yaml.YAMLError("Manifest mapping keys must be strings")
            key = key_node.value
            if key in keys or key == "<<":
                raise yaml.YAMLError("Duplicate or merged manifest keys are not supported")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs) or "<<" in result:
        raise ValueError("Duplicate or merged manifest keys are not supported")
    return result


def _check_json_tree(value: object) -> None:
    pending = [(value, 1)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if depth > _MAX_DEPTH or count > _MAX_NODES:
            raise ValueError("Manifest is too deeply nested or complex")
        if isinstance(node, dict):
            pending.extend((child, depth + 1) for pair in node.items() for child in pair)
        elif isinstance(node, list):
            pending.extend((child, depth + 1) for child in node)
        elif isinstance(node, float) and not math.isfinite(node):
            raise ValueError("Manifest numbers must be finite")


def _parse_document(data: bytes) -> object:
    """No Python constructors, aliases, merges, duplicate keys, or non-JSON values.

    YAML is an authoring format only. Validation and consent digests operate on
    the same normalized data model as JSON, not on whitespace or comments.
    """
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError("Manifest exceeds its size limit")
    # JSON permits tabs as indentation and has different scalar rules from YAML.
    try:
        parsed = json.loads(data, object_pairs_hook=_json_object)
    except json.JSONDecodeError:
        pass  # Could still be a YAML document.
    except RecursionError as exc:
        raise ValueError("Manifest is too deeply nested") from exc
    else:
        _check_json_tree(parsed)
        return parsed
    try:
        loader = _ManifestLoader(data)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid YAML/JSON encoding") from exc
    try:
        value = loader.get_single_data()
        # Reject YAML-only binary/timestamp/set values and non-finite numbers.
        json.dumps(value, allow_nan=False)
        return value
    except (yaml.YAMLError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid or unsupported YAML/JSON manifest") from exc
    finally:
        loader.dispose()


def parse_manifest(data: bytes) -> DeploymentManifest[EnvSetting]:
    """Validate a managed-only manifest. Older spike formats require explicit migration."""
    return DeploymentManifest[EnvSetting].model_validate(_parse_document(data))


def review_manifest(
    manifest: DeploymentManifest[EnvSetting],
) -> tuple[DeploymentManifest[EnvName], str]:
    """Return a displayable preview and the SHA-256 of the full canonical consent input.

    Include the schema version and hidden env values. Never compute consent from the redacted preview.
    """
    digest = hashlib.sha256(canonical_json(manifest)).hexdigest()
    bindings = {"env": {"__all__": {"value"}}}
    public = manifest.model_dump(
        by_alias=True, exclude={"plugin": {"components": {"api": bindings, "controller": bindings}}}
    )
    return DeploymentManifest[EnvName].model_validate(public), digest
