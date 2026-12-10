# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the secrets service's delegation-exemption setting."""

import pytest
from nhx.core.secrets.config import SecretsServiceConfig
from pydantic import ValidationError


def test_default_exemptions_cover_provider_key_readers_only() -> None:
    config = SecretsServiceConfig()

    assert config.services_reading_secrets_without_delegation == [
        "service:inference-gateway",
        "service:model-metadata",
    ]


def test_exemptions_are_normalized_to_service_principal_ids() -> None:
    config = SecretsServiceConfig(services_reading_secrets_without_delegation=["openshell-driver", "service:jobs"])

    assert config.services_reading_secrets_without_delegation == ["service:openshell-driver", "service:jobs"]


@pytest.mark.parametrize("entry", ["user@example.com", "service:", "Not Valid!"])
def test_exemptions_reject_entries_that_are_not_services(entry: str) -> None:
    with pytest.raises(ValidationError):
        SecretsServiceConfig(services_reading_secrets_without_delegation=[entry])
