# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Safe Synthesizer job config shared by API handlers and task containers."""

import logging
from typing import Any, Self

from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_safe_synthesizer.config.job import SafeSynthesizerJobConfig as SafeSynthesizerJobConfigInternal
from nemo_safe_synthesizer.config.job import SafeSynthesizerParameters as SafeSynthesizerParametersInternal
from nemo_safe_synthesizer.config.replace_pii import AUTO_DISCOVERY, ReplacePiiConfig
from pydantic import (
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializationInfo,
    field_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

logger = logging.getLogger(__name__)

DEFAULT_PRETRAINED_MODEL = "HuggingFaceTB/SmolLM3-3B"
PII_INFERENCE_ENDPOINT_PATH_ENVVAR = "PII_INFERENCE_ENDPOINT_PATH"


def drop_removed_pii_v2_fields(config: dict[str, Any]) -> bool:
    """Remove the PII replacement v2 fields from a raw config, returning whether any were present."""
    replace_pii = config.get("replace_pii")
    if not isinstance(replace_pii, dict):
        return False
    removed = ReplacePiiConfig.removed_legacy_fields & replace_pii.keys()
    for name in removed:
        del replace_pii[name]
    return bool(removed)


class SafeSynthesizerParameters(SafeSynthesizerParametersInternal):
    """NHX-facing Safe Synthesizer parameters with SDK convenience flags."""

    enable_synthesis: bool = Field(
        default=True,
        exclude=True,
        description="Whether to run LLM training and generation phases. "
        "When false the task only performs PII replacement and returns the processed data.",
    )
    enable_replace_pii: bool = Field(
        default=True,
        exclude=True,
        description="Whether to run the default PII replacement pipeline before synthesis.",
    )


class SafeSynthesizerJobConfig(SafeSynthesizerJobConfigInternal):
    """NHX-facing Safe Synthesizer job config with SDK convenience flags."""

    __doc__ = SafeSynthesizerJobConfigInternal.__doc__

    config: SafeSynthesizerParameters = Field(
        description="The Safe Synthesizer parameters configuration.",
    )
    pretrained_model_job: str | None = Field(
        default=None,
        description="Optional previous NSS job whose stored adapter artifact is reused for generation-only "
        "synthesis. Accepts either '<job>' in the current workspace or '<workspace>/<job>'. "
        "The plugin resolves the prior job's 'adapter' result from Files.",
    )
    pii_model_provider: str | None = Field(
        default=None,
        description="Inference Gateway model provider, as '<workspace>/<provider>', that PII replacement uses "
        "to find PII. Required when PII replacement discovers its plan automatically; set the model it serves "
        "in config.replace_pii.llm.model_id.",
    )

    enable_synthesis: SkipJsonSchema[bool] = Field(
        default=True,
        description="Whether to run LLM training and generation phases. "
        "When False the task only performs PII replacement and returns the processed data.",
    )
    _uses_removed_pii_v2_config: bool = PrivateAttr(default=False)

    @property
    def uses_removed_pii_v2_config(self) -> bool:
        """Whether the spec carried the removed v2 fields, which stored jobs may and new jobs may not."""
        return self._uses_removed_pii_v2_config

    @field_serializer("config")
    def _serialize_config(self, config: SafeSynthesizerParameters, info: SerializationInfo) -> dict[str, Any]:
        # Apply this to storage and responses as well as task dispatch, so
        # reloading the spec does not make omitted defaults explicit.
        return config.model_dump(mode=info.mode, exclude_unset=True)

    @model_validator(mode="before")
    @classmethod
    def _apply_enable_flags(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        cfg = data.get("config")
        if not isinstance(cfg, dict):
            return data
        enable_synthesis = cfg.pop("enable_synthesis", True)
        enable_replace_pii = cfg.pop("enable_replace_pii", True)
        data.setdefault("enable_synthesis", enable_synthesis)
        if not enable_replace_pii:
            cfg["replace_pii"] = None
        return data

    @model_validator(mode="wrap")
    @classmethod
    def _drop_removed_pii_v2_fields(cls, data: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        cfg = data.get("config") if isinstance(data, dict) else None
        uses_removed_pii_v2_config = isinstance(cfg, dict) and drop_removed_pii_v2_fields(cfg)
        spec = handler(data)
        spec._uses_removed_pii_v2_config = uses_removed_pii_v2_config
        return spec

    @model_validator(mode="before")
    @classmethod
    def _reject_replacement_plan_file(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        cfg = data.get("config")
        replace_pii = cfg.get("replace_pii") if isinstance(cfg, dict) else None
        plan = replace_pii.get("replacement_plan") if isinstance(replace_pii, dict) else None
        if isinstance(plan, str) and plan != AUTO_DISCOVERY:
            raise ValueError(
                f"config.replace_pii.replacement_plan must be {AUTO_DISCOVERY!r} or an inline plan. "
                "A job cannot read a plan file."
            )
        return data

    @model_validator(mode="before")
    @classmethod
    def _prefer_pretrained_model_job(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        pretrained_model_job = data.get("pretrained_model_job")
        if not pretrained_model_job:
            return data
        config_data = data.get("config")
        training_data = config_data.get("training") if isinstance(config_data, dict) else None
        if not isinstance(training_data, dict):
            return data
        pretrained_model = training_data.get("pretrained_model")
        if pretrained_model is not None and pretrained_model != DEFAULT_PRETRAINED_MODEL:
            logger.warning(
                "Both 'pretrained_model_job' (%s) and 'config.training.pretrained_model' (%s) were supplied; "
                "reusing the adapter from 'pretrained_model_job' and ignoring 'config.training.pretrained_model'.",
                pretrained_model_job,
                pretrained_model,
            )
        training_data.pop("pretrained_model", None)
        return data


def parse_pretrained_model_job_ref(job_ref: str, workspace_fallback: str) -> tuple[str, str]:
    """Parse a previous NSS job reference.

    Accepts either "<job>" in the current workspace or "<workspace>/<job>".
    """
    parts = job_ref.split("/", 1)
    if len(parts) == 1:
        workspace = workspace_fallback
        job_name = parts[0]
    else:
        workspace, job_name = parts

    if not workspace or not job_name:
        raise HelixJobCompilationError(
            f"Invalid pretrained_model_job format: {job_ref!r}. Expected '<job>' or '<workspace>/<job>'."
        )
    return workspace, job_name
