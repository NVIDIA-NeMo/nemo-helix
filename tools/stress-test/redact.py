# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Remove credential material from text that can appear in a report."""

from __future__ import annotations

import json
import re

_SECRET_KEY = re.compile(r'"(?:token|secret|password|authorization|access_key|[a-z0-9_]+_auth_config)"\s*:\s*', re.I)
_SECRET_WORD = re.compile(r"secret-[A-Za-z0-9_-]+")
_AUTH_HEADER = re.compile(r"(\bauthorization[ \t]*:[ \t]*(?:bearer|basic)[ \t]+)[^\s,;]+", re.I)
_JSON = json.JSONDecoder()


def redact(text: str) -> str:
    """Replace credential-shaped values. Timing and status numbers stay."""

    offset = 0
    parts: list[str] = []
    while match := _SECRET_KEY.search(text, offset):
        parts.append(text[offset : match.end()])
        parts.append('"[redacted]"')
        try:
            _, offset = _JSON.raw_decode(text, match.end())
        except json.JSONDecodeError:
            offset = len(text)
            break
    parts.append(text[offset:])
    hidden = _AUTH_HEADER.sub(r"\1[redacted]", "".join(parts))
    return _SECRET_WORD.sub("[redacted]", hidden)


def json_line(payload: dict[str, object]) -> str:
    """Serialize one history record without credential keys."""
    blocked = {"token", "secret", "password", "authorization", "access_key", "value"}
    safe = {key: value for key, value in payload.items() if key not in blocked}
    return json.dumps(safe, sort_keys=True)
