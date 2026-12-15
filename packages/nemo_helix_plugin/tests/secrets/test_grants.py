# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.secrets.grants import SECRETS_SERVICE, ReadableSecretsGrant
from pydantic import JsonValue


def test_a_grant_is_stored_under_the_secrets_service_attributes() -> None:
    attributes = ReadableSecretsGrant(readable={"ws/key": "secret-1"}).service_attributes()

    assert attributes == {SECRETS_SERVICE: {"readable": {"ws/key": "secret-1"}}}
    assert ReadableSecretsGrant.from_service_attributes(attributes[SECRETS_SERVICE]).allows("ws", "key", "secret-1")


def test_a_grant_allows_only_the_exact_workspace_name_and_id() -> None:
    grant = ReadableSecretsGrant(readable={"ws/key": "secret-1"})

    assert grant.allows("ws", "key", "secret-1")
    assert not grant.allows("other", "key", "secret-1")
    assert not grant.allows("ws", "key2", "secret-1")
    assert not grant.allows("ws/key", "", "secret-1")


def test_a_grant_does_not_follow_a_name_to_a_recreated_secret() -> None:
    """Deleting a Secret and creating another under its name must not hand the new value to an existing grant."""
    assert not ReadableSecretsGrant(readable={"ws/key": "secret-1"}).allows("ws", "key", "secret-2")


def test_a_secret_without_an_id_is_granted_only_by_a_grant_without_one() -> None:
    """The platform's environment-backed default NGC API key has no stored entity, so no ID to bind."""
    assert ReadableSecretsGrant(readable={"ws/key": None}).allows("ws", "key", None)
    assert not ReadableSecretsGrant(readable={"ws/key": None}).allows("ws", "key", "secret-1")
    assert not ReadableSecretsGrant(readable={"ws/key": "secret-1"}).allows("ws", "key", None)


@pytest.mark.parametrize(
    "attributes",
    [
        None,
        {},
        {"readable": "ws/key"},
        {"readable": ["ws/key"]},
        {"readable": {"ws/key": 1}},
        {"readable": None},
        {"other": {"ws/key": "secret-1"}},
    ],
    ids=["absent", "empty", "string", "name-only-list", "not-an-id", "null", "other-key"],
)
def test_a_missing_or_malformed_grant_allows_nothing(attributes: dict[str, JsonValue] | None) -> None:
    """A token without a well-formed grant, such as a Deployment's, reads no Secret value instead of erroring."""
    assert not ReadableSecretsGrant.from_service_attributes(attributes).allows("ws", "key", "secret-1")
    assert not ReadableSecretsGrant.from_service_attributes(attributes).allows("ws", "key", None)
