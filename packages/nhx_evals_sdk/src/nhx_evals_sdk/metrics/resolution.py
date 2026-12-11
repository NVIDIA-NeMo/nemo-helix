# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reusable helpers for metrics that declare resolvable references."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, get_args

from nhx_evals_sdk.resolver_protocols import ModelResolver
from nhx_evals_sdk.values.common import SecretRef
from nhx_evals_sdk.values.models import Model, ModelRef
from pydantic import BaseModel


def _annotation_contains_model_ref(annotation: Any) -> bool:
    """Return whether a field annotation allows ``ModelRef``."""
    if annotation is ModelRef:
        return True
    return any(_annotation_contains_model_ref(arg) for arg in get_args(annotation))


def model_ref_fields(metric: BaseModel) -> tuple[str, ...]:
    """Return fields annotated as allowing ``ModelRef`` values."""
    return tuple(
        field_name
        for field_name, field_info in type(metric).model_fields.items()
        if _annotation_contains_model_ref(field_info.annotation)
    )


def collect_model_refs(metric: BaseModel, fields: tuple[str, ...] | None = None) -> dict[str, ModelRef]:
    """Return model-reference-bearing fields that currently hold ``ModelRef`` values."""
    refs: dict[str, ModelRef] = {}
    for field_name in fields if fields is not None else model_ref_fields(metric):
        value = getattr(metric, field_name, None)
        if isinstance(value, ModelRef):
            refs[field_name] = value
    return refs


async def resolve_model_refs(
    metric: BaseModel,
    model_resolver: ModelResolver,
    fields: tuple[str, ...] | None = None,
) -> None:
    """Resolve model-reference-bearing fields in place."""
    for field_name, model_ref in collect_model_refs(metric, fields).items():
        setattr(metric, field_name, await model_resolver.resolve_model(model_ref))


class JudgeModelMixin(BaseModel):
    """Model and API key lookups shared by the judge metrics. The metric declares the `model` field."""

    if TYPE_CHECKING:
        model: Model | ModelRef

    def _require_model(self) -> Model:
        """Return the resolved model or fail clearly when a ModelRef remains unresolved."""
        if isinstance(self.model, Model):
            return self.model
        raise ValueError(
            f"Model reference '{self.model.root}' has not been resolved. "
            "Register it with LocalBackend.model_resolver.register_model() before local execution."
        )

    def model_refs(self) -> dict[str, ModelRef]:
        """Return judge model references present on this metric."""
        return collect_model_refs(self)

    def secrets(self) -> dict[str, SecretRef]:
        """Return secret env mappings required by this metric."""
        if isinstance(self.model, ModelRef):
            return {}
        if self.model.api_key_secret and self.model.api_key_env:
            return {self.model.api_key_env: self.model.api_key_secret}
        return {}
