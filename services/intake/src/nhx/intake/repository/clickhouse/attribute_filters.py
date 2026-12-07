# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parameterized exact matches against the typed span attribute bags."""

from typing import Any

from nhx.intake.spans.domain import RawSpanAttributeFilter


def raw_attribute_where(filters: list[RawSpanAttributeFilter]) -> tuple[list[str], dict[str, Any]]:
    clauses: list[str] = []
    parameters: dict[str, Any] = {}
    for index, attribute in enumerate(filters):
        value = attribute.value
        if isinstance(value, bool):
            bag = "attributes_bool"
        elif isinstance(value, str):
            bag = "attributes_string"
        else:
            bag = "attributes_number"
        key_param = f"raw_attr_{index}_key"
        value_param = f"raw_attr_{index}_value"
        # Map lookup alone returns the type's default for missing keys. Check presence
        # explicitly so absent attributes cannot match false, zero, or an empty string.
        clauses.append(f"(mapContains({bag}, %({key_param})s) AND {bag}[%({key_param})s] = %({value_param})s)")
        parameters[key_param] = attribute.key
        parameters[value_param] = value
    return clauses, parameters
