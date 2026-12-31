# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Default completion limit for LLM judges."""

import logging
import re
from collections.abc import Awaitable, Callable
from itertools import pairwise

from nhx_evals_sdk.inference import ClientInferenceError

_logger = logging.getLogger(__name__)

#: Default judge completion limit, then the smaller limits to try when the endpoint rejects it.
#: The last step is the former default, so a judge that fit within it still works.
DEFAULT_JUDGE_TOKEN_LIMITS = (32_768, 16_384, 4_096, 1_024)

MAX_TOKENS_UNSUPPORTED = "'max_tokens' is not supported with this model"

_LIMIT_FIELDS = frozenset({"max_tokens", "max_completion_tokens"})

_REQUEST_REJECTED_STATUS_CODES = frozenset({400, 413, 422})

#: The model ran, then used up its completion limit or wrote invalid JSON. Some providers report
#: this as a 400, and ``json_validate_failed`` bodies quote the judge's own answer.
_MODEL_ALREADY_RAN = re.compile(
    r"json_validate_failed|(output (token )?limit|max(imum)?[ _]((completion|output)[ _])?tokens)( (was|were|has been|have been))? reached"
)


_LIMIT_NAME = r"(\w*tokens?\b|context[ _](length|window|limit|size))"
_TOO_LARGE = (
    r"(exceed|too (large|long|many|high|big)|at most|less than|(greater|larger|more|higher) than|<=|> ?\d"
    r"|between \d+ and|(valid|supported|allowed) range|maximum (value|allowed))"
)

#: A token or context limit next to wording that says the request is over it. Naming a limit isn't
#: enough: a schema error can say ``In context=()``, and a 422 can echo the request's ``max_tokens``.
_OVER_TOKEN_LIMIT = re.compile(
    rf"max(imum)? context (length|window|size)|{_LIMIT_NAME}.{{0,80}}?{_TOO_LARGE}|{_TOO_LARGE}.{{0,80}}?{_LIMIT_NAME}",
    re.DOTALL,
)


def _exceeds_token_limit(error: ClientInferenceError) -> bool:
    """Whether the endpoint rejected a request for being over a token or context limit.

    Match only the provider's own text: the full message also names the endpoint and model. An error
    from after the model ran never steps down, because a smaller limit can't fix it.
    """
    message = error.detail.lower()
    return (
        error.status_code in _REQUEST_REJECTED_STATUS_CODES
        and MAX_TOKENS_UNSUPPORTED not in message
        and not _MODEL_ALREADY_RAN.search(message)
        and _OVER_TOKEN_LIMIT.search(message) is not None
    )


def rename_max_tokens(request: dict) -> dict:
    """Return the request with ``max_tokens`` sent as ``max_completion_tokens``, wherever it was set.

    ``extra_body`` is copied, because every row's request shares the metric's configured one.
    """
    renamed = dict(request)
    if "max_tokens" in renamed:
        renamed["max_completion_tokens"] = renamed.pop("max_tokens")
    extra_body = renamed.get("extra_body")
    if extra_body and "max_tokens" in extra_body:
        extra_body = dict(extra_body)
        limit = extra_body.pop("max_tokens")
        extra_body.setdefault("max_completion_tokens", limit)
        renamed["extra_body"] = extra_body
    return renamed


async def send_with_default_token_limit(send: Callable[[dict], Awaitable[dict]], request: dict) -> dict:
    """Send a judge request, adding the default completion limit when none is configured.

    A configured limit is sent once, unchanged. Each request starts from the full default, so a
    long prompt in one row never lowers the limit for the others.
    """
    if _LIMIT_FIELDS & set(request.get("extra_body") or {}):
        # The OpenAI client merges ``extra_body`` over the request, so drop any other limit.
        return await send({key: value for key, value in request.items() if key not in _LIMIT_FIELDS})
    if _LIMIT_FIELDS & set(request):
        return await send(request)

    for limit, smaller_limit in pairwise(DEFAULT_JUDGE_TOKEN_LIMITS):
        try:
            return await send({**request, "max_tokens": limit})
        except ClientInferenceError as error:
            if not _exceeds_token_limit(error):
                raise
            _logger.warning(
                "The judge endpoint rejected the default completion limit of %d tokens. Retrying with %d. "
                "Set `inference.max_tokens` on the judge metric to avoid the extra request.",
                limit,
                smaller_limit,
            )
    return await send({**request, "max_tokens": DEFAULT_JUDGE_TOKEN_LIMITS[-1]})
