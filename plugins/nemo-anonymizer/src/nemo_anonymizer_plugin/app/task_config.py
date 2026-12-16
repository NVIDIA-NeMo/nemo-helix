# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""User-facing and internal config types for anonymizer requests."""

from __future__ import annotations

from typing import Any

import data_designer.config as dd
from anonymizer.config.anonymizer_config import AnonymizerConfig, EvaluateConfig
from anonymizer.config.models import EvaluateModelSelection
from anonymizer.config.replace_strategies import Annotate, Hash, Redact, ReplaceMethodBase, Substitute
from nemo_anonymizer_plugin.app.input import AnonymizerInputSpec
from nemo_anonymizer_plugin.app.model_configs import SelectedModelsOverrides
from nemo_anonymizer_plugin.config import DEFAULT_MAX_PREVIEW_NUM_RECORDS
from pydantic import BaseModel, Field, field_serializer

_REPLACE_METHOD_KINDS: dict[type[ReplaceMethodBase], str] = {
    Annotate: "annotate",
    Hash: "hash",
    Redact: "redact",
    Substitute: "substitute",
}


class AnonymizerRequest(BaseModel):
    """User-facing anonymizer execution request.

    Fields:
      config:           AnonymizerConfig — replace/rewrite mode + detection params.
      data:             AnonymizerInputSpec — HTTP(S) URL or fileset source + text/id columns.
      model_configs:    DD ``ModelConfig`` list. ``provider`` on each entry must
                        reference a NeMo Helix inference provider name (optionally
                        ``workspace/provider``). Optional on the request model for
                        compatibility, but required by plugin preview/run execution
                        so requests route through NeMo Helix Inference Gateway.
      selected_models:  Optional role->alias overrides. Omitted roles fall back
                        to the upstream library YAML defaults.
    """

    model_config = {"json_schema_mode_override": "validation"}

    config: AnonymizerConfig
    data: AnonymizerInputSpec
    model_configs: list[dd.ModelConfig] | None = None
    selected_models: SelectedModelsOverrides | None = None

    @field_serializer("config")
    def serialize_config(self, config: AnonymizerConfig) -> dict:
        payload = config.model_dump(mode="json", exclude_none=True)
        if config.replace is not None:
            payload["replace"] = _serialize_replace_method(config.replace)
        return payload


class PreviewRequest(AnonymizerRequest):
    # Annotated, not `le=`: deployments may raise `preview_num_records.max` past this.
    num_records: int = Field(
        default=DEFAULT_MAX_PREVIEW_NUM_RECORDS,
        ge=1,
        json_schema_extra={"maximum": DEFAULT_MAX_PREVIEW_NUM_RECORDS},
    )


class AnonymizerStepConfig(BaseModel):
    """Internal carrier passed to the task container for ``anonymizer.run``."""

    model_config = {"json_schema_mode_override": "validation"}

    request: AnonymizerRequest
    # YAML body to hand to ``Anonymizer(model_configs=...)`` after the service
    # resolved providers and roles.
    model_configs_yaml: str
    # Provider definitions resolved against NeMo Helix. Each entry already points at
    # the Inference Gateway URL with the right auth headers. The task will pass
    # these to ``Anonymizer(model_providers=...)``.
    dd_model_providers: list[dict[str, Any]]


class EvaluateRequest(BaseModel):
    """User-facing request to judge a completed ``anonymizer.run`` job's result."""

    model_config = {"json_schema_mode_override": "validation"}

    job: str = Field(
        min_length=1,
        description="Name of a completed anonymizer run job in this workspace whose result is evaluated.",
    )
    config: EvaluateConfig = Field(default_factory=EvaluateConfig)
    model_configs: list[dd.ModelConfig] | None = Field(
        default=None,
        description=(
            "Model configs for the judges, added to the run job's model_configs. "
            "A config here replaces a run config with the same alias."
        ),
    )
    selected_models: SelectedModelsOverrides | None = Field(
        default=None,
        description=(
            "Role->alias overrides, including the evaluate judge roles, layered on the run job's selections. "
            "Judge roles left unset use the resulting rewrite evaluator, or else the entity validator."
        ),
    )


EVALUATE_TASK_COMMAND = "evaluate"


class EvaluateStepConfig(BaseModel):
    """Internal carrier passed to the task container for ``anonymizer.evaluate``."""

    model_config = {"json_schema_mode_override": "validation"}

    request: EvaluateRequest
    source_job_id: str = Field(description="ID of the run job that was checked at submit.")
    source_request: AnonymizerRequest
    model_configs_yaml: str
    dd_model_providers: list[dict[str, Any]]


def resolve_evaluate_models(
    request: EvaluateRequest,
    source_request: AnonymizerRequest,
) -> tuple[list[dd.ModelConfig] | None, SelectedModelsOverrides | None]:
    model_configs = _merge_model_configs(source_request.model_configs, request.model_configs)
    merged = _merge_selected_models(source_request.selected_models, request.selected_models)
    return model_configs, _with_default_judges(merged)


def _merge_model_configs(
    base: list[dd.ModelConfig] | None,
    overrides: list[dd.ModelConfig] | None,
) -> list[dd.ModelConfig] | None:
    if not base or not overrides:
        return overrides or base
    override_aliases = {config.alias for config in overrides}
    return [*overrides, *(config for config in base if config.alias not in override_aliases)]


def _with_default_judges(selected_models: SelectedModelsOverrides | None) -> SelectedModelsOverrides | None:
    judge = _run_judge_alias(selected_models)
    if selected_models is None or judge is None:
        return selected_models
    judges = selected_models.evaluate or {}
    missing = {role: judge for role in EvaluateModelSelection.model_fields if role not in judges}
    if not missing:
        return selected_models
    return selected_models.model_copy(update={"evaluate": {**missing, **judges}})


def _run_judge_alias(selected_models: SelectedModelsOverrides | None) -> str | None:
    if selected_models is None:
        return None
    evaluator = (selected_models.rewrite or {}).get("evaluator")
    if evaluator:
        return evaluator
    validator = (selected_models.detection or {}).get("entity_validator")
    if isinstance(validator, list):
        return validator[0] if validator else None
    return validator


def _merge_selected_models(
    base: SelectedModelsOverrides | None,
    overrides: SelectedModelsOverrides | None,
) -> SelectedModelsOverrides | None:
    if base is None or overrides is None:
        return overrides or base
    merged = base.model_dump()
    for section, roles in overrides.model_dump(exclude_none=True).items():
        merged[section] = {**(merged[section] or {}), **roles}
    return SelectedModelsOverrides.model_validate(merged)


def _serialize_replace_method(replace: ReplaceMethodBase) -> dict:
    payload = replace.model_dump(mode="json", exclude_none=True)
    for replace_type, kind in _REPLACE_METHOD_KINDS.items():
        if isinstance(replace, replace_type):
            return {"kind": kind, **payload}
    return payload
