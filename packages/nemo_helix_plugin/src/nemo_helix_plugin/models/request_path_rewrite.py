# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared wire schema for provider request path prefixes (not API translation)."""

import re
from typing import Annotated
from urllib.parse import unquote

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _validate_prefix(value: str) -> str:
    # Accept URI path characters, not authorities, query/fragment delimiters, whitespace,
    # dot traversal or encoded separators. Reject encoded percent to prevent nested escapes.
    if value and (
        not re.fullmatch(r"/(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*", value)
        or "//" in value
        or re.search(r"%(?:2f|5c|25)", value, re.IGNORECASE)
        or any(segment in (".", "..") for segment in unquote(value).split("/"))
        or any(ord(char) <= 32 or ord(char) == 127 for char in unquote(value))
    ):
        raise ValueError("prefix must be empty or an absolute URI path without authority, query, fragment or traversal")
    return value


RequestPathPrefix = Annotated[
    str,
    Field(
        strict=True,
        max_length=2048,
        description="Empty or absolute URI path prefix; no authority, query, fragment, dot traversal or encoded separators.",
    ),
    AfterValidator(_validate_prefix),
]


class ModelPrefixOverride(BaseModel):
    """First matching case-sensitive glob on the final upstream body model selects its prefix."""

    model_config = ConfigDict(extra="forbid")

    model_pattern: str = Field(
        strict=True,
        min_length=1,
        max_length=1024,
        description="Case-sensitive shell glob (*, ?, [seq], [!seq]) on upstream model IDs, not Helix IDs. Exact IDs work too.",
    )
    prefix: RequestPathPrefix


class RequestPathRewriteRules(BaseModel):
    """Complete replacement of backend defaults. Prefixes never translate API operations."""

    model_config = ConfigDict(extra="forbid")

    default_prefix: RequestPathPrefix = ""
    model_prefix_overrides: list[ModelPrefixOverride] = Field(
        default_factory=list,
        description="Ordered overrides; first matching model_pattern replaces default_prefix. Requests without a string model use default_prefix.",
    )
