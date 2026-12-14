# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.secrets.grants import SECRETS_SERVICE, ReadableSecretsGrant
from pydantic import JsonValue


def test_a_grant_is_stored_under_the_secrets_service_attributes() -> None:
    attributes = ReadableSecretsGrant(readable=["ws/key"]).service_attributes()

    assert attributes == {SECRETS_SERVICE: {"readable": ["ws/key"]}}
    assert ReadableSecretsGrant.from_service_attributes(attributes[SECRETS_SERVICE]).allows("ws", "key")


def test_a_grant_allows_only_the_exact_workspace_and_name() -> None:
    grant = ReadableSecretsGrant(readable=["ws/key"])

    assert grant.allows("ws", "key")
    assert not grant.allows("other", "key")
    assert not grant.allows("ws", "key2")
    assert not grant.allows("ws/key", "")


@pytest.mark.parametrize(
    "attributes",
    [None, {}, {"readable": "ws/key"}, {"readable": [1]}, {"readable": None}, {"other": ["ws/key"]}],
    ids=["absent", "empty", "string", "not-strings", "null", "other-key"],
)
def test_a_missing_or_malformed_grant_allows_nothing(attributes: dict[str, JsonValue] | None) -> None:
    """A token without a well-formed grant, such as a Deployment's, reads no Secret value instead of erroring."""
    assert not ReadableSecretsGrant.from_service_attributes(attributes).allows("ws", "key")
