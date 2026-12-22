# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire contract with the pinned Gym runtime."""

import json

import pytest
from sandboxed_gym.runtime.rollout_evidence import normalize


@pytest.mark.parametrize("delivery", ["not_sent", "possibly_delivered", "delivered"])
def test_failure_keeps_delivery_and_identity(delivery):
    outcomes = pytest.importorskip("nemo_gym.rollouts.rollout_outcomes")
    record = outcomes.RolloutFailureRecord.model_validate(
        dict(
            episode_id={"rollout_id": "a", "attempt": 0},
            run_id="test",
            source="collector",
            delivery=delivery,
            failure={"failure_reason": "lost", "terminal": True},
        )
    )
    value = normalize({"_ng_rollout_id": "a"}, record)
    assert value["_ng_failure_class"] == record.sidecar_failure_class
    assert json.loads(json.dumps(value))["_ng_failure_record"] == record.model_dump(mode="json")
    with pytest.raises(ValueError, match="identity"):
        normalize({"_ng_rollout_id": "different"}, record)
