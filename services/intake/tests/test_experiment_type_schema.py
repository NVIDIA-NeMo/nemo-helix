# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Experiment ``type`` is nullable on the wire: untyped Experiments return null and an update
sends null to clear it. The generated JSON schema must say so, or typed clients reject the value."""

import pytest
from nhx.intake.api.v2.experiments.schemas import (
    ExperimentRequest,
    ExperimentResponse,
    ExperimentUpdateRequest,
)


@pytest.mark.parametrize("model", [ExperimentRequest, ExperimentResponse, ExperimentUpdateRequest])
def test_type_schema_accepts_null_and_both_kinds(model: type) -> None:
    schema = model.model_json_schema()["properties"]["type"]

    assert "null" in schema["type"]
    assert schema["enum"] == ["model", "agent", None]
