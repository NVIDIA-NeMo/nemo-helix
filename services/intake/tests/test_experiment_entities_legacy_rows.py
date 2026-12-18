# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stored entity names and legacy-row reading for Experiments and Evaluations.

The stored type names now match the API names. Rows written before the rename
(and by pods that have not been migrated) must still validate.
"""

from nhx.intake.entities.experiments import Evaluation, Experiment


def test_stored_type_names_match_the_api_names() -> None:
    assert Experiment.__entity_type__ == "experiment"
    assert Evaluation.__entity_type__ == "evaluation"


def test_legacy_parent_key_is_read_as_parent_evaluation_id() -> None:
    evaluation = Evaluation.model_validate(
        {"workspace": "w", "name": "n", "dataset_name": "d", "experiment_ids": ["e1"], "parent_experiment_id": "base"}
    )
    assert evaluation.parent_evaluation_id == "base"


def test_new_parent_key_wins_over_the_legacy_key() -> None:
    evaluation = Evaluation.model_validate(
        {
            "workspace": "w",
            "name": "n",
            "dataset_name": "d",
            "experiment_ids": ["e1"],
            "parent_evaluation_id": "new",
            "parent_experiment_id": "old",
        }
    )
    assert evaluation.parent_evaluation_id == "new"


def test_legacy_scalar_group_id_becomes_experiment_ids() -> None:
    evaluation = Evaluation.model_validate(
        {"workspace": "w", "name": "n", "dataset_name": "d", "experiment_group_id": "g1"}
    )
    assert evaluation.experiment_ids == ["g1"]
