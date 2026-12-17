# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The published spec accepts the null Secret ID the platform sends for the default NGC API key."""

from pathlib import Path

import jsonschema
import pytest
import yaml
from referencing import Registry, Resource

_SPEC = yaml.safe_load((Path(__file__).parents[4] / "openapi" / "openapi.yaml").read_text())
_REGISTRY = Registry().with_resource("urn:spec", Resource.opaque(_SPEC))


def _validate(component: str, body: object) -> None:
    jsonschema.Draft202012Validator({"$ref": f"urn:spec#/components/schemas/{component}"}, registry=_REGISTRY).validate(
        body
    )


@pytest.mark.parametrize("secret_id", ["secret-1", None])
def test_a_secret_response_may_carry_a_null_id(secret_id: str | None) -> None:
    _validate("HelixSecretResponse", {"id": secret_id, "name": "ngc-api-key", "workspace": "system"})


@pytest.mark.parametrize("secret_id", ["secret-1", None])
def test_a_job_steps_secret_ids_may_bind_a_null_id(secret_id: str | None) -> None:
    _validate(
        "HelixJobStepSpec",
        {
            "name": "step",
            "executor": {"provider": "subprocess", "command": ["true"]},
            "secret_ids": {"system/ngc-api-key": secret_id},
        },
    )


@pytest.mark.parametrize("secret_id", ["secret-1", None])
def test_a_secret_access_response_may_carry_a_null_id(secret_id: str | None) -> None:
    _validate(
        "HelixSecretAccessResponse",
        {"id": secret_id, "name": "ngc-api-key", "workspace": "system", "value": "value"},
    )


@pytest.mark.parametrize(
    ("component", "body"),
    [
        ("HelixSecretResponse", {"id": 5, "name": "ngc-api-key", "workspace": "system"}),
        ("HelixSecretAccessResponse", {"id": 5, "name": "ngc-api-key", "workspace": "system", "value": "value"}),
        (
            "HelixJobStepSpec",
            {
                "name": "step",
                "executor": {"provider": "subprocess", "command": ["true"]},
                "secret_ids": {"system/ngc-api-key": 5},
            },
        ),
    ],
    ids=["secret", "access", "step-secret-ids"],
)
def test_the_spec_declares_the_secret_id_as_a_string_or_null(component: str, body: object) -> None:
    """A spec that leaves ``id`` undeclared would accept any value, so the null cases above would prove nothing."""
    with pytest.raises(jsonschema.ValidationError):
        _validate(component, body)


def test_the_spec_requires_the_access_response_id() -> None:
    """Job launchers refuse an access response without an ID, so the spec must not call one valid."""
    with pytest.raises(jsonschema.ValidationError, match="'id' is a required property"):
        _validate("HelixSecretAccessResponse", {"name": "ngc-api-key", "workspace": "system", "value": "value"})
