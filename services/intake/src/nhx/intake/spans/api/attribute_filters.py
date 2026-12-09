# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared API contract for exact matches on stored span attribute keys."""

import json
import math
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from nemo_helix_plugin.api.filter import parse_bracket_filter
from nemo_helix_plugin.jobs.openapi_utils import parse_deep_object
from nhx.common.api.filter import ComparisonOperation
from nhx.common.api.parsed_filter import ParsedFilter, make_filter_dep
from nhx.intake.spans.api.query_filters import _bad_filter, require_eq_value
from pydantic import BaseModel, Field


class AttributeFilter(BaseModel):
    attributes: dict[str, str | float | bool] | None = Field(
        default=None,
        description=(
            "Exact, type-sensitive matches on stored span attribute keys, e.g. "
            '{"label.source":"relay","label.task":"pick-place"}. All pairs must match on the same span. '
            "Use string, number, or boolean values; null, arrays, and non-equality operators are unsupported. "
            "For number and boolean values, use a top-level JSON-encoded filter rather than deepObject bracket "
            "serialization (including the generated web SDK's default object serialization). Bracket values "
            "are strings, except empty or comma-containing values: use top-level JSON for those too. "
            "Keys address the stored attribute bags, not source aliases or fields inside serialized JSON."
        ),
    )

    @classmethod
    def _get_entity_namespace_map(cls) -> dict[str, str]:
        # Declare dotted paths to the shared field validator without entity translation.
        # Our preprocessor expands bag objects first, preserving literal attribute keys.
        return {"attributes": "attributes"}


def make_attribute_filter_dep(model: type[BaseModel]) -> Callable[..., Awaitable[ParsedFilter]]:
    base_dependency = make_filter_dep(model)

    async def dependency(request: Request) -> ParsedFilter:
        raw = request.query_params.get("filter")
        try:
            if raw is not None and raw.startswith("{"):
                normalized = _attribute_objects(json.loads(raw))
            elif raw is None:
                bracket = parse_deep_object(name="filter", params=request.query_params)
                if not bracket:
                    return await base_dependency(request)
                # Expand attribute keys BEFORE bracket operator aliases are normalized:
                # an attribute named 'in' is a key, not an operator on the whole bag.
                normalized = _attribute_objects(bracket, bracket=True)
            else:
                return await base_dependency(request)
        except (ValueError, TypeError) as exc:
            raise _bad_filter(str(exc)) from exc
        scope = dict(request.scope)
        scope["query_string"] = urlencode({"filter": json.dumps(normalized)}).encode()
        return await base_dependency(Request(scope))

    return dependency


def _attribute_objects(value: Any, *, bracket: bool = False) -> Any:
    """Expand exactly one bag level, preserving literal keys and contradictory comparisons."""
    if not isinstance(value, dict):
        return value
    logical_keys = {"$and", "$or", "$not"} & value.keys()
    if logical_keys:
        # Let the shared parser reject mixed logical roots rather than changing their meaning.
        if len(value) != 1:
            return value
        key = next(iter(logical_keys))
        operand = value[key]
        if key == "$not":
            return {key: _attribute_objects(operand, bracket=bracket)}
        if isinstance(operand, list):
            return {key: [_attribute_objects(item, bracket=bracket) for item in operand]}
        return value
    if "attributes" not in value:
        return parse_bracket_filter(value).to_dict() if bracket else value
    pairs = value["attributes"]
    if not isinstance(pairs, dict) or not pairs:
        raise ValueError("Attribute filters require nonempty key/value pairs.")
    operations = [
        parse_bracket_filter({key: operand}).to_dict() if bracket else {key: operand}
        for key, operand in value.items()
        if key != "attributes"
    ]
    for key, operand in pairs.items():
        if not key:
            raise ValueError("Attribute filter keys must not be empty.")
        if isinstance(operand, dict):
            eq = "eq" if bracket and "eq" in operand else "$eq"
            if set(operand) != {eq} or isinstance(operand[eq], dict):
                raise ValueError("Attribute filters require scalar values or an explicit $eq comparison.")
            operand = {"$eq": operand[eq]}
        comparison = {f"attributes.{key}": operand}
        operations.append(parse_bracket_filter(comparison).to_dict() if bracket else comparison)
    return {"$and": operations} if len(operations) > 1 else operations[0]


def attribute_pair(comparison: ComparisonOperation) -> tuple[str, str | float | bool]:
    key = comparison.field.removeprefix("attributes.")
    if not key:
        raise _bad_filter("Attribute filter keys must not be empty.")
    value = require_eq_value(comparison)
    if isinstance(value, bool | str):
        return key, value
    if isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError:
            raise _bad_filter("Attribute filter numbers must be finite.") from None
        if math.isfinite(number):
            return key, number
    raise _bad_filter("Attribute filters require a string, finite number, or boolean value.")
