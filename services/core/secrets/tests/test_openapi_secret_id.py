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
