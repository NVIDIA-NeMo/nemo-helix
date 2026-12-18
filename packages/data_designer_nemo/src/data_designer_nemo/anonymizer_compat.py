# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pydantic.json_schema import SkipJsonSchema


def skip_regex_validator_json_schema() -> None:
    """Hide anonymizer's callable regex validator from JSON schema so Data Designer's OpenAPI renders."""
    # Remove once nemo-anonymizer marks ResolvedRegexRule.local_validator as SkipJsonSchema itself.
    try:
        from anonymizer.engine.detection.regex_detection import ResolvedRegexRule
        from anonymizer.engine.workflow_columns.detection.config import RegexDetectionConfig
    except ImportError:
        return
    field = ResolvedRegexRule.model_fields["local_validator"]
    if "SkipJsonSchema" in repr(field.annotation):
        return
    field.annotation = SkipJsonSchema[field.annotation]
    ResolvedRegexRule.model_rebuild(force=True)
    RegexDetectionConfig.model_rebuild(force=True)
