# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``HarborRunnerTarget.source``: one agent per target, selected by name or import path."""

from __future__ import annotations

import pytest
from nemo_evals.jobs.agent_spec import (
    HarborBuiltinAgentSource,
    HarborImportedAgentSource,
    HarborModelName,
    HarborRunnerTarget,
    target_agent_identity,
)
from pydantic import ValidationError


def test_a_harbor_source_is_exactly_one_agent() -> None:
    """The wire type cannot name two agents at once, or none; the schema, not a validator, says so."""
    assert HarborRunnerTarget().source == HarborBuiltinAgentSource(name="oracle")
    for source in (
        {},
        {"name": "oracle", "import_path": "x:Y"},
        {"model_name": "m"},
        {"name": "oracle", "agent": "calc"},
    ):
        with pytest.raises(ValidationError):
            HarborRunnerTarget.model_validate({"source": source})
    with pytest.raises(ValidationError, match="agent_name"):
        HarborRunnerTarget.model_validate({"source": {"name": "oracle"}, "agent_name": "codex"})


@pytest.mark.parametrize("field", ["agent_name", "agent_import_path", "agent_model_name", "model_name"])
def test_flat_fields_do_not_fall_back_to_the_default_oracle(field: str) -> None:
    with pytest.raises(ValidationError, match="source"):
        HarborRunnerTarget.model_validate({field: "x"})


def test_the_harbor_source_implies_what_harbor_is_handed() -> None:
    """The runtime translation reads three agent settings; each source shape fills them its own way."""
    builtin = HarborRunnerTarget(source=HarborBuiltinAgentSource(name="codex", model=HarborModelName(name="m")))
    imported = HarborRunnerTarget(source=HarborImportedAgentSource(import_path="x:Y", model_name="m"))
    assert (builtin.agent_name, builtin.agent_import_path, builtin.agent_model_name) == ("codex", None, "m")
    assert (imported.agent_name, imported.agent_import_path, imported.agent_model_name) == (None, "x:Y", "m")
    assert target_agent_identity(builtin) == ("codex", "m")
    assert target_agent_identity(imported) == ("x:Y", "m")
